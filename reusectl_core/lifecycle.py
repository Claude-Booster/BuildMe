"""Candidate lifecycle: propose, review, approve, promote, rollback, reject.

`state/candidates.json` is the sole authority. Each record binds three hashes
(manifest, payload, review) that are recomputed before every state change. Human-only commands
go through `require_human()` and ask for the candidate id; independence of the reviewer comes
from guard-written, single-use attestations (see attest.py). Cluster data is reached only
through `ledger_api`.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import shutil
import sys
import time
import uuid
from datetime import datetime, timezone
from pathlib import Path

from . import attest, audit, ledger_api, paths, sessions
from . import inventory as inv
from .hashing import _is_link, tree_hash
from .io import write_json
from .lock import state_lock

STATE = "state/candidates.json"
REVIEWER_AGENT = "reuse-reviewer"
VERDICTS = {"approve-for-human": "reviewed", "revise": "needs-revision", "reject": "rejected"}
MAX_PAYLOAD_BYTES = 1_000_000
MAX_PAYLOAD_FILES = 100
PROTECTED = ("reuse-candidate", "reuse-reviewer", "reusectl", "claude-reuse", "buildme")
REQUIRED = ("name", "type", "scope", "target", "workspace", "cluster", "rationale", "dedup_report")
OPTIONAL = ("tests",)
TYPE_DIR = {"skill": "skills", "agent": "agents", "rule": "rules"}
FILE_TYPES = ("agent", "rule")
OPEN = {"inactive", "reviewed", "approved"}

# design section 6: status -> permitted next statuses
TRANSITIONS: dict[str, set[str]] = {
    "inactive": {"reviewed", "needs-revision", "rejected"},
    "reviewed": {"approved", "rejected"},
    "needs-revision": {"rejected"},
    "approved": {"promoted", "rejected"},
    "promoted": {"rolled-back"},
    "rejected": set(),
    "rolled-back": set(),
}
# command -> statuses it may start from
ALLOWED: dict[str, set[str]] = {
    "review": {"inactive"},
    "approve": {"reviewed"},
    "promote": {"approved"},
    "rollback": {"promoted"},
    "reject": {"inactive", "needs-revision", "reviewed", "approved"},
}

_CID = re.compile(r"^\d{8}-[0-9a-f]{6}$")
_NAME = re.compile(r"^[A-Za-z0-9](?:[A-Za-z0-9._-]{0,62}[A-Za-z0-9_-])?$")


class LifecycleError(Exception):
    """A refused lifecycle operation; the message is shown to the user."""


# ----------------------------------------------------------------------------- seams / basics
def require_human() -> None:
    """Speed bump: human-only commands need an interactive terminal (tests monkeypatch this)."""
    try:
        tty = sys.stdin is not None and sys.stdin.isatty()
    except (ValueError, AttributeError):
        tty = False
    if not tty:
        raise LifecycleError("this command requires an interactive human terminal")


def _confirm(cid: str, action: str) -> None:
    try:
        answer = input(f"Type the candidate id ({cid}) to {action}: ")
    except (EOFError, KeyboardInterrupt):
        raise LifecycleError("aborted: no confirmation received") from None
    if answer.strip() != cid:
        raise LifecycleError("aborted: id did not match")


def _canon_hash(obj) -> str:
    blob = json.dumps(obj, sort_keys=True, ensure_ascii=False, separators=(",", ":"))
    return hashlib.sha256(blob.encode("utf-8")).hexdigest()


def _nk(p) -> str:
    return os.path.normcase(os.path.realpath(p))


def _fmt_ts(ts) -> str:
    if not isinstance(ts, (int, float)):
        return "unknown"
    return datetime.fromtimestamp(ts, timezone.utc).strftime("%Y-%m-%d %H:%M:%S UTC")


def _rm(p: Path) -> None:
    if p.is_symlink() or p.is_file():
        try:
            p.unlink()
        except OSError:
            pass
    elif p.is_dir():
        shutil.rmtree(p, ignore_errors=True)


def _cdir(cid: str) -> Path:
    return paths.home() / "candidates" / cid


# ----------------------------------------------------------------------------- state file
def _load() -> dict:
    p = paths.home() / STATE
    try:
        text = p.read_text(encoding="utf-8")
    except FileNotFoundError:
        return {}
    except OSError as e:
        raise LifecycleError(f"candidates.json unreadable: {e}") from None
    try:
        data = json.loads(text)
    except ValueError:
        data = None
    if not isinstance(data, dict) or not all(isinstance(v, dict) for v in data.values()):
        raise LifecycleError("candidates.json is corrupt; refusing to continue (not reset)")
    return data


def _save(data: dict) -> None:
    write_json(STATE, data)


def _get(cid) -> dict:
    if not isinstance(cid, str) or not _CID.match(cid):
        raise LifecycleError(f"invalid candidate id: {cid!r}")
    rec = _load().get(cid)
    if rec is None:
        raise LifecycleError(f"unknown candidate: {cid}")
    return rec


def _require_state(rec: dict, cmd: str) -> None:
    if rec.get("status") not in ALLOWED[cmd]:
        raise LifecycleError(
            f"cannot {cmd} a candidate with status '{rec.get('status')}' "
            f"(allowed from: {', '.join(sorted(ALLOWED[cmd]))})"
        )


def _commit(cid: str, cmd: str, new: str, **fields) -> dict:
    """Apply a status transition under the lock, enforcing the transition table."""
    with state_lock():
        data = _load()
        rec = data.get(cid)
        if rec is None:
            raise LifecycleError(f"unknown candidate: {cid}")
        _require_state(rec, cmd)
        if new not in TRANSITIONS[rec["status"]]:
            raise LifecycleError(f"illegal transition {rec['status']} -> {new}")
        rec.update(fields)
        rec["status"] = new
        rec["updated"] = time.time()
        _save(data)
        return rec


# ----------------------------------------------------------------------------- attestation keys
def attest_key(argv: list[str]) -> str:
    """Attestation key for a propose/review argv (subcommand first, interpreter stripped)."""
    if argv and argv[0] == "propose" and len(argv) >= 2:
        return attest.key_for("propose", argv[1])  # manifest path as typed
    if argv and argv[0] == "review" and len(argv) >= 2:
        return attest.key_for("review", argv[1])
    raise LifecycleError("command has no attestation key (expected propose/review arguments)")


def _consume(argv: list[str], sub: str) -> dict:
    if not argv or argv[0] != sub:
        raise LifecycleError(f"attestation argv must start with '{sub}'")
    try:
        return attest.consume(attest_key(argv), argv)
    except attest.AttestError as e:
        raise LifecycleError(f"attestation refused: {e}") from None


# ----------------------------------------------------------------------------- manifest / target
def _clean_manifest(manifest) -> dict:
    if not isinstance(manifest, dict):
        raise LifecycleError("manifest must be a JSON object")
    out = {}
    for k in REQUIRED + OPTIONAL:
        v = manifest.get(k)
        if v is None and k in OPTIONAL:
            continue
        if not isinstance(v, str) or not v.strip():
            raise LifecycleError(f"manifest field '{k}' is missing or not a non-empty string")
        out[k] = v.strip()
    if out["type"] not in ("skill", "agent", "rule", "script"):
        raise LifecycleError("manifest type must be skill, agent, rule or script")
    if out["scope"] not in ("global", "workspace"):
        raise LifecycleError("manifest scope must be global or workspace")
    if out["type"] == "script" and out["scope"] != "workspace":
        raise LifecycleError("script assets must have workspace scope")
    if not _NAME.match(out["name"]):
        raise LifecycleError("invalid asset name")
    lowered = out["name"].casefold()
    if any(p in lowered for p in PROTECTED):
        raise LifecycleError("protected name: governance assets cannot be created")
    return out


def _allowed_root(m: dict, ws: Path) -> Path:
    """Literal allowlisted dir, built from a realpath'd base (never through a link)."""
    if m["type"] == "script":
        return ws / "scripts" / "reuse"
    if m["scope"] == "global":
        base = Path(os.path.realpath(Path.home())) / ".claude"
    else:
        base = ws / ".claude"
    return base / TYPE_DIR[m["type"]]


def _resolve_target(m: dict) -> Path:
    """Resolve the manifest target; its parent must be exactly the allowlisted dir.

    The allowlisted dir (and every component above it) must not be a symlink or
    junction, otherwise a link could redirect an install outside the allowlist.
    """
    ws_raw = m["workspace"]
    if not os.path.isabs(ws_raw):
        raise LifecycleError("workspace must be an absolute path")
    if not os.path.isdir(ws_raw):
        raise LifecycleError("workspace is not an existing directory")
    ws = Path(os.path.realpath(ws_raw))
    raw = m["target"]
    if ".." in re.split(r"[\\/]", raw):
        raise LifecycleError("target must not contain '..'")
    p = Path(os.path.expanduser(raw))
    if not p.is_absolute():
        if m["scope"] == "global":
            raise LifecycleError("global target must be absolute or start with ~")
        p = ws / p
    expected = m["name"] + (".md" if m["type"] in FILE_TYPES else "")
    if p.name != expected:
        raise LifecycleError(f"target name must be '{expected}'")
    if any(x in p.name.casefold() for x in PROTECTED):
        raise LifecycleError("protected target name")
    root = _allowed_root(m, ws)
    if _nk(root) != os.path.normcase(str(root)):
        raise LifecycleError(
            f"allowlisted directory is or is under a symlink/junction: {root}; "
            "link individual skill/agent folders into it instead of linking the whole folder"
        )
    if _nk(p.parent) != _nk(root):
        raise LifecycleError(f"target is not directly inside an allowlisted directory ({root})")
    return root / expected


def _collision(name: str, ws: str, include_open: bool) -> str | None:
    """Existing asset (any scope, plugins included, uncapped) or, optionally, an open candidate."""
    want = name.casefold()
    if want in inv.existing_names(ws):
        return f"'{name}'"
    if include_open:
        for cid, rec in _load().items():
            if rec.get("status") in OPEN and str(rec.get("name", "")).casefold() == want:
                return f"open candidate {cid}"
    return None


def _check_collision(name: str, ws: str, include_open: bool = False) -> None:
    hit = _collision(name, ws, include_open)
    if hit:
        raise LifecycleError(f"name collision with existing asset: {hit}")


# ----------------------------------------------------------------------------- payload
def _scan_payload(src: Path, m: dict) -> list[tuple[str, Path]]:
    if not src.exists() and not src.is_symlink():
        raise LifecycleError(f"payload does not exist: {src}")
    if _is_link(src):
        raise LifecycleError("payload directory is a symlink")
    if not src.is_dir():
        raise LifecycleError("payload must be a directory")
    files: list[tuple[str, Path]] = []
    total = 0
    for dirpath, dirnames, filenames in os.walk(src, followlinks=False):
        for n in dirnames + filenames:
            if _is_link(Path(dirpath) / n):
                raise LifecycleError(f"payload contains a symlink: {n}")
        for fn in filenames:
            full = Path(dirpath) / fn
            if not full.is_file():
                raise LifecycleError(f"payload contains a non-regular file: {fn}")
            total += full.stat().st_size
            if len(files) + 1 > MAX_PAYLOAD_FILES:
                raise LifecycleError(f"payload has too many files (max {MAX_PAYLOAD_FILES})")
            if total > MAX_PAYLOAD_BYTES:
                raise LifecycleError(f"payload too large (max {MAX_PAYLOAD_BYTES} bytes)")
            files.append((full.relative_to(src).as_posix(), full))
    if not files:
        raise LifecycleError("payload is empty")
    rels = sorted(r for r, _ in files)
    if any(r.lower() == "manifest.json" for r in rels):
        raise LifecycleError("manifest.json must not be inside the payload")
    if m["type"] == "skill" and "SKILL.md" not in rels:
        raise LifecycleError("skill payload needs SKILL.md at its root")
    if m["type"] in FILE_TYPES and rels != [m["name"] + ".md"]:
        raise LifecycleError(f"{m['type']} payload must be exactly one file {m['name']}.md")
    return files


def _copy_files(files: list[tuple[str, Path]], dst: Path) -> None:
    dst = Path(dst)
    for rel, full in files:
        if _is_link(full):
            raise LifecycleError(f"symlink appeared while copying: {rel}")
        out = dst / rel
        out.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(full, out, follow_symlinks=False)


def _list_files(root: Path) -> list[str]:
    out = []
    for dirpath, _dirs, names in os.walk(root, followlinks=False):
        for n in names:
            full = Path(dirpath) / n
            try:
                size = full.stat().st_size
            except OSError:
                size = -1
            out.append(f"{full.relative_to(root).as_posix()} ({size} bytes)")
    return sorted(out)


# ----------------------------------------------------------------------------- integrity
def _read_json(p: Path, what: str):
    try:
        return json.loads(p.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        raise LifecycleError(f"{what} unreadable or not valid JSON") from None


def _integrity(
    rec: dict, *, payload: bool = True, review: bool = False, approval: bool = False
) -> dict:
    """Recompute and compare every hash bound to the record; returns the manifest."""
    cdir = _cdir(rec["id"])
    m = _read_json(cdir / "manifest.json", "manifest.json")
    if not isinstance(m, dict) or _canon_hash(m) != rec.get("manifest_hash"):
        raise LifecycleError("manifest hash mismatch: manifest.json was modified")
    for k in ("name", "type", "scope", "workspace", "cluster"):
        if rec.get(k) != m.get(k):
            raise LifecycleError(f"manifest/record mismatch on '{k}'")
    if str(_resolve_target(m)) != rec.get("target"):
        raise LifecycleError("recorded target does not match the manifest target")
    if payload:
        try:
            ph = tree_hash(cdir / "payload")
        except (ValueError, OSError) as e:
            raise LifecycleError(f"payload unreadable or contains a symlink: {e}") from None
        if ph != rec.get("payload_hash"):
            raise LifecycleError("payload hash mismatch: payload changed since proposal")
    if review:
        if not rec.get("review_hash"):
            raise LifecycleError("no review recorded for this candidate")
        doc = _read_json(cdir / "review.json", "review.json")
        if _canon_hash(doc) != rec["review_hash"]:
            raise LifecycleError("review hash mismatch: review.json was modified")
        if (
            doc.get("payload_hash") != rec["payload_hash"]
            or doc.get("manifest_hash") != rec["manifest_hash"]
            or doc.get("verdict") != "approve-for-human"
        ):
            raise LifecycleError("review does not approve this payload/manifest")
    if approval:
        ap = rec.get("approval")
        if not (
            isinstance(ap, dict)
            and ap.get("by")
            and ap.get("payload_hash") == rec["payload_hash"]
            and ap.get("manifest_hash") == rec["manifest_hash"]
            and ap.get("review_hash") == rec["review_hash"]
        ):
            raise LifecycleError("no valid approval bound to the current hashes")
    return m


def _review_doc(rec: dict) -> dict | None:
    try:
        d = json.loads((_cdir(rec["id"]) / "review.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    return d if isinstance(d, dict) else None


def _who(label: str, s: dict | None) -> list[str]:
    s = s or {}
    return [
        f"{label}: session_id={s.get('session_id')} agent_type={s.get('agent_type')}",
        f"  model={s.get('model')} nested={bool(s.get('nested'))} at {_fmt_ts(s.get('ts'))}",
    ]


def _show(rec: dict) -> None:
    review = _review_doc(rec)
    lines = [
        "",
        f"Candidate {rec['id']}  [{rec.get('status')}]  {rec.get('name')} "
        f"({rec.get('type')}, {rec.get('scope')})",
        f"Target (absolute): {rec.get('target')}",
        f"Workspace: {rec.get('workspace')}   Cluster: {rec.get('cluster')}",
        f"payload_hash:  {rec.get('payload_hash')}",
        f"manifest_hash: {rec.get('manifest_hash')}",
        f"review_hash:   {rec.get('review_hash')}",
        "Files:",
        *[f"  {f}" for f in _list_files(_cdir(rec["id"]) / "payload")],
        *_who("Creator", rec.get("creator")),
        *_who("Reviewer", review.get("reviewer") if review else None),
        f"Verdict: {review.get('verdict') if review else None}",
        "Blocking: " + json.dumps(review.get("blocking") if review else None),
        "Non-blocking: " + json.dumps(review.get("non_blocking") if review else None),
        f"Proposed at {_fmt_ts(rec.get('created'))}",
        "",
    ]
    print("\n".join(lines))


# ----------------------------------------------------------------------------- inventory etc.
def inventory(ws) -> list[dict]:
    return inv.inventory(ws)


def hash_of(cid: str) -> str:
    _get(cid)
    try:
        return tree_hash(_cdir(cid) / "payload")
    except (ValueError, OSError) as e:
        raise LifecycleError(f"cannot hash payload: {e}") from None


_STATUS_KEYS = (
    "id",
    "status",
    "name",
    "type",
    "scope",
    "cluster",
    "workspace",
    "target",
    "manifest_hash",
    "payload_hash",
    "review_hash",
    "created",
    "updated",
)


def status(cid: str | None = None) -> list[dict]:
    data = _load()
    if cid is not None:
        _get(cid)
        ids = [cid]
    else:
        ids = sorted(data, key=lambda i: (data[i].get("created", 0), i))
    rows = []
    for i in ids:
        r = data[i]
        row = {k: r.get(k) for k in _STATUS_KEYS}
        row["creator_session"] = (r.get("creator") or {}).get("session_id")
        row["reviewer_session"] = (r.get("reviewer") or {}).get("session_id")
        rows.append(row)
    return rows


# ----------------------------------------------------------------------------- propose
def propose(manifest: dict, payload, *, argv: list[str] | None = None) -> str:
    m = _clean_manifest(manifest)
    payload = Path(payload)
    argv = list(sys.argv[1:] if argv is None else argv)
    if not argv or argv[0] != "propose":
        raise LifecycleError("propose requires an attested 'propose' command")
    target = _resolve_target(m)
    for sub in ("state", "candidates", "staging", "backups", "attest"):
        if paths.is_within(payload, paths.home() / sub):
            raise LifecycleError("payload must not live inside the reuse state directories")
    files = _scan_payload(payload, m)
    with state_lock():
        cluster = ledger_api.get_cluster(m["cluster"])
        if not cluster:
            raise LifecycleError(f"unknown cluster: {m['cluster']}")
        if cluster.get("state") not in ("signaled", "candidate"):
            raise LifecycleError(f"cluster is '{cluster.get('state')}', not signaled")
        if (cluster.get("cooldown_until") or 0) > time.time():
            raise LifecycleError("cluster is in cooldown")
        if _nk(m["workspace"]) not in {_nk(w) for w in ledger_api.workspaces(m["cluster"])}:
            raise LifecycleError("workspace was not seen in this cluster's events")
        data = _load()
        if any(r.get("cluster") == m["cluster"] and r.get("status") in OPEN for r in data.values()):
            raise LifecycleError("cluster already has an open candidate")
        if os.path.lexists(target):
            raise LifecycleError(f"target already exists: {target}")
        _check_collision(m["name"], m["workspace"], include_open=True)
        att = _consume(argv, "propose")
        sid = att.get("session_id")
        if not isinstance(sid, str) or not sid:
            raise LifecycleError("attestation has no session_id")
        srec = sessions.get(sid) or {}
        creator = {
            "session_id": sid,
            "agent_type": att.get("agent_type"),
            "agent_id": att.get("agent_id"),
            "model": srec.get("model"),
            "nested": bool(srec.get("nested")),
            "ts": att.get("ts"),
        }
        cid = time.strftime("%Y%m%d") + "-" + uuid.uuid4().hex[:6]
        cdir = _cdir(cid)
        try:
            _copy_files(files, cdir / "payload")
            write_json(f"candidates/{cid}/manifest.json", m)
            rec = {
                "id": cid,
                "status": "inactive",
                "cluster": m["cluster"],
                "name": m["name"],
                "type": m["type"],
                "scope": m["scope"],
                "workspace": m["workspace"],
                "target": str(target),
                "manifest_hash": _canon_hash(m),
                "payload_hash": tree_hash(cdir / "payload"),
                "review_hash": None,
                "creator": creator,
                "created": time.time(),
            }
            data[cid] = rec
            _save(data)
            try:
                ledger_api.set_cluster_state(m["cluster"], "candidate")
            except Exception:
                del data[cid]
                _save(data)
                raise
        except BaseException:
            _rm(cdir)
            raise
        audit.append(
            "proposed",
            id=cid,
            cluster=m["cluster"],
            name=m["name"],
            payload_hash=rec["payload_hash"],
            session=sid,
        )
    return cid


# ----------------------------------------------------------------------------- review
def _verdict_fields(raw) -> tuple[dict, str, list, list]:
    if not isinstance(raw, (bytes, bytearray)):
        raise LifecycleError("verdict bytes are required (read the verdict file once)")
    try:
        verdict = json.loads(bytes(raw).decode("utf-8-sig"))
    except ValueError:
        raise LifecycleError("verdict is not valid UTF-8 JSON") from None
    if not isinstance(verdict, dict):
        raise LifecycleError("verdict must be a JSON object")
    v = verdict.get("verdict")
    if not isinstance(v, str) or v not in VERDICTS:
        raise LifecycleError(f"invalid verdict (expected one of {', '.join(VERDICTS)})")
    lists = []
    for k in ("blocking", "non_blocking"):
        val = verdict.get(k, [])
        if not isinstance(val, list) or not all(isinstance(x, str) for x in val):
            raise LifecycleError(f"{k} must be a list of strings")
        lists.append(val)
    return verdict, v, lists[0], lists[1]


def review(
    cid: str, verdict=None, *, argv: list[str] | None = None, verdict_bytes: bytes | None = None
) -> None:
    """Record an independent review.

    The CLI must read the verdict file ONCE and pass the raw bytes as `verdict_bytes`
    (or as `verdict`). They are parsed here, and their sha256 must equal the guard's
    `verdict_sha` in the attestation, so a file swapped after the guard looked is refused.
    """
    raw = verdict_bytes if verdict_bytes is not None else verdict
    argv = list(sys.argv[1:] if argv is None else argv)
    with state_lock():
        rec = _get(cid)
        _require_state(rec, "review")
        if len(argv) < 2 or argv[0] != "review" or argv[1] != cid:
            raise LifecycleError("attestation argv must be 'review <id> ...'")
        verdict, v, blocking, non_blocking = _verdict_fields(raw)
        _integrity(rec)
        if verdict.get("hash") != rec["payload_hash"]:
            raise LifecycleError("verdict hash does not match the payload hash")
        att = _consume(argv, "review")
        vsha = att.get("verdict_sha")
        if not isinstance(vsha, str) or not vsha:
            raise LifecycleError("attestation has no verdict_sha; refusing")
        if hashlib.sha256(bytes(raw)).hexdigest() != vsha:
            raise LifecycleError("verdict file changed after the guard attested it; refusing")
        sid = att.get("session_id")
        if not isinstance(sid, str) or not sid:
            raise LifecycleError("attestation has no session_id")
        if sid == (rec.get("creator") or {}).get("session_id"):
            raise LifecycleError("reviewer is not independent: same session as the creator")
        if att.get("agent_type") != REVIEWER_AGENT:
            raise LifecycleError(f"reviewer agent_type must be '{REVIEWER_AGENT}'")
        if att.get("agent_id"):
            raise LifecycleError("review from a subagent (agent_id present) is refused")
        srec = sessions.get(sid)
        if not srec:
            raise LifecycleError("no recorded session for the reviewer; restart the reviewer")
        model = srec.get("model")
        if not isinstance(model, str) or not model.strip():
            raise LifecycleError("reviewer model is not recorded; restart the reviewer")
        doc = {
            "verdict": v,
            "verdict_sha": vsha,
            "payload_hash": rec["payload_hash"],
            "manifest_hash": rec["manifest_hash"],
            "cluster": rec["cluster"],
            "blocking": blocking,
            "non_blocking": non_blocking,
            "reviewer": {
                "session_id": sid,
                "agent_type": att.get("agent_type"),
                "model": model,
                "nested": bool(srec.get("nested")),
                "ts": time.time(),
            },
        }
        write_json(f"candidates/{cid}/review.json", doc)
        new = VERDICTS[v]
        _commit(cid, "review", new, review_hash=_canon_hash(doc), reviewer=doc["reviewer"])
        if new == "rejected":
            _reset_cluster(rec["cluster"], cid)
        elif new == "needs-revision":
            ledger_api.set_cluster_state(rec["cluster"], "signaled")
        audit.append("reviewed", id=cid, verdict=v, session=sid, model=model, verdict_sha=vsha)


# ----------------------------------------------------------------------------- human commands
def approve(cid: str, approver: str) -> None:
    require_human()
    if not isinstance(approver, str) or not approver.strip():
        raise LifecycleError("approver name is required")
    rec = _get(cid)
    _require_state(rec, "approve")
    _integrity(rec, review=True)
    _show(rec)
    _confirm(cid, f"approve promotion of '{rec['name']}'")
    with state_lock():
        rec = _get(cid)
        _require_state(rec, "approve")
        _integrity(rec, review=True)
        approval = {
            "by": approver.strip(),
            "ts": time.time(),
            "payload_hash": rec["payload_hash"],
            "manifest_hash": rec["manifest_hash"],
            "review_hash": rec["review_hash"],
        }
        _commit(cid, "approve", "approved", approval=approval)
        audit.append("approved", id=cid, by=approval["by"], payload_hash=rec["payload_hash"])
    print(f"approved {cid}. Next: promote {cid}")


def _install(staging: Path, target: Path, cid: str, is_file: bool) -> None:
    """Install from the staged copy.

    The temp copy lives beside the allowlisted dir (not in it) so Claude Code never
    discovers a half-installed asset.
    """
    root = target.parent
    root.mkdir(parents=True, exist_ok=True)
    tmp = root.parent / f".reuse-tmp-{cid}"
    _rm(tmp)
    try:
        if is_file:
            shutil.copy2(staging / target.name, tmp)
            try:
                os.link(tmp, target)  # atomic and fails if the target appeared meanwhile
            except FileExistsError:
                raise LifecycleError(f"target exists: {target}") from None
            except OSError:
                _exclusive_copy(tmp, target)  # no hard links here: exclusive create, no replace
        else:
            shutil.copytree(staging, tmp)
            try:
                os.rename(tmp, target)
            except OSError:
                if os.path.lexists(target):
                    raise LifecycleError(f"target exists: {target}") from None
                raise
    finally:
        _rm(tmp)


def _exclusive_copy(src: Path, dst: Path) -> None:
    try:
        out = open(dst, "xb")
    except FileExistsError:
        raise LifecycleError(f"target exists: {dst}") from None
    try:
        with out, open(src, "rb") as f:
            shutil.copyfileobj(f, out)
    except BaseException:
        _rm(dst)
        raise


def promote(cid: str) -> None:
    require_human()
    rec = _get(cid)
    _require_state(rec, "promote")
    _integrity(rec, review=True, approval=True)
    target = Path(rec["target"])
    if os.path.lexists(target):
        raise LifecycleError(f"target exists (no supersession): {target}")
    _check_collision(rec["name"], rec["workspace"])
    _show(rec)
    _confirm(cid, f"promote '{rec['name']}' to {target}")
    with state_lock():
        rec = _get(cid)
        _require_state(rec, "promote")
        m = _integrity(rec, review=True, approval=True)
        target = Path(rec["target"])
        if os.path.lexists(target):
            raise LifecycleError(f"target exists (no supersession): {target}")
        _check_collision(rec["name"], rec["workspace"])
        staging = paths.home() / "staging" / cid
        try:
            _rm(staging)
            _copy_files(_scan_payload(_cdir(cid) / "payload", m), staging)
            try:
                staged_hash = tree_hash(staging)
            except ValueError as e:
                raise LifecycleError(f"staged copy rejected: {e}") from None
            if staged_hash != rec["payload_hash"]:
                raise LifecycleError("staged copy hash mismatch; nothing installed")
            _install(staging, target, cid, rec["type"] in FILE_TYPES)
            try:
                installed = tree_hash(target)
            except (ValueError, OSError):
                installed = None
            if installed != rec["payload_hash"]:
                _rm(target)
                raise LifecycleError("installed copy hash mismatch; install removed")
        except OSError as e:
            raise LifecycleError(f"install failed: {e}") from None
        finally:
            _rm(staging)
        _commit(cid, "promote", "promoted", promoted_hash=installed, promoted_at=time.time())
        ledger_api.set_cluster_state(rec["cluster"], "done")
        audit.append("promoted", id=cid, target=str(target), hash=installed)
    print(f"promoted {cid} -> {target}. Restart Claude Code to load it.")


def _reset_cluster(cluster: str, cid: str) -> None:
    """Back to counting + cooldown, unless another candidate of the cluster is still open."""
    if any(
        r.get("cluster") == cluster and r.get("status") in OPEN and i != cid
        for i, r in _load().items()
    ):
        return
    ledger_api.set_cluster_state(cluster, "counting", cooldown=True)


def _target_state(rec: dict) -> str:
    """'gone', or 'intact'; raises when the installed target differs from the promoted hash."""
    target = Path(rec["target"])
    if not os.path.lexists(target):
        return "gone"
    try:
        h = tree_hash(target)
    except (ValueError, OSError) as e:
        raise LifecycleError(f"target cannot be verified ({e}); refusing rollback") from None
    if h != rec.get("promoted_hash"):
        raise LifecycleError("target was modified since promotion; refusing rollback")
    return "intact"


def rollback(cid: str) -> None:
    require_human()
    rec = _get(cid)
    _require_state(rec, "rollback")
    _integrity(rec, payload=False)
    state = _target_state(rec)
    _show(rec)
    if state == "gone":
        print("Note: the target no longer exists; nothing will be removed.")
    _confirm(cid, f"roll back '{rec['name']}' (removes {rec['target']})")
    with state_lock():
        rec = _get(cid)
        _require_state(rec, "rollback")
        _integrity(rec, payload=False)
        state = _target_state(rec)
        target = Path(rec["target"])
        if state == "intact":
            try:
                if target.is_dir():
                    shutil.rmtree(target)
                else:
                    target.unlink()
            except OSError as e:
                raise LifecycleError(f"could not remove target: {e}") from None
        _commit(cid, "rollback", "rolled-back")
        _reset_cluster(rec["cluster"], cid)
        audit.append("rolled-back", id=cid, target=str(target), removed=state == "intact")
    print(f"rolled back {cid}.")


def reject(cid: str, reason: str) -> None:
    require_human()
    if not isinstance(reason, str) or not reason.strip():
        raise LifecycleError("a reason is required")
    rec = _get(cid)
    _require_state(rec, "reject")
    _show(rec)
    _confirm(cid, f"reject '{rec['name']}'")
    with state_lock():
        rec = _get(cid)
        _require_state(rec, "reject")
        _commit(cid, "reject", "rejected", reject_reason=reason.strip())
        _reset_cluster(rec["cluster"], cid)  # skipped while another candidate is open
        audit.append("rejected", id=cid, reason=reason.strip())
    print(f"rejected {cid}.")


def decline(cluster: str, reason: str) -> None:
    """Record that no asset is needed for a signaled cluster (model-allowed)."""
    if not isinstance(reason, str) or not reason.strip():
        raise LifecycleError("a reason is required")
    with state_lock():
        c = ledger_api.get_cluster(cluster)
        if not c:
            raise LifecycleError(f"unknown cluster: {cluster}")
        if any(r.get("cluster") == cluster and r.get("status") in OPEN for r in _load().values()):
            raise LifecycleError("cluster has an open candidate; reject it first")
        ledger_api.set_cluster_state(cluster, "counting", cooldown=True)
        audit.append("declined", cluster=cluster, reason=reason.strip())
