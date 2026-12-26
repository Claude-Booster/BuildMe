"""Candidate lifecycle: propose, review, approve, promote, rollback, reject.

`state/candidates.json` is the sole authority. Each record binds three hashes
(manifest, payload, review) that are recomputed before every state change. approve, reject and
rollback need either an interactive terminal (`require_human()` plus the typed candidate id) or
a fresh single-use guard attestation, which exists only after the Claude Code permission dialog
named the action (see attest.py); every hash and state check runs either way. `approve` is
approve-and-install. The reviewer is identified by the guard-stamped agent_id and model of the
`reuse-reviewer` subagent. Cluster data is reached only through `ledger_api`.
"""

from __future__ import annotations

import getpass
import hashlib
import json
import os
import re
import shutil
import stat
import sys
import time
import uuid
from datetime import datetime, timezone
from pathlib import Path

from . import attest, audit, ledger_api, lint, paths, tokens
from . import inventory as inv
from .hashing import _is_link, tree_hash
from .io import write_json
from .lock import state_lock

STATE = "state/candidates.json"
REVIEWER_AGENT = "reuse-reviewer"
VERDICTS = {"approve-for-human": "reviewed", "revise": "needs-revision", "reject": "rejected"}
MAX_PAYLOAD_BYTES = 1_000_000
MAX_PAYLOAD_FILES = 100
SCHEMA = 2
MAX_SAMPLES_BYTES = 64 * 1024
MAX_SAMPLE_CHARS = 1500
MAX_DRYRUN_DOC_BYTES = 12 * 1024
CHECKED_TYPES = ("skill", "agent")
PROTECTED = (
    "reuse-candidate",
    "reuse-reviewer",
    "reuse-tester",
    "reusectl",
    "claude-reuse",
    "buildme",
)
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


def _authority(sub: str, cid, argv) -> str:
    """'terminal' (TTY: the typed id is still required) or 'session'.

    'session' needs a non-TTY caller and a fresh guard attestation for exactly this
    subcommand and candidate; the attestation itself is consumed later, under the lock,
    after every integrity check. A live terminal never takes the shortcut.
    """
    try:
        require_human()
        return "terminal"
    except LifecycleError:
        a = list(sys.argv[1:] if argv is None else argv)
        if (
            isinstance(cid, str)
            and _CID.match(cid)
            and len(a) >= 2
            and a[0] == sub
            and a[1] == cid
            and attest.peek_fresh(attest.key_for(sub, cid)) is not None
        ):
            return "session"
        raise


def _os_user() -> str:
    try:
        return getpass.getuser()
    except Exception:  # noqa: BLE001
        raise LifecycleError("cannot determine the OS user") from None


def _reviewer_agent_ok(cwd: str) -> tuple[bool, str]:
    """Seam for installinfo.reviewer_agent_ok (imported lazily; tests monkeypatch this)."""
    from . import installinfo

    return installinfo.reviewer_agent_ok(cwd)


def _reviewer_model_ok(reviewer_model: str, creator_model) -> tuple[bool, str, bool]:
    """Seam for models.reviewer_ok (imported lazily; tests monkeypatch this)."""
    from . import models

    return models.reviewer_ok(reviewer_model, creator_model)


SAME_TIER_NOTE = "same capability tier as the author; no stronger model was used"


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


def _warn(msg: str) -> None:
    print(f"warning: {msg}", file=sys.stderr)


def _force_rmtree(path: Path) -> None:
    """rmtree that clears a read-only attribute and retries (never follows links)."""

    def fix(func, p, _exc):
        os.chmod(p, stat.S_IWRITE)
        func(p)

    if sys.version_info >= (3, 12):
        shutil.rmtree(path, onexc=fix)
    else:
        shutil.rmtree(path, onerror=lambda func, p, info: fix(func, p, info))


def _safe_remove(p, root) -> None:
    """Delete `p` only when it is strictly inside `root` and no component below `root` is a link.

    Never follows links; a tree that contains a link anywhere is left alone. Problems are
    warnings: cleanup never changes the outcome of a decision.
    """
    try:
        rroot = Path(os.path.realpath(root))
        ap = os.path.normcase(os.path.abspath(p))
        rel = None
        for base in (os.path.abspath(root), str(rroot)):
            try:
                rel = Path(ap).relative_to(Path(os.path.normcase(base)))
                break
            except ValueError:
                continue
        if rel is None or not rel.parts:
            if os.path.lexists(p):
                _warn(f"not deleting {p}: it is not strictly inside {root}")
            return
        cur = rroot
        for part in rel.parts:
            cur = cur / part
            if not os.path.lexists(cur):
                return
            if _is_link(cur):
                _warn(f"not deleting {p}: {cur} is a symlink or junction")
                return
        if cur.is_dir():
            for dirpath, dirnames, filenames in os.walk(cur, followlinks=False):
                for n in dirnames + filenames:
                    if _is_link(Path(dirpath) / n):
                        _warn(f"not deleting {p}: it contains a symlink or junction ({n})")
                        return
            _force_rmtree(cur)
        else:
            cur.unlink()
    except OSError as e:
        _warn(f"could not delete {p}: {e.strerror or type(e).__name__}")


def _cleanup(rec: dict) -> None:
    """Remove what a closed candidate no longer needs (after install or reject).

    Deletes the candidate's payload copy and staging dir, plus only the paths recorded at
    propose (payload source, manifest) and `tmp/review-<id>.json` that resolve strictly inside
    REUSE_HOME/tmp. Manifest, review, hashes, record and audit entries stay.
    """
    try:
        cid = rec["id"]
        _safe_remove(_cdir(cid) / "payload", _cdir(cid))
        _safe_remove(paths.home() / "staging" / cid, paths.home() / "staging")
        tmp = paths.home() / "tmp"
        recorded = rec.get("cleanup")
        for q in recorded if isinstance(recorded, list) else []:
            if isinstance(q, str) and q:
                _safe_remove(q, tmp)
        _safe_remove(tmp / f"review-{cid}.json", tmp)
        try:
            leftovers = sorted(tmp.glob(f"evidence-{cid}-*"))
        except OSError:
            leftovers = []
        for q in leftovers:
            _safe_remove(q, tmp)
        # samples and evidence echo the prompts: delete them, the hashes stay in the record
        _safe_remove(_cdir(cid) / "samples.json", _cdir(cid))
        _safe_remove(_cdir(cid) / "evidence", _cdir(cid))
        attest_dir = paths.home() / "attest"
        try:
            tickets = sorted(attest_dir.glob(f"ticket-{cid}-*.json"))
        except OSError:
            tickets = []
        for q in tickets:
            _safe_remove(q, attest_dir)
    except Exception as e:  # noqa: BLE001 - never undo a decision
        _warn(f"cleanup failed: {type(e).__name__}")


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
    """Attestation key for a guarded argv (subcommand first, interpreter stripped)."""
    if argv and argv[0] == "propose" and len(argv) >= 2:
        return attest.key_for("propose", argv[1])  # manifest path as typed
    if (
        argv
        and argv[0] in ("review", "approve", "reject", "rollback", "trial-input", "evidence")
        and len(argv) >= 2
    ):
        return attest.key_for(argv[0], argv[1])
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
    if not os.path.lexists(root):
        return ["(payload removed: the candidate is closed)"]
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
        if rec.get("schema") == SCHEMA:
            _check_evidence_binding(rec, doc)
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
        if rec.get("schema") == SCHEMA and ap.get("evidence_hash") != rec.get("evidence_hash"):
            raise LifecycleError("approval is not bound to the current evidence")
    return m


def _check_evidence_binding(rec: dict, doc: dict) -> None:
    cid = rec["id"]
    eh = rec.get("evidence_hash")
    if not eh or doc.get("evidence_hash") != eh:
        raise LifecycleError("review is not bound to the evidence (evidence_hash mismatch)")
    lj = _read_json(_cdir(cid) / "lint.json", "lint.json")
    if _canon_hash(lj) != rec.get("lint_hash"):
        raise LifecycleError("lint hash mismatch: lint.json was modified")
    if rec.get("samples_hash"):
        sj = _read_json(_cdir(cid) / "samples.json", "samples.json")
        if _canon_hash(sj) != rec["samples_hash"]:
            raise LifecycleError("samples hash mismatch: samples.json was modified")
    if _evidence().evidence_hash(cid) != eh:
        raise LifecycleError("evidence changed since the review (evidence_hash mismatch)")


def checks_label(rec: dict) -> str:
    """One-line description of the pre-review checks of a record (status and dialog)."""
    if rec.get("schema") != SCHEMA:
        return "no pre-review checks (pre-v1.3)"
    if rec.get("checks") == "skipped":
        return "pre-review checks skipped (privacy setting)"
    if rec.get("type") in CHECKED_TYPES:
        return "lint, trigger check and dry run"
    return "lint (static validation) only"


def _evidence():
    from . import evidence

    return evidence


def _review_doc(rec: dict) -> dict | None:
    try:
        d = json.loads((_cdir(rec["id"]) / "review.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    return d if isinstance(d, dict) else None


def _who(label: str, s: dict | None) -> list[str]:
    s = s or {}
    return [
        f"{label}: session_id={s.get('session_id')} agent_type={s.get('agent_type')} "
        f"agent_id={s.get('agent_id')}",
        f"  model={s.get('model')} at {_fmt_ts(s.get('ts'))}",
        *([f"  NOTE: {SAME_TIER_NOTE}"] if s.get("same_tier") else []),
        *(["  NOTE: creator tier unknown"] if label == "Creator" and not s.get("model") else []),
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
        *_evidence().summary(rec),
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
    if not os.path.lexists(_cdir(cid) / "payload"):
        raise LifecycleError("payload no longer exists (removed after install or reject)")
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
        cr, rv = r.get("creator") or {}, r.get("reviewer") or {}
        row["creator_session"] = cr.get("session_id")
        row["creator_agent_id"] = cr.get("agent_id")
        row["creator_model"] = cr.get("model")
        row["reviewer_session"] = rv.get("session_id")
        row["reviewer_agent_id"] = rv.get("agent_id")
        row["reviewer_model"] = rv.get("model")
        row["pre_review_checks"] = checks_label(r)
        row["note"] = SAME_TIER_NOTE if rv.get("same_tier") else None
        if row["note"] is None and not cr.get("model"):
            row["note"] = "creator tier unknown"
        rows.append(row)
    return rows


# ----------------------------------------------------------------------------- propose
def _cleanup_paths(payload: Path, argv: list[str]) -> list[str]:
    """Source paths to delete after the candidate closes (canonical, recorded once)."""
    out = [os.path.realpath(payload)]
    if len(argv) >= 2:
        m = os.path.abspath(argv[1])
        out.append(os.path.join(os.path.realpath(os.path.dirname(m)), os.path.basename(m)))
    return out


def pre_review_checks_enabled() -> bool:
    """False only when ~/.claude-reuse/config.json has `pre_review_checks` = false.

    Any other value or a malformed file keeps the checks on (a bad file must never lower them).
    """
    try:
        with open(paths.home() / "config.json", encoding="utf-8") as f:
            cfg = json.load(f)
    except (OSError, ValueError):
        return True
    return not (isinstance(cfg, dict) and cfg.get("pre_review_checks") is False)


def _samples_arg(argv: list[str]) -> str | None:
    """Path after an optional trailing `--samples` in a propose argv."""
    if len(argv) == 3:
        return None
    if len(argv) == 5 and argv[3] == "--samples" and argv[4]:
        return argv[4]
    raise LifecycleError("propose takes <manifest> <payload> [--samples <file>]")


def _plain_text_ok(s: str) -> bool:
    return all(c in "\n\t" or (ord(c) >= 32 and ord(c) != 127) for c in s)


def _read_samples_file(raw: str) -> tuple[dict, str]:
    """Validate the samples file (13.5) and return (stored doc, file path)."""
    tmp = Path(os.path.realpath(paths.home() / "tmp"))
    ap = os.path.normcase(os.path.abspath(raw))
    rel = None
    for base in (os.path.abspath(paths.home() / "tmp"), str(tmp)):
        try:
            rel = Path(ap).relative_to(Path(os.path.normcase(base)))
            break
        except ValueError:
            continue
    if rel is None or not rel.parts:
        raise LifecycleError("samples file must be inside the reuse tmp directory")
    cur = tmp
    for part in rel.parts:
        cur = cur / part
        if not os.path.lexists(cur):
            raise LifecycleError("samples file does not exist")
        if _is_link(cur):
            raise LifecycleError("samples file must not be a symlink or junction")
    if not cur.is_file():
        raise LifecycleError("samples file must be a regular file")
    try:
        if cur.stat().st_size > MAX_SAMPLES_BYTES:
            raise LifecycleError(f"samples file is over {MAX_SAMPLES_BYTES} bytes")
        data = cur.read_bytes()
    except OSError as e:
        raise LifecycleError(f"cannot read samples file: {e.strerror or e}") from None
    if len(data) > MAX_SAMPLES_BYTES:
        raise LifecycleError(f"samples file is over {MAX_SAMPLES_BYTES} bytes")
    try:
        doc = json.loads(data.decode("utf-8-sig"))
    except ValueError:
        raise LifecycleError("samples file is not valid UTF-8 JSON") from None
    if not isinstance(doc, dict) or set(doc) != {"positive", "negative"}:
        raise LifecycleError('samples must be {"positive": [...], "negative": [...]}')
    out = {}
    for key, lo, hi in (("positive", 2, 3), ("negative", 1, 2)):
        items = doc[key]
        if not isinstance(items, list) or not all(isinstance(x, str) for x in items):
            raise LifecycleError(f"samples '{key}' must be a list of strings")
        if not lo <= len(items) <= hi:
            raise LifecycleError(f"samples '{key}' needs {lo} to {hi} entries")
        for x in items:
            if not x.strip() or len(x) > MAX_SAMPLE_CHARS or not _plain_text_ok(x):
                raise LifecycleError(
                    f"each sample must be non-empty, at most {MAX_SAMPLE_CHARS} characters, "
                    "with no control characters except newline and tab"
                )
        out[key] = [x.strip() for x in items]
    folded = [x.casefold() for x in out["positive"] + out["negative"]]
    if len(set(folded)) != len(folded):
        raise LifecycleError("samples must be distinct (positives and negatives)")
    return out, str(cur)


def _check_sample_signatures(samples: dict, cluster: dict) -> None:
    sig = cluster.get("sig")
    if not isinstance(sig, list) or not sig:
        raise LifecycleError("cluster has no stored signature to verify the samples against")
    for x in samples["positive"]:
        s = tokens.signature(x)
        if s is None:
            raise LifecycleError(
                "a positive sample has no usable signature (needs 4 or more content words, "
                "no leading '/', no governance words)"
            )
        if not tokens.similar(s, sig):
            raise LifecycleError("sample does not match the repeated task")


def _payload_texts(files: list[tuple[str, Path]]) -> dict[str, str]:
    return {rel: full.read_bytes().decode("utf-8", errors="replace") for rel, full in files}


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
    samples_raw = _samples_arg(argv)
    checks = "enabled" if pre_review_checks_enabled() else "skipped"
    checked = checks == "enabled" and m["type"] in CHECKED_TYPES
    if samples_raw is not None and m["type"] not in CHECKED_TYPES:
        raise LifecycleError("samples apply to skill and agent candidates only")
    texts = _payload_texts(files)
    lint_doc = lint.check(m["type"], m, texts, inv.inventory(m["workspace"]))
    if lint_doc.get("errors"):
        raise LifecycleError(
            "static validation failed: " + "; ".join(str(e) for e in lint_doc["errors"][:8])
        )
    samples = samples_file = None
    if checked:
        doc_name = "SKILL.md" if m["type"] == "skill" else m["name"] + ".md"
        if len(texts[doc_name].encode("utf-8")) > MAX_DRYRUN_DOC_BYTES:
            raise LifecycleError("too large to dry-run; split it")
        if samples_raw is None:
            raise LifecycleError(
                "samples are required (--samples <file>) unless pre_review_checks is false"
            )
        samples, samples_file = _read_samples_file(samples_raw)
        _evidence().check_fit(m["name"], texts[doc_name], samples)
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
        if samples is not None:
            _check_sample_signatures(samples, cluster)
        att = _consume(argv, "propose")
        sid = att.get("session_id")
        if not isinstance(sid, str) or not sid:
            raise LifecycleError("attestation has no session_id")
        if att.get("agent_type") == REVIEWER_AGENT:
            raise LifecycleError(f"the {REVIEWER_AGENT} agent cannot propose candidates")
        creator = {
            "session_id": sid,
            "agent_type": att.get("agent_type"),
            "agent_id": att.get("agent_id"),
            "model": att.get("model"),
            "ts": att.get("ts"),
        }
        cid = time.strftime("%Y%m%d") + "-" + uuid.uuid4().hex[:6]
        cdir = _cdir(cid)
        try:
            _copy_files(files, cdir / "payload")
            write_json(f"candidates/{cid}/manifest.json", m)
            write_json(f"candidates/{cid}/lint.json", lint_doc)
            if samples is not None:
                write_json(f"candidates/{cid}/samples.json", samples)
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
                "cleanup": _cleanup_paths(payload, argv)
                + ([os.path.realpath(samples_file)] if samples_file else []),
                "schema": SCHEMA,
                "checks": checks,
                "lint_hash": _canon_hash(lint_doc),
                "samples_hash": _canon_hash(samples) if samples is not None else None,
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
            checks=checks,
            lint_warnings=len(lint_doc.get("warnings") or []),
        )
    return cid


# ----------------------------------------------------------------------------- evidence commands
def trial_input(cid: str, kind: str, n, *, argv: list[str] | None = None) -> str:
    """Mint a trial ticket and return the prompt (attested; the ticket is what the guard checks)."""
    argv = list(sys.argv[1:] if argv is None else argv)
    with state_lock():
        _get(cid)
        _consume(argv, "trial-input")
        return _evidence().mint_ticket(cid, kind, n)


def void_trial_input(prompt: str) -> None:
    """Withdraw the ticket of a prompt that could not be delivered (does not burn a run)."""
    _evidence().void_ticket(prompt)


def record_evidence(cid: str, kind: str, n, raw: bytes, *, argv: list[str] | None = None) -> None:
    """Record a tester reply (attested: the attesting session must be the candidate's creator)."""
    argv = list(sys.argv[1:] if argv is None else argv)
    with state_lock():
        _get(cid)
        att = _consume(argv, "evidence")
        _evidence().record(cid, kind, n, raw, session_id=att.get("session_id"))
        audit.append("evidence", id=cid, kind=kind, n=n, session=att.get("session_id"))


def evidence_show(cid: str) -> str:
    _get(cid)
    return _evidence().show(cid)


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


def _review_evidence_rules(rec: dict, v: str, blocking: list, non_blocking: list) -> str | None:
    """v1.3 review rules (13.4, 13.8); returns the evidence hash to bind (None: pre-v1.3)."""
    if rec.get("schema") != SCHEMA:
        return None
    ev = _evidence()
    cid = rec["id"]
    if ev.applies(rec):
        missing = ev.presence_errors(rec)
        if missing:
            raise LifecycleError(
                "evidence is incomplete, review refused: " + "; ".join(missing[:5])
            )
        mentioned = "\n".join(blocking + non_blocking)
        absent = [
            t
            for t in ev.failed_trigger_tokens(cid)
            if not re.search(rf"(?<![\w-]){re.escape(t)}(?![\w-])", mentioned)
        ]
        if absent:
            raise LifecycleError(
                "every failed trigger run must be named in blocking or non_blocking; "
                "missing: " + ", ".join(absent)
            )
        if v == "approve-for-human" and ev.positives_selected(cid) == 0:
            raise LifecycleError(
                "no positive sample selected this candidate in any trigger run; "
                "an approve-for-human verdict is refused (revise or reject)"
            )
    return ev.evidence_hash(cid)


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
        ev_hash = _review_evidence_rules(rec, v, blocking, non_blocking)
        att = _consume(argv, "review")
        vsha = att.get("verdict_sha")
        if not isinstance(vsha, str) or not vsha:
            raise LifecycleError("attestation has no verdict_sha; refusing")
        if hashlib.sha256(bytes(raw)).hexdigest() != vsha:
            raise LifecycleError("verdict file changed after the guard attested it; refusing")
        sid = att.get("session_id")
        if not isinstance(sid, str) or not sid:
            raise LifecycleError("attestation has no session_id")
        if att.get("agent_type") != REVIEWER_AGENT:
            raise LifecycleError(f"reviewer agent_type must be '{REVIEWER_AGENT}'")
        agent_id = att.get("agent_id")
        if not isinstance(agent_id, str) or not agent_id.strip():
            raise LifecycleError(
                "attestation has no agent_id: the review must be made by the reviewer subagent"
            )
        model = att.get("model")
        if not isinstance(model, str) or not model.strip():
            raise LifecycleError(
                "attestation has no model; reviews need Claude Code 2.1.345 or later"
            )
        ok, reason, same_tier = _reviewer_model_ok(model, (rec.get("creator") or {}).get("model"))
        if not ok:
            raise LifecycleError(reason)
        if agent_id == (rec.get("creator") or {}).get("agent_id"):
            raise LifecycleError("reviewer is not independent: same agent as the creator")
        cwds = [att.get("cwd"), os.getcwd(), rec.get("workspace")]
        for cwd in dict.fromkeys(c for c in cwds if isinstance(c, str) and c):
            ok, why = _reviewer_agent_ok(cwd)
            if not ok:
                raise LifecycleError(f"reviewer definition not trusted: {why}")
        doc = {
            "verdict": v,
            "verdict_sha": vsha,
            "payload_hash": rec["payload_hash"],
            "manifest_hash": rec["manifest_hash"],
            "cluster": rec["cluster"],
            "blocking": blocking,
            "non_blocking": non_blocking,
            **({"evidence_hash": ev_hash} if ev_hash else {}),
            "reviewer": {
                "session_id": sid,
                "agent_id": agent_id,
                "agent_type": att.get("agent_type"),
                "model": model,
                "same_tier": bool(same_tier),
                "ts": time.time(),
            },
        }
        write_json(f"candidates/{cid}/review.json", doc)
        new = VERDICTS[v]
        extra = {"evidence_hash": ev_hash} if ev_hash else {}
        _commit(cid, "review", new, review_hash=_canon_hash(doc), reviewer=doc["reviewer"], **extra)
        if new == "rejected":
            _reset_cluster(rec["cluster"], cid)
        elif new == "needs-revision":
            ledger_api.set_cluster_state(rec["cluster"], "signaled")
        audit.append(
            "reviewed",
            id=cid,
            verdict=v,
            session=sid,
            agent_id=agent_id,
            model=model,
            same_tier=bool(same_tier),
            verdict_sha=vsha,
        )
        if new == "rejected":
            _cleanup(_get(cid))


# ----------------------------------------------------------------------------- human commands
def _target_free(rec: dict) -> Path:
    target = Path(rec["target"])
    if os.path.lexists(target):
        raise LifecycleError(f"target exists (no supersession): {target}")
    _check_collision(rec["name"], rec["workspace"])
    return target


def load_hint(rec: dict, target) -> str:
    """How the installed asset takes effect (text only; nothing is reloaded by BuildMe).

    Claude Code names a skill or agent from the `name:` in its own frontmatter, which
    normally equals the manifest name; the text says so instead of asserting it.
    """
    kind, name = rec.get("type"), rec.get("name")
    if kind == "skill":
        return (
            "Available now in this session. If it is not listed, run /reload-skills or restart "
            "Claude Code (a first install into a new skills folder needs a restart). Invoke it "
            f"by the name in its frontmatter (normally /{name}) or ask for it by name; Claude "
            "may also pick it automatically when a request matches its description."
        )
    if kind == "agent":
        return (
            "Available now (the next delegation uses it). If Claude cannot find it, restart "
            "Claude Code (a first install into a new agents folder needs a restart). Ask for "
            f'it by the name in its frontmatter (normally "use the {name} agent"); automatic '
            "delegation happens only when a request matches its description."
        )
    if kind == "script":
        return (
            f"It never runs automatically. Its files are in {target}; run the script there "
            "explicitly."
        )
    return "Takes effect in your next Claude Code session (rules are loaded at launch)."


def approve(
    cid: str, approver: str | None = None, *, argv=None, os_user: str | None = None
) -> None:
    """Approve and install in one step (terminal with typed id, or a fresh dialog attestation)."""
    via = _authority("approve", cid, argv)
    argv = list(sys.argv[1:] if argv is None else argv)
    if via == "session":
        user = os_user or _os_user()
        name = approver.strip() if isinstance(approver, str) and approver.strip() else user
        by = f"{name} (os_user={user}, via=session)"
    else:
        name = approver if approver is not None else os_user
        if not isinstance(name, str) or not name.strip():
            raise LifecycleError("approver name is required")
        by = f"{name.strip()} (os_user={os_user})" if os_user else name.strip()
    rec = _get(cid)
    _require_state(rec, "approve")
    _integrity(rec, review=True)
    target = _target_free(
        rec
    )  # before the confirmation, so the user never confirms a doomed install
    _show(rec)
    if via == "terminal":
        _confirm(cid, f"approve and install to {target}")
    with state_lock():
        rec = _get(cid)
        _require_state(rec, "approve")
        _integrity(rec, review=True)
        target = _target_free(rec)
        if via == "session":
            _consume(argv, "approve")
        approval = {
            "by": by,
            "ts": time.time(),
            "payload_hash": rec["payload_hash"],
            "manifest_hash": rec["manifest_hash"],
            "review_hash": rec["review_hash"],
        }
        if rec.get("schema") == SCHEMA:
            approval["evidence_hash"] = rec.get("evidence_hash")
        _commit(cid, "approve", "approved", approval=approval)
        audit.append("approved", id=cid, by=by, payload_hash=rec["payload_hash"], via=via)
        try:
            _do_install(cid, adopt=False)
        except (LifecycleError, OSError) as e:
            raise LifecycleError(
                f"approved {cid}, but the install failed: {e}. The approval is kept; "
                f"fix the cause, then run: reusectl promote {cid}"
            ) from None
    print(f"approved and installed {cid} -> {target}.\n{load_hint(rec, target)}")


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


def _adoptable(rec: dict, target: Path) -> bool:
    """A target left by an install that crashed before being recorded (same tree)."""
    try:
        return tree_hash(target) == rec["payload_hash"]
    except (ValueError, OSError):
        return False


def _do_install(cid: str, *, adopt: bool) -> tuple[Path, str]:
    """Install the approved payload (caller holds the lock); record, mark done, audit, clean up."""
    rec = _get(cid)
    _require_state(rec, "promote")
    m = _integrity(rec, review=True, approval=True)
    target = Path(rec["target"])
    installed = None
    adopted = False
    if os.path.lexists(target):
        if adopt and _adoptable(rec, target):
            installed = rec["payload_hash"]
            adopted = True
        else:
            raise LifecycleError(f"target exists (no supersession): {target}")
    else:
        _check_collision(rec["name"], rec["workspace"])
    if installed is None:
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
    audit.append("promoted", id=cid, target=str(target), hash=installed, adopted=adopted)
    _cleanup(_get(cid))
    return target, installed


def promote(cid: str) -> None:
    """Retry the install of an approved candidate (approve normally does it in one step)."""
    require_human()
    rec = _get(cid)
    _require_state(rec, "promote")
    _integrity(rec, review=True, approval=True)
    target = Path(rec["target"])
    if os.path.lexists(target):
        if not _adoptable(rec, target):
            raise LifecycleError(f"target exists (no supersession): {target}")
    else:
        _check_collision(rec["name"], rec["workspace"])
    _show(rec)
    _confirm(cid, f"promote '{rec['name']}' to {target}")
    with state_lock():
        _do_install(cid, adopt=True)
    print(f"promoted {cid} -> {target}.\n{load_hint(rec, target)}")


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


def rollback(cid: str, *, argv=None) -> None:
    via = _authority("rollback", cid, argv)
    argv = list(sys.argv[1:] if argv is None else argv)
    rec = _get(cid)
    _require_state(rec, "rollback")
    _integrity(rec, payload=False)
    state = _target_state(rec)
    _show(rec)
    if state == "gone":
        print("Note: the target no longer exists; nothing will be removed.")
    if via == "terminal":
        _confirm(cid, f"roll back '{rec['name']}' (removes {rec['target']})")
    with state_lock():
        rec = _get(cid)
        _require_state(rec, "rollback")
        _integrity(rec, payload=False)
        state = _target_state(rec)
        target = Path(rec["target"])
        if via == "session":
            _consume(argv, "rollback")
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
        audit.append("rolled-back", id=cid, target=str(target), removed=state == "intact", via=via)
    print(f"rolled back {cid}.")


def reject(cid: str, reason: str, *, argv=None) -> None:
    via = _authority("reject", cid, argv)
    argv = list(sys.argv[1:] if argv is None else argv)
    if not isinstance(reason, str) or not reason.strip():
        raise LifecycleError("a reason is required")
    rec = _get(cid)
    _require_state(rec, "reject")
    _show(rec)
    if via == "terminal":
        _confirm(cid, f"reject '{rec['name']}'")
    with state_lock():
        rec = _get(cid)
        _require_state(rec, "reject")
        if via == "session":
            _consume(argv, "reject")
        _commit(cid, "reject", "rejected", reject_reason=reason.strip())
        _reset_cluster(rec["cluster"], cid)  # skipped while another candidate is open
        audit.append("rejected", id=cid, reason=reason.strip(), via=via)
        _cleanup(_get(cid))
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
