"""Lifecycle state machine, integrity and independence tests (fake ledger_api)."""

from __future__ import annotations

import hashlib
import io
import json
import os
import shutil
import sys
import time
import types
from pathlib import Path

import pytest

from reusectl_core import attest, audit, hashing, inventory, ledger_api, lifecycle, sessions
from reusectl_core.lifecycle import LifecycleError

FIX = Path(__file__).parent / "fixtures" / "candidates"
REAL_REQUIRE_HUMAN = lifecycle.require_human
REAL_REVIEWER_OK = lifecycle._reviewer_agent_ok
REAL_MODEL_OK = lifecycle._reviewer_model_ok
REQUIRED = ["name", "type", "scope", "target", "workspace", "cluster", "rationale", "dedup_report"]
STATUSES = [
    "inactive",
    "reviewed",
    "needs-revision",
    "rejected",
    "approved",
    "promoted",
    "rolled-back",
]


def fake_model_policy(reviewer_model, creator_model):
    """Stand-in for models.reviewer_ok: 'weak-*' is refused, equal models are the same tier."""
    if reviewer_model.startswith("weak-"):
        return False, f"reviewer model '{reviewer_model}' is below the author's tier", False
    return True, "", reviewer_model == creator_model


class FakeLedger:
    def __init__(self, ws):
        self.ws = str(ws)
        self.clusters = {"c1": {"id": "c1", "state": "signaled", "cooldown_until": 0}}
        self.calls = []

    def get_cluster(self, cid):
        c = self.clusters.get(cid)
        return dict(c) if c else None

    def set_cluster_state(self, cid, state, cooldown=False):
        self.calls.append((cid, state, cooldown))
        c = self.clusters[cid]
        c["state"] = state
        c["cooldown_until"] = time.time() + 14 * 86400 if cooldown else 0

    def workspaces(self, cid):
        return {self.ws}


class Env:
    def __init__(self, rhome, tmp_path):
        self.rhome = rhome
        self.tmp = tmp_path
        self.ws = tmp_path / "ws"
        self.ws.mkdir()
        self.claude = Path.home() / ".claude"
        self.ledger = FakeLedger(self.ws)
        self.n = 0
        self.mp = None

    # --- builders
    def payload(self, name="demo", type="skill", in_home_tmp=False):
        self.n += 1
        base = (self.rhome / "tmp") if in_home_tmp else (self.tmp / "tmp")
        d = base / f"p{self.n}" / name
        d.mkdir(parents=True)
        if type == "skill":
            shutil.copytree(FIX / "skill", d, dirs_exist_ok=True)
        elif type in ("agent", "rule"):
            shutil.copy(FIX / "agent" / "agent.md", d / f"{name}.md")
        else:
            shutil.copytree(FIX / "script", d, dirs_exist_ok=True)
        doc = d / "SKILL.md" if type == "skill" else d / f"{name}.md"
        if type != "script" and doc.is_file():  # keep the frontmatter name equal to the manifest
            text = doc.read_text("utf-8")
            doc.write_text(text.replace("name: demo", f"name: {name}", 1), "utf-8", newline="")
        return d

    def target_rel(self, name, type):
        sub = {
            "skill": ".claude/skills",
            "agent": ".claude/agents",
            "rule": ".claude/rules",
            "script": "scripts/reuse",
        }.get(type, ".claude/skills")
        return f"{sub}/{name}" + (".md" if type in ("agent", "rule") else "")

    def manifest(self, name="demo", type="skill", **over):
        m = {
            "name": name,
            "type": type,
            "scope": "workspace",
            "target": self.target_rel(name, type),
            "workspace": str(self.ws),
            "cluster": "c1",
            "rationale": "because",
            "dedup_report": "nothing similar",
            "tests": "run it",
        }
        m.update(over)
        return {k: v for k, v in m.items() if v is not None}

    def session(self, sid, agent_type="main", model="model-x", nested=False):
        sessions.put(
            sid, {"model": model, "agent_type": agent_type, "nested": nested, "ts": time.time()}
        )

    def attest(
        self,
        argv,
        sid,
        agent_type="main",
        agent_id=None,
        sha_argv=None,
        verdict_sha=None,
        model="",
        **extra,
    ):
        key = lifecycle.attest_key(argv)
        rec = {
            "session_id": sid,
            "agent_type": agent_type,
            "model": model,
            "command_sha": attest.command_sha(sha_argv or argv),
        }
        if agent_id:
            rec["agent_id"] = agent_id
        if verdict_sha:
            rec["verdict_sha"] = verdict_sha
        rec.update(extra)
        attest.write(key, rec)

    def rattest(self, argv, verdict_sha, sha_argv=None, **kw):
        """Attestation as the guard writes it for a call made by the reuse-reviewer subagent."""
        kw.setdefault("agent_id", "rev-1")
        kw.setdefault("model", "claude-opus-4-1")
        self.attest(
            argv,
            "reviewer",
            agent_type="reuse-reviewer",
            sha_argv=sha_argv,
            verdict_sha=verdict_sha,
            **kw,
        )

    def vbytes(self, cid, v=None, **kw):
        return json.dumps(v if v is not None else self.verdict(cid, **kw)).encode("utf-8")

    def propose(
        self,
        name="demo",
        type="skill",
        sid="creator",
        manifest=None,
        payload=None,
        with_attest=True,
        model="model-x",
        agent_type="main",
        agent_id=None,
        manifest_path="m.json",
        **over,
    ):
        m = manifest if manifest is not None else self.manifest(name, type, **over)
        p = payload if payload is not None else self.payload(name, type)
        argv = ["propose", manifest_path, str(p)]
        if with_attest:
            self.attest(argv, sid, agent_type=agent_type, agent_id=agent_id, model=model)
        return lifecycle.propose(m, p, argv=argv)

    def verdict(self, cid, verdict="approve-for-human", **over):
        v = {
            "hash": lifecycle.hash_of(cid),
            "verdict": verdict,
            "blocking": [],
            "non_blocking": ["nit"],
        }
        v.update(over)
        return v

    def review(
        self,
        cid,
        verdict="approve-for-human",
        sid="reviewer",
        agent_type="reuse-reviewer",
        agent_id="rev-1",
        model="claude-opus-4-1",
        v=None,
        with_attest=True,
        raw=None,
        vsha="auto",
    ):
        argv = ["review", cid, "v.json"]
        if raw is None:
            raw = self.vbytes(cid, v) if v is not None else self.vbytes(cid, verdict=verdict)
        if vsha == "auto":
            vsha = hashlib.sha256(raw).hexdigest()
        if with_attest:
            self.attest(
                argv, sid, agent_type=agent_type, agent_id=agent_id, verdict_sha=vsha, model=model
            )
        return lifecycle.review(cid, argv=argv, verdict_bytes=raw)

    def reviewed(self, **kw):
        cid = self.propose(**kw)
        self.review(cid)
        return cid

    def approved(self, **kw):
        """A candidate left in 'approved' (the install after the approval failed)."""
        cid = self.reviewed(**kw)
        self.last_cid = cid

        def boom(*a, **k):
            raise LifecycleError("simulated install failure")

        with self.mp.context() as m:
            m.setattr(lifecycle, "_install", boom)
            with pytest.raises(LifecycleError, match="promote"):
                lifecycle.approve(cid, "alice")
        assert self.rec(cid)["status"] == "approved"
        return cid

    def promoted(self, **kw):
        """approve is approve-and-install: one call leaves the candidate promoted."""
        cid = self.reviewed(**kw)
        self.last_cid = cid
        lifecycle.approve(cid, "alice")
        return cid

    # --- state access
    def events(self):
        lines = (self.rhome / "state" / "audit.jsonl").read_text("utf-8").splitlines()
        return [json.loads(ln) for ln in lines if ln]

    def rec(self, cid):
        return json.loads((self.rhome / "state" / "candidates.json").read_text("utf-8"))[cid]

    def edit_state(self, cid, **fields):
        p = self.rhome / "state" / "candidates.json"
        data = json.loads(p.read_text("utf-8"))
        data[cid].update(fields)
        p.write_text(json.dumps(data), "utf-8")

    def edit_manifest(self, cid, **fields):
        p = self.rhome / "candidates" / cid / "manifest.json"
        m = json.loads(p.read_text("utf-8"))
        m.update(fields)
        p.write_text(json.dumps(m), "utf-8")

    def cdir(self, cid):
        return self.rhome / "candidates" / cid

    def target(self, cid):
        return Path(self.rec(cid)["target"])

    def inject(self, status, cid="20260101-abcdef"):
        """Insert a candidate record directly in `status` (for state-machine tests)."""
        p = self.rhome / "state" / "candidates.json"
        p.parent.mkdir(parents=True, exist_ok=True)
        data = json.loads(p.read_text("utf-8")) if p.exists() else {}
        data[cid] = {
            "id": cid,
            "status": status,
            "cluster": "c1",
            "name": "x",
            "type": "skill",
            "scope": "workspace",
            "workspace": str(self.ws),
            "target": "x",
            "manifest_hash": "0",
            "payload_hash": "0",
            "review_hash": None,
        }
        p.write_text(json.dumps(data), "utf-8")
        return cid


@pytest.fixture
def env(rhome, tmp_path, monkeypatch):
    e = Env(rhome, tmp_path)
    e.mp = monkeypatch
    # the legacy suite proposes without samples: opt out of the v1.3 sample/trigger/dry-run checks
    rhome.mkdir(parents=True, exist_ok=True)
    (rhome / "config.json").write_text('{"pre_review_checks": false}', encoding="utf-8")
    monkeypatch.setattr(lifecycle, "_reviewer_agent_ok", lambda cwd: (True, ""))
    monkeypatch.setattr(lifecycle, "_reviewer_model_ok", fake_model_policy)
    monkeypatch.setattr(ledger_api, "get_cluster", e.ledger.get_cluster)
    monkeypatch.setattr(ledger_api, "set_cluster_state", e.ledger.set_cluster_state)
    monkeypatch.setattr(ledger_api, "workspaces", e.ledger.workspaces)
    monkeypatch.setattr(lifecycle, "require_human", lambda: None)
    answers = []
    e.answers = answers

    def fake_input(prompt=""):
        if not answers:
            return e.last_cid
        a = answers.pop(0)
        if isinstance(a, BaseException):
            raise a
        return a

    e.last_cid = ""
    monkeypatch.setattr("builtins.input", fake_input)
    return e


def link(src, dst, is_dir=False):
    try:
        os.symlink(src, dst, target_is_directory=is_dir)
    except (OSError, NotImplementedError):
        pytest.skip("symlinks unavailable")


def say_id(env, cid):
    env.last_cid = cid


# ------------------------------------------------------------------ propose happy paths
@pytest.mark.parametrize("type", ["skill", "agent", "rule", "script"])
def test_propose_ok_workspace(env, type):
    cid = env.propose("demo", type)
    rec = env.rec(cid)
    assert rec["status"] == "inactive" and rec["type"] == type and rec["cluster"] == "c1"
    assert rec["creator"]["session_id"] == "creator"
    assert rec["creator"]["model"] == "model-x"
    for k in ("manifest_hash", "payload_hash"):
        assert len(rec[k]) == 64
    assert rec["review_hash"] is None
    assert rec["target"] == str(Path(os.path.realpath(env.ws)) / env.target_rel("demo", type))
    assert (env.cdir(cid) / "manifest.json").is_file()
    assert (env.cdir(cid) / "payload").is_dir()
    assert not (env.cdir(cid) / "payload" / "manifest.json").exists()
    assert lifecycle.hash_of(cid) == rec["payload_hash"]
    assert env.ledger.calls[-1] == ("c1", "candidate", False)
    assert audit.verify()[0]


def test_propose_ok_global(env):
    m = env.manifest("gdemo", "skill", scope="global", target="~/.claude/skills/gdemo")
    cid = env.propose("gdemo", "skill", manifest=m)
    assert env.rec(cid)["target"] == str(Path(os.path.realpath(env.claude / "skills")) / "gdemo")


def test_creator_session_stored(env):
    cid = env.propose(sid="sess-42")
    assert env.rec(cid)["creator"]["session_id"] == "sess-42"


# ------------------------------------------------------------------ propose refusals
@pytest.mark.parametrize("field", REQUIRED)
def test_propose_missing_field(env, field):
    m = env.manifest()
    del m[field]
    with pytest.raises(LifecycleError, match=field):
        env.propose(manifest=m)


@pytest.mark.parametrize("field", REQUIRED)
def test_propose_empty_field(env, field):
    m = env.manifest()
    m[field] = "  "
    with pytest.raises(LifecycleError):
        env.propose(manifest=m)


@pytest.mark.parametrize(
    "bad",
    [{"scope": "universe"}, {"type": "combo"}, {"type": "hook"}, {"scope": 3}, {"name": ["a"]}],
)
def test_propose_bad_values(env, bad):
    with pytest.raises(LifecycleError):
        env.propose(manifest=env.manifest(**bad))


def test_propose_manifest_not_dict(env):
    with pytest.raises(LifecycleError):
        env.propose(manifest=["x"])


@pytest.mark.parametrize(
    "target",
    [
        ".claude/skills",  # the allowlist root itself
        ".claude/skills/",
        ".claude",
        "scripts/reuse",
        ".claude/skills/../agents/demo",
        ".claude/skills/demo/../../../../x",
        "../outside/.claude/skills/demo",
        ".claude/skills/sub/demo",  # parent is not the allowlisted dir
        ".claude/agents/demo",  # wrong dir for a skill
        ".claude/skills/other",  # name mismatch
        "",
    ],
)
def test_propose_bad_target_relative(env, target):
    with pytest.raises(LifecycleError):
        env.propose(manifest=env.manifest(target=target))


def test_propose_absolute_target_outside_workspace(env, tmp_path):
    out = tmp_path / "elsewhere" / ".claude" / "skills" / "demo"
    with pytest.raises(LifecycleError):
        env.propose(manifest=env.manifest(target=str(out)))


def test_propose_global_scope_relative_target_refused(env):
    with pytest.raises(LifecycleError):
        env.propose(manifest=env.manifest(scope="global", target=".claude/skills/demo"))


def test_propose_global_root_refused(env):
    with pytest.raises(LifecycleError):
        env.propose(manifest=env.manifest(scope="global", target="~/.claude/skills"))


def test_propose_script_global_refused(env):
    with pytest.raises(LifecycleError):
        env.propose("demo", "script", scope="global", target="~/.claude/scripts/reuse/demo")


@pytest.mark.parametrize(
    "name",
    [
        "reuse-reviewer",
        "Reuse-Reviewer",
        "REUSE-CANDIDATE",
        "reusectl",
        "ReuseCtl-helper",
        "x-claude-reuse",
        "BuildMe",
    ],
)
def test_propose_protected_names(env, name):
    with pytest.raises(LifecycleError, match="protected"):
        env.propose(manifest=env.manifest(name, "skill"), payload=env.payload(name))


@pytest.mark.parametrize("name", ["a/b", "a\\b", "..", "-lead", "has space", "a" * 80, "x."])
def test_propose_bad_names(env, name):
    with pytest.raises(LifecycleError):
        env.propose(
            manifest=env.manifest(name, "skill", target=f".claude/skills/{name}"),
            payload=env.payload("ok"),
        )


def test_collision_global_skill(env):
    (env.claude / "skills" / "Demo").mkdir(parents=True)
    (env.claude / "skills" / "Demo" / "SKILL.md").write_text("---\nname: Demo\n---\n", "utf-8")
    with pytest.raises(LifecycleError, match="collision"):
        env.propose("demo", "skill")


def test_collision_cross_scope_agent_vs_skill(env):
    (env.ws / ".claude" / "agents").mkdir(parents=True)
    (env.ws / ".claude" / "agents" / "demo.md").write_text("x", "utf-8")
    with pytest.raises(LifecycleError, match="collision"):
        env.propose("demo", "skill")  # lint requires lowercase names, so no case difference


def test_collision_plugin(env):
    p = env.claude / "plugins" / "cache" / "mk" / "plug" / "1.0" / "commands"
    p.mkdir(parents=True)
    (p / "demo.md").write_text("---\ndescription: d\n---\n", "utf-8")
    with pytest.raises(LifecycleError, match="collision"):
        env.propose("demo", "skill")


def test_collision_plugin_frontmatter_name(env):
    p = env.claude / "plugins" / "cache" / "mk" / "plug" / "skills" / "other"
    p.mkdir(parents=True)
    (p / "SKILL.md").write_text("---\nname: demo\n---\n", "utf-8")
    with pytest.raises(LifecycleError, match="collision"):
        env.propose("demo", "skill")


def test_collision_rechecked_at_promote(env):
    cid = env.approved()
    (env.claude / "agents").mkdir(parents=True)
    (env.claude / "agents" / "demo.md").write_text("x", "utf-8")
    with pytest.raises(LifecycleError, match="collision"):
        lifecycle.promote(cid)
    assert env.rec(cid)["status"] == "approved"


def test_target_exists_refused_at_propose(env):
    t = env.ws / ".claude" / "skills" / "demo"
    t.mkdir(parents=True)
    with pytest.raises(LifecycleError):
        env.propose("demo", "skill")


def test_payload_dir_symlink_refused(env):
    real = env.payload("real")
    ln = env.tmp / "ln"
    link(real, ln, True)
    with pytest.raises(LifecycleError):
        env.propose(payload=ln)


def test_payload_file_symlink_refused(env):
    p = env.payload()
    target = env.tmp / "secret.txt"
    target.write_text("s", "utf-8")
    link(target, p / "leak.md")
    with pytest.raises(LifecycleError):
        env.propose(payload=p)


def test_payload_dangling_symlink_refused(env):
    p = env.payload()
    link(env.tmp / "nope", p / "dangling.md")
    with pytest.raises(LifecycleError):
        env.propose(payload=p)


def test_payload_subdir_symlink_refused(env):
    p = env.payload()
    other = env.tmp / "otherdir"
    other.mkdir()
    link(other, p / "sub", True)
    with pytest.raises(LifecycleError):
        env.propose(payload=p)


def test_payload_empty_refused(env):
    d = env.tmp / "empty"
    d.mkdir()
    with pytest.raises(LifecycleError, match="empty"):
        env.propose(payload=d)


def test_payload_only_empty_dirs_refused(env):
    d = env.tmp / "dirs"
    (d / "a" / "b").mkdir(parents=True)
    with pytest.raises(LifecycleError, match="empty"):
        env.propose(payload=d)


def test_payload_oversized_refused(env, monkeypatch):
    monkeypatch.setattr(lifecycle, "MAX_PAYLOAD_BYTES", 100)
    p = env.payload()
    (p / "big.md").write_bytes(b"x" * 200)
    with pytest.raises(LifecycleError, match="large"):
        env.propose(payload=p)


def test_payload_too_many_files_refused(env, monkeypatch):
    monkeypatch.setattr(lifecycle, "MAX_PAYLOAD_FILES", 2)
    p = env.payload()
    (p / "a.md").write_text("a", "utf-8")
    with pytest.raises(LifecycleError, match="many"):
        env.propose(payload=p)


def test_payload_missing_or_file_refused(env, tmp_path):
    with pytest.raises(LifecycleError):
        env.propose(payload=tmp_path / "nope")
    f = tmp_path / "f.md"
    f.write_text("x", "utf-8")
    with pytest.raises(LifecycleError):
        env.propose(payload=f)


@pytest.mark.parametrize("fname", ["manifest.json", "MANIFEST.JSON"])
def test_manifest_inside_payload_refused(env, fname):
    p = env.payload()
    (p / fname).write_text("{}", "utf-8")
    with pytest.raises(LifecycleError, match="manifest"):
        env.propose(payload=p)


def test_payload_inside_state_refused(env):
    d = env.rhome / "state" / "evil"
    d.mkdir(parents=True)
    shutil.copy(FIX / "skill" / "SKILL.md", d / "SKILL.md")
    with pytest.raises(LifecycleError):
        env.propose(payload=d)


def test_skill_requires_skill_md(env):
    p = env.payload()
    (p / "SKILL.md").unlink()
    with pytest.raises(LifecycleError, match="SKILL.md"):
        env.propose(payload=p)


def test_agent_payload_must_be_single_named_md(env):
    p = env.payload("demo", "agent")
    (p / "extra.md").write_text("x", "utf-8")
    with pytest.raises(LifecycleError):
        env.propose("demo", "agent", payload=p)
    p2 = env.payload("demo", "agent")
    (p2 / "demo.md").rename(p2 / "wrong.md")
    with pytest.raises(LifecycleError):
        env.propose("demo", "agent", payload=p2)
    p3 = env.payload("demo", "agent")
    (p3 / "sub").mkdir()
    (p3 / "sub" / "x.md").write_text("x", "utf-8")
    (p3 / "demo.md").unlink()
    with pytest.raises(LifecycleError):
        env.propose("demo", "agent", payload=p3)


def test_open_candidate_exists(env):
    env.propose("one", "skill")
    with pytest.raises(LifecycleError, match="open"):
        env.propose("two", "skill")


@pytest.mark.parametrize("status", ["inactive", "reviewed", "approved"])
def test_open_statuses_block_new_propose(env, status):
    env.inject(status)
    with pytest.raises(LifecycleError, match="open"):
        env.propose()


@pytest.mark.parametrize("status", ["needs-revision", "rejected", "rolled-back", "promoted"])
def test_closed_statuses_do_not_block(env, status):
    env.inject(status)
    assert env.propose("two", "skill")


def test_unknown_cluster(env):
    with pytest.raises(LifecycleError, match="cluster"):
        env.propose(cluster="nope")


def test_cooldown_refused(env):
    env.ledger.clusters["c1"]["cooldown_until"] = time.time() + 1000
    with pytest.raises(LifecycleError, match="cooldown"):
        env.propose()


def test_cluster_not_signaled_refused(env):
    env.ledger.clusters["c1"]["state"] = "counting"
    with pytest.raises(LifecycleError):
        env.propose()


def test_workspace_not_seen_in_cluster(env, tmp_path):
    other = tmp_path / "other"
    other.mkdir()
    with pytest.raises(LifecycleError, match="workspace"):
        env.propose(manifest=env.manifest(workspace=str(other)))


def test_workspace_relative_refused(env):
    with pytest.raises(LifecycleError):
        env.propose(manifest=env.manifest(workspace="ws"))


def test_propose_without_attestation_refused(env):
    with pytest.raises(LifecycleError, match="attest"):
        env.propose(with_attest=False)
    assert not (env.rhome / "state" / "candidates.json").exists() or not json.loads(
        (env.rhome / "state" / "candidates.json").read_text("utf-8")
    )


def test_propose_attestation_command_mismatch(env):
    p = env.payload()
    argv = ["propose", "m.json", str(p)]
    env.session("creator")
    env.attest(argv, "creator", sha_argv=["propose", "other", str(p)])
    with pytest.raises(LifecycleError, match="attest"):
        lifecycle.propose(env.manifest(), p, argv=argv)


def test_propose_attestation_single_use(env):
    p = env.payload()
    argv = ["propose", "m.json", str(p)]
    env.session("creator")
    env.attest(argv, "creator")
    lifecycle.propose(env.manifest(), p, argv=argv)
    p2 = env.payload("two")
    with pytest.raises(LifecycleError):
        lifecycle.propose(env.manifest("two"), p2, argv=argv)


def test_failed_propose_leaves_nothing(env, monkeypatch):
    def boom(*a, **k):
        raise RuntimeError("ledger down")

    monkeypatch.setattr(ledger_api, "set_cluster_state", boom)
    with pytest.raises(RuntimeError):
        env.propose()
    assert lifecycle.status() == []
    cdir = env.rhome / "candidates"
    assert not cdir.exists() or not list(cdir.iterdir())


def test_needs_revision_allows_repropose(env):
    cid = env.propose()
    env.review(cid, "revise")
    assert env.rec(cid)["status"] == "needs-revision"
    assert env.ledger.clusters["c1"]["state"] == "signaled"
    cid2 = env.propose("demo2", "skill", sid="creator2")
    assert cid2 != cid


# ------------------------------------------------------------------ review
def test_review_approve_for_human(env):
    cid = env.propose()
    env.review(cid, model="claude-opus-4-1")
    rec = env.rec(cid)
    assert rec["status"] == "reviewed" and len(rec["review_hash"]) == 64
    review = json.loads((env.cdir(cid) / "review.json").read_text("utf-8"))
    assert review["reviewer"]["session_id"] == "reviewer"
    assert review["reviewer"]["agent_id"] == "rev-1"
    assert review["reviewer"]["model"] == "claude-opus-4-1"
    assert review["reviewer"]["agent_type"] == "reuse-reviewer"
    assert review["payload_hash"] == rec["payload_hash"]


def test_review_model_comes_from_attestation_not_verdict_or_sessions(env):
    cid = env.propose()
    env.session("reviewer", agent_type="reuse-reviewer", model="sessions-table-haiku")
    v = env.verdict(cid, reviewer_model="claimed-best", model="x", reviewer_session="creator")
    env.review(cid, model="stamped-opus-5", v=v)
    review = json.loads((env.cdir(cid) / "review.json").read_text("utf-8"))
    assert review["reviewer"]["model"] == "stamped-opus-5"
    assert review["reviewer"]["session_id"] == "reviewer"


def test_review_needs_no_sessions_table_entry(env):
    cid = env.propose()
    assert sessions.get("reviewer") is None
    env.review(cid)
    assert env.rec(cid)["status"] == "reviewed"


def test_review_revise(env):
    cid = env.propose()
    env.review(cid, "revise")
    assert env.rec(cid)["status"] == "needs-revision"
    assert env.ledger.calls[-1] == ("c1", "signaled", False)


def test_review_reject_cooldown(env):
    cid = env.propose()
    env.review(cid, "reject")
    assert env.rec(cid)["status"] == "rejected"
    assert env.ledger.calls[-1] == ("c1", "counting", True)


def test_review_hash_mismatch(env):
    cid = env.propose()
    with pytest.raises(LifecycleError, match="hash"):
        env.review(cid, v=env.verdict(cid, hash="0" * 64))
    assert env.rec(cid)["status"] == "inactive"


def test_review_payload_tampered_after_propose(env):
    cid = env.propose()
    v = env.verdict(cid)
    (env.cdir(cid) / "payload" / "SKILL.md").write_text("evil", "utf-8")
    with pytest.raises(LifecycleError, match="payload"):
        env.review(cid, v=v)


def test_review_manifest_tampered(env):
    cid = env.propose()
    env.edit_manifest(cid, rationale="changed")
    with pytest.raises(LifecycleError, match="manifest"):
        env.review(cid)


def test_review_no_attestation(env):
    cid = env.propose()
    with pytest.raises(LifecycleError, match="attest"):
        env.review(cid, with_attest=False)


def test_review_same_session_as_creator_is_allowed(env):
    cid = env.propose(sid="same")
    env.review(cid, sid="same")
    assert env.rec(cid)["status"] == "reviewed"


def test_review_reviewer_agent_id_equals_creator_agent_id(env):
    cid = env.propose(agent_id="agent-7")
    with pytest.raises(LifecycleError, match="creator"):
        env.review(cid, agent_id="agent-7")
    assert env.rec(cid)["status"] == "inactive"


def test_review_creator_is_subagent_but_different_id_ok(env):
    cid = env.propose(agent_id="agent-7", agent_type="general-purpose")
    env.review(cid, agent_id="agent-8")
    assert env.rec(cid)["status"] == "reviewed"
    assert env.rec(cid)["creator"]["agent_id"] == "agent-7"
    assert env.rec(cid)["creator"]["agent_type"] == "general-purpose"


@pytest.mark.parametrize("agent_type", ["main", "general-purpose", "", "Reuse-Reviewer"])
def test_review_wrong_agent_type(env, agent_type):
    cid = env.propose()
    with pytest.raises(LifecycleError, match="agent"):
        env.review(cid, agent_type=agent_type)


@pytest.mark.parametrize("agent_id", [None, "", "  "])
def test_review_missing_agent_id(env, agent_id):
    cid = env.propose()
    with pytest.raises(LifecycleError, match="agent_id|subagent"):
        env.review(cid, agent_id=agent_id)
    assert env.rec(cid)["status"] == "inactive"


@pytest.mark.parametrize("model", [None, "", "  "])
def test_review_missing_model(env, model):
    cid = env.propose()
    with pytest.raises(LifecycleError, match="2.1.345"):
        env.review(cid, model=model)


@pytest.mark.parametrize("model", ["weak-1", "weak-model"])
def test_review_refused_when_model_policy_says_no(env, model):
    cid = env.propose()
    with pytest.raises(LifecycleError, match="below the author's tier"):
        env.review(cid, model=model)
    assert env.rec(cid)["status"] == "inactive"


@pytest.mark.parametrize("model", ["claude-big-9", "OTHER", "vendor.Model-X[1m]"])
def test_review_model_stamped_as_given(env, model):
    cid = env.propose()
    env.review(cid, model=model)
    assert env.rec(cid)["reviewer"]["model"] == model


def test_review_policy_receives_reviewer_and_creator_models(env, monkeypatch):
    cid = env.propose(model="author-model")
    seen = []

    def spy(r, c):
        seen.append((r, c))
        return True, "", False

    monkeypatch.setattr(lifecycle, "_reviewer_model_ok", spy)
    env.review(cid, model="reviewer-model")
    assert seen == [("reviewer-model", "author-model")]


def test_same_tier_is_recorded_audited_and_shown(env, capsys):
    cid = env.propose(model="same-model")
    env.review(cid, model="same-model")
    rec = env.rec(cid)
    assert rec["reviewer"]["same_tier"] is True
    ev = [e for e in env.events() if e["event"] == "reviewed"][-1]["data"]
    assert ev["same_tier"] is True
    row = lifecycle.status(cid)[0]
    assert row["note"] == lifecycle.SAME_TIER_NOTE
    assert "no stronger model was used" in row["note"]
    lifecycle._show(rec)
    assert "same capability tier as the author; no stronger model was used" in (
        capsys.readouterr().out
    )


def test_stronger_reviewer_has_no_same_tier_note(env, capsys):
    cid = env.propose(model="author-model")
    env.review(cid, model="stronger-model")
    assert env.rec(cid)["reviewer"]["same_tier"] is False
    assert lifecycle.status(cid)[0]["note"] is None
    lifecycle._show(env.rec(cid))
    assert "no stronger model" not in capsys.readouterr().out


def test_unknown_creator_model_shows_creator_tier_unknown(env, capsys):
    cid = env.propose(model="")
    env.review(cid, model="stronger-model")
    assert lifecycle.status(cid)[0]["note"] == "creator tier unknown"
    lifecycle._show(env.rec(cid))
    assert "creator tier unknown" in capsys.readouterr().out


def test_model_policy_seam_forwards_to_models_module(env, monkeypatch):
    import reusectl_core

    fake = types.ModuleType("reusectl_core.models")
    fake.reviewer_ok = lambda r, c: (False, f"{r}/{c}", True)
    monkeypatch.setitem(sys.modules, "reusectl_core.models", fake)
    monkeypatch.setattr(reusectl_core, "models", fake, raising=False)
    assert REAL_MODEL_OK("r1", "c1") == (False, "r1/c1", True)


def test_review_refused_when_reviewer_definition_shadowed_or_changed(env, monkeypatch):
    cid = env.propose()
    seen = []

    def bad(cwd):
        seen.append(cwd)
        return False, "project agent shadows reuse-reviewer"

    monkeypatch.setattr(lifecycle, "_reviewer_agent_ok", bad)
    with pytest.raises(LifecycleError, match="shadows reuse-reviewer"):
        env.review(cid)
    assert seen and env.rec(cid)["status"] == "inactive"


def test_reviewer_seam_forwards_to_installinfo(env, monkeypatch):
    """The seam forwards to installinfo.reviewer_agent_ok (lazy import)."""
    import reusectl_core

    calls = []
    fake = types.ModuleType("reusectl_core.installinfo")

    def ok(cwd):
        calls.append(cwd)
        return False, "manifest hash differs"

    fake.reviewer_agent_ok = ok
    monkeypatch.setitem(sys.modules, "reusectl_core.installinfo", fake)
    monkeypatch.setattr(reusectl_core, "installinfo", fake, raising=False)
    assert REAL_REVIEWER_OK("/some/cwd") == (False, "manifest hash differs")
    assert calls == ["/some/cwd"]


@pytest.mark.parametrize(
    "bad",
    [
        "maybe",
        "",
        None,
        "APPROVE-FOR-HUMAN",
        ["approve-for-human"],
    ],
)
def test_review_bad_verdict(env, bad):
    cid = env.propose()
    with pytest.raises(LifecycleError, match="verdict"):
        env.review(cid, v=env.verdict(cid, verdict=bad))
    assert env.rec(cid)["status"] == "inactive"


@pytest.mark.parametrize("v", [None, "str", [1], 3])
def test_review_verdict_not_dict(env, v):
    cid = env.propose()
    argv = ["review", cid, "v.json"]
    raw = json.dumps(v).encode("utf-8")
    env.rattest(argv, hashlib.sha256(raw).hexdigest())
    with pytest.raises(LifecycleError, match="verdict"):
        lifecycle.review(cid, argv=argv, verdict_bytes=raw)


@pytest.mark.parametrize("raw", [b"", b"{not json", b"\xff\xfe\x00bad", None])
def test_review_verdict_bytes_unparsable(env, raw):
    cid = env.propose()
    argv = ["review", cid, "v.json"]
    env.rattest(argv, "0" * 64)
    with pytest.raises(LifecycleError, match="verdict"):
        lifecycle.review(cid, argv=argv, verdict_bytes=raw)


def test_review_blocking_not_list(env):
    cid = env.propose()
    with pytest.raises(LifecycleError, match="blocking"):
        env.review(cid, v=env.verdict(cid, blocking="oops"))


def test_review_attestation_replay_refused(env):
    cid = env.propose()
    with pytest.raises(LifecycleError):
        env.review(cid, agent_type="main")  # refused after the attestation was consumed
    argv = ["review", cid, "v.json"]
    with pytest.raises(LifecycleError, match="attest"):
        lifecycle.review(cid, argv=argv, verdict_bytes=env.vbytes(cid))


def test_review_unknown_and_malformed_ids(env):
    for cid in ("20260101-abcdef", "../x", "", "a b"):
        with pytest.raises(LifecycleError):
            lifecycle.review(cid, argv=["review", cid or "x", "v"], verdict_bytes=b"{}")


def test_review_command_sha_mismatch(env):
    cid = env.propose()
    argv = ["review", cid, "v.json"]
    env.rattest(argv, None, sha_argv=["review", cid, "other.json"])
    with pytest.raises(LifecycleError, match="attest"):
        lifecycle.review(cid, argv=argv, verdict_bytes=env.vbytes(cid))


# ------------------------------------------------------------------ approve
def test_approve_ok_and_output(env, capsys):
    cid = env.reviewed(model="creator-model", agent_id="cre-9")
    say_id(env, cid)
    lifecycle.approve(cid, "alice")
    out = capsys.readouterr().out
    rec = env.rec(cid)
    assert rec["status"] == "promoted"  # approve is approve-and-install
    assert rec["approval"]["by"] == "alice"
    assert env.target(cid).is_dir() and rec["promoted_hash"] == rec["payload_hash"]
    for s in (
        "creator",
        "reviewer",
        "claude-opus-4-1",
        "creator-model",
        "reuse-reviewer",
        "cre-9",
        "rev-1",
        cid,
        rec["payload_hash"],
        rec["target"],
        "SKILL.md",
    ):
        assert s in out, s
    assert "UTC" in out or "Z" in out
    assert "/reload-skills" in out and "Restart Claude Code to load it" not in out


def test_load_hint_per_type():
    skill = lifecycle.load_hint({"type": "skill", "name": "notes-sum"}, "/t")
    assert "/reload-skills" in skill and "/notes-sum" in skill and "restart" in skill.lower()
    assert "matches its description" in skill and "frontmatter" in skill
    agent = lifecycle.load_hint({"type": "agent", "name": "risk-rev"}, "/t")
    assert "use the risk-rev agent" in agent and "restart Claude Code" in agent
    rule = lifecycle.load_hint({"type": "rule", "name": "r"}, "/t")
    assert "next Claude Code session" in rule
    script = lifecycle.load_hint({"type": "script", "name": "s", "target": "raw"}, "/w/scripts/s")
    assert "never runs automatically" in script and "/w/scripts/s" in script
    assert "raw" not in script and "run the script there" in script
    assert lifecycle.load_hint({"type": "weird"}, "/t") == rule
    assert lifecycle.load_hint({}, "/t") == rule
    for hint in (skill, agent, rule, script):
        assert "Restart Claude Code to load it" not in hint


def test_approve_asks_once_with_install_wording(env, monkeypatch):
    cid = env.reviewed()
    prompts = []

    def ask(prompt=""):
        prompts.append(prompt)
        return cid

    monkeypatch.setattr("builtins.input", ask)
    lifecycle.approve(cid, "alice")
    assert len(prompts) == 1
    assert f"approve and install to {env.target(cid)}" in prompts[0]
    assert env.rec(cid)["status"] == "promoted"


def test_approve_audit_has_approved_then_promoted(env):
    cid = env.promoted()
    events = [e for e in env.events() if e["data"].get("id") == cid]
    names = [e["event"] for e in events]
    assert names.index("approved") < names.index("promoted")
    assert audit.verify()[0]


def test_approve_target_exists_refused_before_confirmation(env, monkeypatch):
    cid = env.reviewed()
    t = env.target(cid)
    t.mkdir(parents=True)
    (t / "mine.md").write_text("mine", "utf-8")

    def never(prompt=""):
        raise AssertionError("must not ask for confirmation")

    monkeypatch.setattr("builtins.input", never)
    with pytest.raises(LifecycleError, match="exists"):
        lifecycle.approve(cid, "alice")
    assert env.rec(cid)["status"] == "reviewed"
    assert (t / "mine.md").read_text("utf-8") == "mine"


def test_approve_collision_refused_before_confirmation(env, monkeypatch):
    cid = env.reviewed()
    (env.claude / "agents").mkdir(parents=True)
    (env.claude / "agents" / "demo.md").write_text("x", "utf-8")

    def never(prompt=""):
        raise AssertionError("must not ask for confirmation")

    monkeypatch.setattr("builtins.input", never)
    with pytest.raises(LifecycleError, match="collision"):
        lifecycle.approve(cid, "alice")
    assert env.rec(cid)["status"] == "reviewed"


def test_approve_install_failure_keeps_approval_and_payload(env, monkeypatch, capsys):
    cid = env.reviewed()
    say_id(env, cid)

    def boom(*a, **k):
        raise OSError("disk full")

    with monkeypatch.context() as m:
        m.setattr(lifecycle.shutil, "copytree", boom)
        with pytest.raises(LifecycleError) as ei:
            lifecycle.approve(cid, "alice")
    assert f"promote {cid}" in str(ei.value) and "approved" in str(ei.value)
    rec = env.rec(cid)
    assert rec["status"] == "approved" and rec["approval"]["by"] == "alice"
    assert (env.cdir(cid) / "payload" / "SKILL.md").is_file()  # kept for the retry
    assert not env.target(cid).exists()
    names = [e["event"] for e in env.events()]
    assert "approved" in names and "promoted" not in names
    capsys.readouterr()
    lifecycle.promote(cid)  # the retry command
    assert "/reload-skills" in capsys.readouterr().out
    assert env.rec(cid)["status"] == "promoted" and env.target(cid).is_dir()
    assert [e for e in env.events() if e["event"] == "promoted"][-1]["data"]["adopted"] is False


def test_crash_after_install_before_record_is_adopted_by_promote(env, monkeypatch):
    cid = env.reviewed()
    say_id(env, cid)
    real = lifecycle._commit

    def crash_on_promote(c, cmd, new, **kw):
        if cmd == "promote":
            raise OSError("power cut")
        return real(c, cmd, new, **kw)

    monkeypatch.setattr(lifecycle, "_commit", crash_on_promote)
    with pytest.raises(LifecycleError, match=f"promote {cid}"):
        lifecycle.approve(cid, "alice")
    monkeypatch.setattr(lifecycle, "_commit", real)
    assert env.rec(cid)["status"] == "approved"
    t = env.target(cid)
    assert t.is_dir()  # installed but never recorded
    lifecycle.promote(cid)
    rec = env.rec(cid)
    assert rec["status"] == "promoted" and rec["promoted_hash"] == rec["payload_hash"]
    assert hashing.tree_hash(t) == rec["payload_hash"]
    assert env.ledger.calls[-1] == ("c1", "done", False)
    assert "promoted" in [e["event"] for e in env.events()]
    assert [e for e in env.events() if e["event"] == "promoted"][-1]["data"]["adopted"] is True
    lifecycle.rollback(cid)  # and it is a normal promoted asset afterwards
    assert not t.exists()


def test_promote_does_not_adopt_a_different_target(env):
    cid = env.approved()
    say_id(env, cid)
    t = env.target(cid)
    t.mkdir(parents=True)
    (t / "SKILL.md").write_text("not the payload", "utf-8")
    with pytest.raises(LifecycleError, match="exists"):
        lifecycle.promote(cid)
    assert (t / "SKILL.md").read_text("utf-8") == "not the payload"
    assert env.rec(cid)["status"] == "approved"


def test_adopted_target_with_extra_file_is_not_adopted(env):
    cid = env.approved()
    say_id(env, cid)
    shutil.copytree(env.cdir(cid) / "payload", env.target(cid))
    (env.target(cid) / "extra.md").write_text("e", "utf-8")
    with pytest.raises(LifecycleError, match="exists"):
        lifecycle.promote(cid)


def test_approve_wrong_id_aborts(env):
    cid = env.reviewed()
    env.answers.append("20260101-000000")
    with pytest.raises(LifecycleError, match="abort"):
        lifecycle.approve(cid, "alice")
    assert env.rec(cid)["status"] == "reviewed"


@pytest.mark.parametrize("exc", [EOFError(), KeyboardInterrupt()])
def test_approve_eof_and_interrupt(env, exc):
    cid = env.reviewed()
    env.answers.append(exc)
    with pytest.raises(LifecycleError, match="abort"):
        lifecycle.approve(cid, "alice")
    assert env.rec(cid)["status"] == "reviewed"


def test_approve_empty_approver(env):
    cid = env.reviewed()
    say_id(env, cid)
    with pytest.raises(LifecycleError):
        lifecycle.approve(cid, "  ")


@pytest.mark.parametrize(
    "cmd,args",
    [
        ("approve", ("x", "alice")),
        ("promote", ("x",)),
        ("rollback", ("x",)),
        ("reject", ("x", "r")),
    ],
)
def test_human_commands_refuse_non_tty(env, monkeypatch, cmd, args):
    monkeypatch.setattr(lifecycle, "require_human", REAL_REQUIRE_HUMAN)
    monkeypatch.setattr("sys.stdin", io.StringIO(""))
    cid = env.reviewed()
    with pytest.raises(LifecycleError, match="terminal|TTY|human"):
        getattr(lifecycle, cmd)(cid, *args[1:])
    assert env.rec(cid)["status"] == "reviewed"


def test_require_human_accepts_tty(monkeypatch):
    class Tty(io.StringIO):
        def isatty(self):
            return True

    monkeypatch.setattr("sys.stdin", Tty(""))
    REAL_REQUIRE_HUMAN()


def test_approve_manifest_status_tamper(env):
    cid = env.reviewed()
    say_id(env, cid)
    env.edit_manifest(cid, status="approved")
    with pytest.raises(LifecycleError, match="manifest"):
        lifecycle.approve(cid, "alice")


def test_approve_manifest_target_tamper(env):
    cid = env.reviewed()
    say_id(env, cid)
    env.edit_manifest(cid, target=".claude/skills/evil")
    with pytest.raises(LifecycleError, match="manifest"):
        lifecycle.approve(cid, "alice")


def test_approve_payload_edited_after_review(env):
    cid = env.reviewed()
    say_id(env, cid)
    (env.cdir(cid) / "payload" / "SKILL.md").write_text("changed", "utf-8")
    with pytest.raises(LifecycleError, match="payload"):
        lifecycle.approve(cid, "alice")


def test_approve_review_file_tampered(env):
    cid = env.reviewed()
    say_id(env, cid)
    p = env.cdir(cid) / "review.json"
    r = json.loads(p.read_text("utf-8"))
    r["reviewer"]["model"] = "forged"
    p.write_text(json.dumps(r), "utf-8")
    with pytest.raises(LifecycleError, match="review"):
        lifecycle.approve(cid, "alice")


def test_approve_tamper_during_prompt_is_caught(env, monkeypatch):
    cid = env.reviewed()

    def input_then_tamper(prompt=""):
        (env.cdir(cid) / "payload" / "SKILL.md").write_text("late edit", "utf-8")
        return cid

    monkeypatch.setattr("builtins.input", input_then_tamper)
    with pytest.raises(LifecycleError, match="payload"):
        lifecycle.approve(cid, "alice")
    assert env.rec(cid)["status"] == "reviewed"


# ------------------------------------------------------------------ promote
@pytest.mark.parametrize("type", ["skill", "agent", "rule", "script"])
def test_promote_installs(env, type, capsys):
    cid = env.approved(name="demo", type=type)
    say_id(env, cid)
    lifecycle.promote(cid)
    t = env.target(cid)
    rec = env.rec(cid)
    assert rec["status"] == "promoted"
    assert t.is_dir() == (type in ("skill", "script"))
    assert t.is_file() == (type in ("agent", "rule"))
    assert hashing.tree_hash(t) == rec["payload_hash"] == rec["promoted_hash"]
    assert env.ledger.calls[-1] == ("c1", "done", False)
    assert not (env.rhome / "staging" / cid).exists()
    assert not list(t.parent.parent.glob(".reuse-tmp-*"))
    assert str(t) in capsys.readouterr().out


def test_promote_global_skill(env):
    m = env.manifest("gdemo", "skill", scope="global", target="~/.claude/skills/gdemo")
    cid = env.approved(name="gdemo", manifest=m)
    lifecycle.promote(cid)
    assert (env.claude / "skills" / "gdemo" / "SKILL.md").is_file()


def test_promote_twice_refused(env):
    cid = env.promoted()
    with pytest.raises(LifecycleError):
        lifecycle.promote(cid)


def test_promote_before_approve_refused(env):
    cid = env.reviewed()
    with pytest.raises(LifecycleError, match="status|approved"):
        lifecycle.promote(cid)
    assert not env.target(cid).exists()


def test_promote_wrong_id_and_eof(env):
    cid = env.approved()
    for ans in ("nope", EOFError()):
        env.answers.append(ans)
        with pytest.raises(LifecycleError, match="abort"):
            lifecycle.promote(cid)
    assert env.rec(cid)["status"] == "approved"
    assert not env.target(cid).exists()
    assert not (env.rhome / "staging" / cid).exists()


def test_promote_payload_edited_after_approve(env):
    cid = env.approved()
    say_id(env, cid)
    (env.cdir(cid) / "payload" / "SKILL.md").write_text("evil", "utf-8")
    with pytest.raises(LifecycleError, match="payload"):
        lifecycle.promote(cid)
    assert not env.target(cid).exists()
    assert env.rec(cid)["status"] == "approved"


def test_promote_payload_file_added_after_approve(env):
    cid = env.approved()
    say_id(env, cid)
    (env.cdir(cid) / "payload" / "extra.md").write_text("e", "utf-8")
    with pytest.raises(LifecycleError, match="payload"):
        lifecycle.promote(cid)


def test_promote_symlink_planted_after_approve(env):
    cid = env.approved()
    say_id(env, cid)
    secret = env.tmp / "secret.md"
    secret.write_text("s", "utf-8")
    link(secret, env.cdir(cid) / "payload" / "leak.md")
    with pytest.raises(LifecycleError):
        lifecycle.promote(cid)
    assert not env.target(cid).exists()
    assert not (env.rhome / "staging" / cid).exists()


@pytest.mark.parametrize(
    "key,val",
    [
        ("status", "approved"),
        ("target", ".claude/skills/evil"),
        ("name", "other"),
        ("scope", "global"),
    ],
)
def test_promote_manifest_tamper(env, key, val):
    cid = env.approved()
    say_id(env, cid)
    env.edit_manifest(cid, **{key: val})
    with pytest.raises(LifecycleError, match="manifest"):
        lifecycle.promote(cid)
    assert not env.target(cid).exists()


def test_promote_state_target_tamper(env, tmp_path):
    cid = env.approved()
    say_id(env, cid)
    evil = tmp_path / "victim"
    env.edit_state(cid, target=str(evil))
    with pytest.raises(LifecycleError, match="target"):
        lifecycle.promote(cid)
    assert not evil.exists()


def test_promote_state_status_forged_without_review(env):
    cid = env.propose()
    say_id(env, cid)
    env.edit_state(cid, status="approved")
    with pytest.raises(LifecycleError, match="review"):
        lifecycle.promote(cid)
    assert not env.target(cid).exists()


def test_promote_state_status_forged_without_approval(env):
    cid = env.reviewed()
    say_id(env, cid)
    env.edit_state(cid, status="approved")
    with pytest.raises(LifecycleError, match="approv"):
        lifecycle.promote(cid)


def test_promote_review_verdict_tamper(env):
    cid = env.approved()
    say_id(env, cid)
    p = env.cdir(cid) / "review.json"
    r = json.loads(p.read_text("utf-8"))
    r["verdict"] = "revise"
    p.write_text(json.dumps(r), "utf-8")
    with pytest.raises(LifecycleError, match="review"):
        lifecycle.promote(cid)


def test_promote_target_exists_refused(env):
    cid = env.approved()
    say_id(env, cid)
    t = env.target(cid)
    t.mkdir(parents=True)
    (t / "mine.md").write_text("mine", "utf-8")
    with pytest.raises(LifecycleError, match="exists"):
        lifecycle.promote(cid)
    assert (t / "mine.md").read_text("utf-8") == "mine"
    assert env.rec(cid)["status"] == "approved"


def test_promote_target_dangling_symlink_refused(env):
    cid = env.approved()
    say_id(env, cid)
    t = env.target(cid)
    t.parent.mkdir(parents=True)
    link(env.tmp / "nowhere", t, True)
    with pytest.raises(LifecycleError, match="exists"):
        lifecycle.promote(cid)


def test_promote_target_created_between_check_and_install_dir(env, monkeypatch):
    cid = env.approved()
    say_id(env, cid)
    t = env.target(cid)
    real = os.rename

    def racing(src, dst, *a, **k):
        if Path(dst) == t:
            t.mkdir(parents=True)
            (t / "mine.md").write_text("mine", "utf-8")
        return real(src, dst, *a, **k)

    monkeypatch.setattr(os, "rename", racing)
    with pytest.raises(LifecycleError):
        lifecycle.promote(cid)
    monkeypatch.setattr(os, "rename", real)
    assert (t / "mine.md").read_text("utf-8") == "mine"
    assert not (t / "SKILL.md").exists()
    assert env.rec(cid)["status"] == "approved"
    assert not (env.rhome / "staging" / cid).exists()
    assert not list(t.parent.parent.glob(".reuse-tmp-*"))


def test_promote_target_created_between_check_and_install_file(env, monkeypatch):
    cid = env.approved(name="demo", type="agent")
    say_id(env, cid)
    t = env.target(cid)
    real = os.link

    def racing(src, dst, *a, **k):
        if Path(dst) == t:
            t.write_text("mine", "utf-8")
        return real(src, dst, *a, **k)

    monkeypatch.setattr(os, "link", racing)
    with pytest.raises(LifecycleError):
        lifecycle.promote(cid)
    monkeypatch.setattr(os, "link", real)
    assert t.read_text("utf-8") == "mine"
    assert env.rec(cid)["status"] == "approved"
    assert not (env.rhome / "staging" / cid).exists()
    assert not list(t.parent.parent.glob(".reuse-tmp-*"))


def test_promote_failure_leaves_no_staging(env, monkeypatch):
    cid = env.approved()
    say_id(env, cid)

    def boom(*a, **k):
        raise OSError("disk full")

    monkeypatch.setattr(lifecycle.shutil, "copytree", boom)
    with pytest.raises(LifecycleError):
        lifecycle.promote(cid)
    assert not (env.rhome / "staging" / cid).exists()
    assert not env.target(cid).exists()
    assert env.rec(cid)["status"] == "approved"


def test_promote_staged_copy_is_what_is_hashed(env, monkeypatch):
    """A swap of the payload between approval and staging must be caught on the staged copy."""
    cid = env.approved()
    say_id(env, cid)
    real = lifecycle._copy_files

    def swapping(files, dst):
        real(files, dst)
        (Path(dst) / "SKILL.md").write_text("swapped after copy", "utf-8")

    monkeypatch.setattr(lifecycle, "_copy_files", swapping)
    with pytest.raises(LifecycleError, match="staged"):
        lifecycle.promote(cid)
    assert not env.target(cid).exists()
    assert not (env.rhome / "staging" / cid).exists()


def test_promote_other_candidate_unaffected(env):
    cid = env.promoted()
    assert env.rec(cid)["status"] == "promoted"
    assert audit.verify()[0]


# ------------------------------------------------------------------ rollback
def test_rollback_ok_no_backup(env):
    cid = env.promoted()
    say_id(env, cid)
    t = env.target(cid)
    assert t.exists()
    lifecycle.rollback(cid)
    assert not t.exists()
    assert env.rec(cid)["status"] == "rolled-back"
    assert env.ledger.calls[-1] == ("c1", "counting", True)
    assert audit.verify()[0]


def test_rollback_file_target(env):
    cid = env.promoted(name="demo", type="agent")
    say_id(env, cid)
    lifecycle.rollback(cid)
    assert not env.target(cid).exists()


@pytest.mark.parametrize("edit", ["modify", "add", "delete"])
def test_rollback_refused_on_modified_target(env, edit):
    cid = env.promoted()
    say_id(env, cid)
    t = env.target(cid)
    if edit == "modify":
        (t / "SKILL.md").write_text("user edit", "utf-8")
    elif edit == "add":
        (t / "mine.md").write_text("mine", "utf-8")
    else:
        (t / "notes.md").unlink()
    with pytest.raises(LifecycleError, match="modified"):
        lifecycle.rollback(cid)
    assert t.exists()
    assert env.rec(cid)["status"] == "promoted"


def test_rollback_modified_file_target(env):
    cid = env.promoted(name="demo", type="rule")
    say_id(env, cid)
    env.target(cid).write_text("user edit", "utf-8")
    with pytest.raises(LifecycleError, match="modified"):
        lifecycle.rollback(cid)
    assert env.target(cid).read_text("utf-8") == "user edit"


def test_rollback_target_already_gone(env):
    cid = env.promoted()
    say_id(env, cid)
    shutil.rmtree(env.target(cid))
    lifecycle.rollback(cid)
    assert env.rec(cid)["status"] == "rolled-back"


def test_rollback_state_target_tamper_never_deletes_elsewhere(env, tmp_path):
    cid = env.promoted()
    say_id(env, cid)
    victim = tmp_path / "victim"
    victim.mkdir()
    (victim / "x.md").write_text("keep", "utf-8")
    env.edit_state(cid, target=str(victim))
    with pytest.raises(LifecycleError):
        lifecycle.rollback(cid)
    assert (victim / "x.md").exists()


def test_rollback_wrong_id_and_eof(env):
    cid = env.promoted()
    for ans in ("nope", EOFError()):
        env.answers.append(ans)
        with pytest.raises(LifecycleError, match="abort"):
            lifecycle.rollback(cid)
    assert env.target(cid).exists()


def test_rollback_symlinked_target_refused(env):
    cid = env.promoted()
    say_id(env, cid)
    t = env.target(cid)
    real = env.tmp / "moved"
    shutil.move(str(t), str(real))
    link(real, t, True)
    with pytest.raises(LifecycleError):
        lifecycle.rollback(cid)
    assert real.exists()


# ------------------------------------------------------------------ reject / decline
@pytest.mark.parametrize("stage", ["inactive", "needs-revision", "reviewed", "approved"])
def test_reject_from_allowed_states(env, stage):
    if stage == "inactive":
        cid = env.propose()
    elif stage == "needs-revision":
        cid = env.propose()
        env.review(cid, "revise")
    elif stage == "reviewed":
        cid = env.reviewed()
    else:
        cid = env.approved()
    say_id(env, cid)
    lifecycle.reject(cid, "not needed")
    rec = env.rec(cid)
    assert rec["status"] == "rejected" and rec["reject_reason"] == "not needed"
    assert env.ledger.calls[-1] == ("c1", "counting", True)
    assert env.ledger.clusters["c1"]["cooldown_until"] > time.time()


def test_reject_promoted_refused(env):
    cid = env.promoted()
    say_id(env, cid)
    with pytest.raises(LifecycleError, match="rollback|status"):
        lifecycle.reject(cid, "too late")
    assert env.target(cid).exists()


@pytest.mark.parametrize("reason", ["", "   "])
def test_reject_needs_reason(env, reason):
    cid = env.propose()
    say_id(env, cid)
    with pytest.raises(LifecycleError, match="reason"):
        lifecycle.reject(cid, reason)


def test_reject_works_on_tampered_candidate(env):
    cid = env.reviewed()
    say_id(env, cid)
    (env.cdir(cid) / "payload" / "SKILL.md").write_text("tampered", "utf-8")
    lifecycle.reject(cid, "tampered")
    assert env.rec(cid)["status"] == "rejected"


def test_reject_confirmation_required(env):
    cid = env.propose()
    env.answers.append("no")
    with pytest.raises(LifecycleError, match="abort"):
        lifecycle.reject(cid, "x")
    assert env.rec(cid)["status"] == "inactive"


def test_decline_returns_to_counting_with_cooldown(env):
    lifecycle.decline("c1", "retries only")
    assert env.ledger.calls[-1] == ("c1", "counting", True)


def test_decline_refuses_unknown_cluster_and_open_candidate(env):
    with pytest.raises(LifecycleError):
        lifecycle.decline("nope", "x")
    env.propose()
    with pytest.raises(LifecycleError, match="open"):
        lifecycle.decline("c1", "x")
    with pytest.raises(LifecycleError, match="reason"):
        lifecycle.decline("c1", "")


# ------------------------------------------------------------------ state machine
COMMANDS = ["review", "approve", "promote", "rollback", "reject"]
LEGAL = {
    "review": {"inactive"},
    "approve": {"reviewed"},
    "promote": {"approved"},
    "rollback": {"promoted"},
    "reject": {"inactive", "needs-revision", "reviewed", "approved"},
}


def _call(env, cmd, cid):
    if cmd == "review":
        argv = ["review", cid, "v.json"]
        raw = b'{"hash": "0", "verdict": "approve-for-human"}'
        env.rattest(argv, hashlib.sha256(raw).hexdigest())
        return lifecycle.review(cid, argv=argv, verdict_bytes=raw)
    if cmd == "approve":
        return lifecycle.approve(cid, "alice")
    if cmd == "reject":
        return lifecycle.reject(cid, "why")
    return getattr(lifecycle, cmd)(cid)


ILLEGAL = [(s, c) for s in STATUSES for c in COMMANDS if s not in LEGAL[c]]


@pytest.mark.parametrize("status,cmd", ILLEGAL)
def test_every_state_command_pair(env, status, cmd):
    cid = env.inject(status)
    say_id(env, cid)
    with pytest.raises(LifecycleError):
        _call(env, cmd, cid)
    assert env.rec(cid)["status"] == status
    assert env.ledger.calls == []


def test_review_illegal_state_does_not_burn_attestation(env):
    cid = env.inject("approved")
    argv = ["review", cid, "v.json"]
    raw = b'{"hash": "0", "verdict": "reject"}'
    env.rattest(argv, hashlib.sha256(raw).hexdigest())
    with pytest.raises(LifecycleError):
        lifecycle.review(cid, argv=argv, verdict_bytes=raw)
    assert attest.peek_fresh(lifecycle.attest_key(argv)) is not None


def test_transitions_table_matches_design():
    t = lifecycle.TRANSITIONS
    assert t["inactive"] == {"reviewed", "needs-revision", "rejected"}
    assert t["reviewed"] == {"approved", "rejected"}
    assert t["approved"] == {"promoted", "rejected"}
    assert t["promoted"] == {"rolled-back"}
    assert t["needs-revision"] == {"rejected"}
    assert t["rejected"] == set() and t["rolled-back"] == set()
    assert set(t) == set(STATUSES)


def test_commands_table_consistent_with_transitions():
    assert {k: set(v) for k, v in lifecycle.ALLOWED.items()} == LEGAL
    for cmd, states in lifecycle.ALLOWED.items():
        for s in states:
            assert lifecycle.TRANSITIONS[s], (cmd, s)


# ------------------------------------------------------------------ hash / status / inventory
def test_hash_of(env):
    cid = env.propose()
    assert lifecycle.hash_of(cid) == hashing.tree_hash(env.cdir(cid) / "payload")


def test_hash_of_unknown_and_bad_id(env):
    for cid in ("20260101-abcdef", "../../etc", ""):
        with pytest.raises(LifecycleError):
            lifecycle.hash_of(cid)


def test_hash_of_symlink_refused(env):
    cid = env.propose()
    secret = env.tmp / "s.md"
    secret.write_text("s", "utf-8")
    link(secret, env.cdir(cid) / "payload" / "l.md")
    with pytest.raises(LifecycleError):
        lifecycle.hash_of(cid)


def test_status_lists_and_filters(env):
    assert lifecycle.status() == []
    cid = env.propose()
    rows = lifecycle.status()
    assert [r["id"] for r in rows] == [cid]
    r = rows[0]
    for k in ("status", "name", "type", "scope", "cluster", "target", "payload_hash"):
        assert k in r
    assert lifecycle.status(cid) == rows
    with pytest.raises(LifecycleError):
        lifecycle.status("20260101-abcdef")


def test_status_corrupt_state_not_silently_reset(env):
    env.propose()
    (env.rhome / "state" / "candidates.json").write_text("{not json", "utf-8")
    with pytest.raises(LifecycleError, match="corrupt"):
        lifecycle.status()
    with pytest.raises(LifecycleError, match="corrupt"):
        env.propose("another", "skill")


def test_inventory_scans_and_skips(env):
    (env.claude / "skills" / "a").mkdir(parents=True)
    (env.claude / "skills" / "a" / "SKILL.md").write_text(
        "---\nname: alpha\ndescription: 'The alpha'\n---\n", "utf-8"
    )
    (env.claude / "skills" / "a" / "notes.md").write_text("not an asset", "utf-8")
    (env.claude / "agents").mkdir()
    (env.claude / "agents" / "bee.md").write_text("no frontmatter here", "utf-8")
    (env.claude / "CLAUDE.md").write_text("global rules", "utf-8")
    (env.claude / "projects" / "p").mkdir(parents=True)
    (env.claude / "projects" / "p" / "SKILL.md").write_text("junk", "utf-8")
    (env.claude / "session-state").mkdir()
    (env.claude / "session-state" / "agents.md").write_text("junk", "utf-8")
    plug = env.claude / "plugins" / "cache" / "m" / "p" / "1" / "commands"
    plug.mkdir(parents=True)
    (plug / "pc.md").write_text("---\ndescription: plugin cmd\n---\n", "utf-8")
    (env.claude / "plugins" / "cache" / "m" / "p" / "1" / "logs").mkdir()
    (env.claude / "plugins" / "cache" / "m" / "p" / "1" / "logs" / "commands.md").write_text(
        "x", "utf-8"
    )
    (env.ws / ".claude" / "rules").mkdir(parents=True)
    (env.ws / ".claude" / "rules" / "r.md").write_text("rule text", "utf-8")
    (env.ws / "CLAUDE.md").write_text("ws rules", "utf-8")
    (env.ws / "scripts" / "reuse").mkdir(parents=True)
    (env.ws / "scripts" / "reuse" / "tool.py").write_text("print(1)", "utf-8")
    items = inventory.inventory(env.ws)
    by = {Path(i["path"]).name: i for i in items}
    assert by["SKILL.md"]["name"] == "alpha" and by["SKILL.md"]["description"] == "The alpha"
    assert "notes.md" not in by
    assert by["bee.md"]["name"] == "bee" and by["bee.md"]["source"] == "global"
    assert by["pc.md"]["source"] == "plugin" and by["pc.md"]["description"] == "plugin cmd"
    assert by["r.md"]["source"] == "workspace"
    assert by["tool.py"]["kind"] == "script"
    assert sum(1 for i in items if i["kind"] == "claude-md") == 2
    assert not any("projects" in Path(i["path"]).parts for i in items)
    assert not any("session-state" in Path(i["path"]).parts for i in items)
    assert not any("logs" in Path(i["path"]).parts for i in items)


def test_inventory_missing_dirs_ok(env):
    assert inventory.inventory(env.ws) == []
    assert inventory.inventory(None) == []


def test_attest_key_by_subcommand():
    assert lifecycle.attest_key(["review", "cid1", "f.json"]) == attest.key_for("review", "cid1")
    assert lifecycle.attest_key(["propose", "m.json", "/p"]) == attest.key_for("propose", "m.json")
    with pytest.raises(LifecycleError):
        lifecycle.attest_key(["propose"])
    # empty-string agent_type/agent_id from the guard count as absent
    with pytest.raises(LifecycleError):
        lifecycle.attest_key(["status"])


# ------------------------------------------------------------------ full flow
def test_full_flow_audit_chain(env):
    cid = env.promoted()
    say_id(env, cid)
    lifecycle.rollback(cid)
    ok, n = audit.verify()
    assert ok and n >= 5
    events = [
        json.loads(ln)["event"]
        for ln in (env.rhome / "state" / "audit.jsonl").read_text("utf-8").splitlines()
    ]
    for e in ("proposed", "reviewed", "approved", "promoted", "rolled-back"):
        assert e in events


# ------------------------------------------------------------------ I3: verdict binding
def test_review_requires_verdict_sha(env):
    cid = env.propose()
    with pytest.raises(LifecycleError, match="verdict_sha"):
        env.review(cid, vsha=None)
    assert env.rec(cid)["status"] == "inactive"


def test_review_verdict_swapped_after_attestation(env):
    cid = env.propose()
    good = env.vbytes(cid)
    swapped = env.vbytes(cid, verdict="approve-for-human", non_blocking=["different"])
    with pytest.raises(LifecycleError, match="changed"):
        env.review(cid, raw=swapped, vsha=hashlib.sha256(good).hexdigest())
    assert env.rec(cid)["status"] == "inactive"


def test_review_verdict_sha_bound_into_review_hash(env):
    cid = env.reviewed()
    p = env.cdir(cid) / "review.json"
    doc = json.loads(p.read_text("utf-8"))
    assert doc["verdict_sha"] and len(doc["verdict_sha"]) == 64
    doc["verdict_sha"] = "0" * 64
    p.write_text(json.dumps(doc), "utf-8")
    env.last_cid = cid
    with pytest.raises(LifecycleError, match="review"):
        lifecycle.approve(cid, "alice")


def test_review_verdict_positional_bytes_also_accepted(env):
    cid = env.propose()
    raw = env.vbytes(cid)
    argv = ["review", cid, "v.json"]
    env.rattest(argv, hashlib.sha256(raw).hexdigest())
    lifecycle.review(cid, raw, argv=argv)
    assert env.rec(cid)["status"] == "reviewed"


# ------------------------------------------------------------------ C1: links in the allowlist
def mkjunction(target, linkpath):
    target, linkpath = Path(target), Path(linkpath)
    target.mkdir(parents=True, exist_ok=True)
    linkpath.parent.mkdir(parents=True, exist_ok=True)
    try:
        if os.name == "nt":
            import _winapi

            _winapi.CreateJunction(str(target), str(linkpath))
        else:
            os.symlink(target, linkpath, target_is_directory=True)
    except (OSError, NotImplementedError, ImportError, AttributeError):
        pytest.skip("cannot create link/junction")


def test_junction_scripts_reuse_to_global_claude_refused(env):
    mkjunction(env.claude, env.ws / "scripts" / "reuse")
    m = env.manifest("commands", "script", target="scripts/reuse/commands")
    with pytest.raises(LifecycleError, match="symlink|junction"):
        env.propose(manifest=m, payload=env.payload("commands", "script"))
    assert not (env.claude / "commands").exists()


@pytest.mark.parametrize("type", ["skill", "agent", "rule"])
def test_junction_ws_asset_dir_refused(env, type):
    sub = {"skill": "skills", "agent": "agents", "rule": "rules"}[type]
    mkjunction(env.tmp / "elsewhere", env.ws / ".claude" / sub)
    with pytest.raises(LifecycleError, match="symlink|junction"):
        env.propose("demo", type)
    assert not list((env.tmp / "elsewhere").iterdir())


def test_junction_ws_dotclaude_refused(env):
    mkjunction(env.tmp / "elsewhere", env.ws / ".claude")
    with pytest.raises(LifecycleError, match="symlink|junction"):
        env.propose("demo", "skill")


def test_junction_global_asset_dir_refused(env):
    mkjunction(env.tmp / "elsewhere", env.claude / "skills")
    m = env.manifest("gdemo", "skill", scope="global", target="~/.claude/skills/gdemo")
    with pytest.raises(LifecycleError, match="symlink|junction"):
        env.propose("gdemo", "skill", manifest=m)


def test_junction_global_dotclaude_refused(env):
    mkjunction(env.tmp / "elsewhere", env.claude)
    m = env.manifest("gdemo", "skill", scope="global", target="~/.claude/skills/gdemo")
    with pytest.raises(LifecycleError, match="symlink|junction"):
        env.propose("gdemo", "skill", manifest=m)


def test_junction_created_after_approve_refused_at_promote(env):
    m = env.manifest("commands", "script", target="scripts/reuse/commands")
    cid = env.approved(name="commands", type="script", manifest=m)
    say_id(env, cid)
    mkjunction(env.claude, env.ws / "scripts" / "reuse")
    with pytest.raises(LifecycleError):
        lifecycle.promote(cid)
    assert not (env.claude / "commands").exists()
    assert env.rec(cid)["status"] == "approved"


# ------------------------------------------------------------------ I1: collision not capped
def test_collision_not_defeated_by_item_cap(env, monkeypatch):
    monkeypatch.setattr(inventory, "MAX_ITEMS", 3)
    plug = env.claude / "plugins" / "cache" / "m" / "p" / "1" / "skills"
    for i in range(6):
        (plug / f"s{i}").mkdir(parents=True)
        (plug / f"s{i}" / "SKILL.md").write_text(f"---\nname: s{i}\n---\n", "utf-8")
    late = env.claude / "plugins" / "cache" / "m" / "z" / "1" / "commands"
    late.mkdir(parents=True)
    (late / "dup.md").write_text("x", "utf-8")
    assert len(inventory.inventory(env.ws, limit=inventory.MAX_ITEMS)) == 3  # capped
    with pytest.raises(LifecycleError, match="collision"):
        env.propose("dup", "skill")


def test_collision_bare_skill_dir_entry(env):
    (env.claude / "skills" / "Dup").mkdir(parents=True)  # no SKILL.md inside
    with pytest.raises(LifecycleError, match="collision"):
        env.propose("dup", "skill")


# ------------------------------------------------------------------ I2: stale reject
def test_reject_stale_needs_revision_leaves_cluster_alone(env):
    a = env.propose("one", "skill")
    env.review(a, "revise")
    b = env.propose("two", "skill", sid="creator2")
    calls_before = list(env.ledger.calls)
    env.last_cid = a
    lifecycle.reject(a, "stale")
    assert env.rec(a)["status"] == "rejected" and env.rec(b)["status"] == "inactive"
    assert env.ledger.calls == calls_before
    assert env.ledger.clusters["c1"]["state"] == "candidate"


def test_reject_stale_needs_revision_without_other_open_resets_cluster(env):
    a = env.propose("one", "skill")
    env.review(a, "revise")
    env.last_cid = a
    lifecycle.reject(a, "stale")
    assert env.ledger.calls[-1] == ("c1", "counting", True)
    assert env.ledger.clusters["c1"]["cooldown_until"] > time.time()


def test_junction_message_suggests_linking_individual_folders(env):
    mkjunction(env.tmp / "elsewhere", env.ws / ".claude" / "skills")
    with pytest.raises(LifecycleError, match="link individual skill/agent folders"):
        env.propose("demo", "skill")


def test_reject_open_candidate_resets_cluster_even_with_stale_closed_one(env):
    a = env.propose("one", "skill")
    env.review(a, "revise")
    b = env.propose("two", "skill", sid="creator2")
    env.last_cid = b
    lifecycle.reject(b, "no")
    assert env.ledger.calls[-1] == ("c1", "counting", True)


# ------------------------------------------------------------------ M2 / M3 / M5 / M6
def test_file_install_without_hardlinks_never_overwrites(env, monkeypatch):
    cid = env.approved(name="demo", type="agent")
    say_id(env, cid)
    t = env.target(cid)
    real = os.link

    def nolink(src, dst, *a, **k):
        if Path(dst) == t:
            t.write_text("mine", "utf-8")
            raise OSError("hard links unsupported")
        return real(src, dst, *a, **k)

    monkeypatch.setattr(os, "link", nolink)
    with pytest.raises(LifecycleError):
        lifecycle.promote(cid)
    assert t.read_text("utf-8") == "mine"


def test_file_install_without_hardlinks_still_installs(env, monkeypatch):
    cid = env.approved(name="demo", type="rule")
    say_id(env, cid)

    def nolink(*a, **k):
        raise OSError("hard links unsupported")

    monkeypatch.setattr(os, "link", nolink)
    lifecycle.promote(cid)
    assert hashing.tree_hash(env.target(cid)) == env.rec(cid)["payload_hash"]


def test_symlink_swapped_in_during_copy_refused(env, monkeypatch):
    p = env.payload()
    real = lifecycle._is_link
    seen = {"scan_done": False}

    def late(path):
        # first pass (scan) sees regular files; the copy loop re-checks and finds a link
        if Path(path).name == "notes.md" and seen["scan_done"]:
            return True
        if Path(path).name == "notes.md":
            seen["scan_done"] = True
        return real(path)

    monkeypatch.setattr(lifecycle, "_is_link", late)
    with pytest.raises(LifecycleError, match="symlink"):
        env.propose(payload=p)
    assert lifecycle.status() == []


def test_install_temp_not_inside_asset_dir(env, monkeypatch):
    cid = env.approved()
    say_id(env, cid)
    seen = []
    real = shutil.copytree

    def spy(src, dst, *a, **k):
        seen.append(Path(dst))
        return real(src, dst, *a, **k)

    monkeypatch.setattr(shutil, "copytree", spy)
    lifecycle.promote(cid)
    assert seen and seen[0].parent != env.target(cid).parent


def test_approve_shows_verdict_and_findings(env, capsys):
    cid = env.propose()
    env.review(
        cid,
        v={
            "hash": lifecycle.hash_of(cid),
            "verdict": "approve-for-human",
            "blocking": ["B-ITEM"],
            "non_blocking": ["NB-ITEM"],
        },
    )
    say_id(env, cid)
    lifecycle.approve(cid, "alice")
    out = capsys.readouterr().out
    assert "approve-for-human" in out and "B-ITEM" in out and "NB-ITEM" in out


# ------------------------------------------------------------------ propose identity
def test_propose_records_creator_identity_from_attestation(env):
    cid = env.propose(agent_id="ag-3", agent_type="general-purpose", model="claude-sonnet-5-5")
    c = env.rec(cid)["creator"]
    assert c["agent_id"] == "ag-3" and c["agent_type"] == "general-purpose"
    assert c["model"] == "claude-sonnet-5-5" and c["session_id"] == "creator"


def test_propose_model_not_read_from_sessions_table(env):
    p = env.payload()
    argv = ["propose", "m.json", str(p)]
    env.session("creator", model="sessions-table-model")
    env.attest(argv, "creator", model="stamped-model")
    cid = lifecycle.propose(env.manifest(), p, argv=argv)
    assert env.rec(cid)["creator"]["model"] == "stamped-model"


def test_propose_refused_for_the_reviewer_agent(env):
    with pytest.raises(LifecycleError, match="reuse-reviewer"):
        env.propose(agent_type="reuse-reviewer", agent_id="rev-1")
    assert lifecycle.status() == []
    assert env.ledger.clusters["c1"]["state"] == "signaled"


# ------------------------------------------------------------------ audit / status / display
def test_audit_reviewed_records_agent_id(env):
    cid = env.propose()
    raw = env.vbytes(cid)
    argv = ["review", cid, "v.json"]
    env.rattest(argv, hashlib.sha256(raw).hexdigest())
    lifecycle.review(cid, argv=argv, verdict_bytes=raw)
    ev = [e for e in env.events() if e["event"] == "reviewed"][-1]["data"]
    assert ev["agent_id"] == "rev-1" and "prompt_sha" not in ev
    assert ev["model"] == "claude-opus-4-1"


def test_audit_reviewed_has_no_prompt_hash(env):
    cid = env.propose()
    env.review(cid)
    ev = [e for e in env.events() if e["event"] == "reviewed"][-1]["data"]
    assert ev["agent_id"] == "rev-1" and "prompt_sha" not in ev


def test_status_shows_agent_ids_and_models(env):
    cid = env.propose(agent_id="cre-1", model="claude-sonnet-5-5")
    env.review(cid, agent_id="rev-5", model="claude-opus-4-1")
    row = lifecycle.status(cid)[0]
    assert row["creator_agent_id"] == "cre-1" and row["creator_model"] == "claude-sonnet-5-5"
    assert row["reviewer_agent_id"] == "rev-5" and row["reviewer_model"] == "claude-opus-4-1"
    assert row["reviewer_session"] == "reviewer" and row["creator_session"] == "creator"


def test_show_lists_agent_id_and_model(env, capsys):
    cid = env.propose(agent_id="cre-1", model="claude-sonnet-5-5")
    env.review(cid, agent_id="rev-5")
    lifecycle._show(env.rec(cid))
    out = capsys.readouterr().out
    assert "agent_id=cre-1" in out and "agent_id=rev-5" in out
    assert "model=claude-sonnet-5-5" in out and "model=claude-opus-4-1" in out


# ------------------------------------------------------------------ cleanup
def _tmp_candidate(env, name="demo", type="skill", **kw):
    """Propose with the payload and manifest living under REUSE_HOME/tmp (as the skill does)."""
    payload = env.payload(name, type, in_home_tmp=True)
    mpath = env.rhome / "tmp" / f"{name}.manifest.json"
    mpath.write_text("{}", "utf-8")
    cid = env.propose(name, type, payload=payload, manifest_path=str(mpath), **kw)
    return cid, payload, mpath


def _stage_review_file(env, cid):
    f = env.rhome / "tmp" / f"review-{cid}.json"
    f.write_text("{}", "utf-8")
    return f


def test_cleanup_after_install_removes_tmp_sources_and_payload(env, capsys):
    cid, payload, mpath = _tmp_candidate(env)
    env.review(cid)
    rfile = _stage_review_file(env, cid)
    say_id(env, cid)
    lifecycle.approve(cid, "alice")
    assert env.rec(cid)["status"] == "promoted"
    assert not payload.exists() and not mpath.exists() and not rfile.exists()
    assert not (env.cdir(cid) / "payload").exists()
    assert not (env.rhome / "staging" / cid).exists()
    # record, manifest, review and audit remain
    assert (env.cdir(cid) / "manifest.json").is_file() and (env.cdir(cid) / "review.json").is_file()
    assert audit.verify()[0] and env.rec(cid)["promoted_hash"]
    assert "warning" not in capsys.readouterr().err
    # other tmp files are untouched
    other = env.rhome / "tmp" / "unrelated.txt"
    assert not other.exists()


def test_cleanup_leaves_unrelated_tmp_files(env):
    cid, payload, mpath = _tmp_candidate(env)
    keep = env.rhome / "tmp" / "unrelated.txt"
    keep.write_text("keep", "utf-8")
    sibling = env.rhome / "tmp" / "other-payload"
    sibling.mkdir()
    (sibling / "f.md").write_text("x", "utf-8")
    env.review(cid)
    say_id(env, cid)
    lifecycle.approve(cid, "alice")
    assert keep.read_text("utf-8") == "keep" and (sibling / "f.md").exists()


def test_cleanup_after_human_reject(env):
    cid, payload, mpath = _tmp_candidate(env)
    env.review(cid)
    rfile = _stage_review_file(env, cid)
    say_id(env, cid)
    lifecycle.reject(cid, "not needed")
    assert env.rec(cid)["status"] == "rejected"
    assert not payload.exists() and not mpath.exists() and not rfile.exists()
    assert not (env.cdir(cid) / "payload").exists()
    assert env.rec(cid)["reject_reason"] == "not needed"


def test_cleanup_after_reviewer_reject_verdict(env):
    cid, payload, mpath = _tmp_candidate(env)
    env.review(cid, "reject")
    assert env.rec(cid)["status"] == "rejected"
    assert not payload.exists() and not mpath.exists()
    assert not (env.cdir(cid) / "payload").exists()
    assert (env.cdir(cid) / "review.json").is_file()


def test_needs_revision_keeps_payload_until_later_reject(env):
    cid, payload, mpath = _tmp_candidate(env)
    env.review(cid, "revise")
    assert env.rec(cid)["status"] == "needs-revision"
    assert payload.is_dir() and mpath.is_file() and (env.cdir(cid) / "payload").is_dir()
    say_id(env, cid)
    lifecycle.reject(cid, "stale")
    assert not payload.exists() and not mpath.exists()
    assert not (env.cdir(cid) / "payload").exists()


def test_cleanup_never_deletes_payload_outside_reuse_tmp(env, capsys):
    outside = env.payload("demo", "skill")  # tmp_path/tmp/..., not REUSE_HOME/tmp
    cid = env.propose(payload=outside)
    env.review(cid)
    say_id(env, cid)
    lifecycle.approve(cid, "alice")
    assert env.rec(cid)["status"] == "promoted"  # a cleanup refusal never undoes the decision
    assert (outside / "SKILL.md").is_file()
    assert "warning" in capsys.readouterr().err
    assert not (env.cdir(cid) / "payload").exists()  # our own copy is still removed


def test_cleanup_refuses_symlinked_recorded_path(env, capsys):
    cid, payload, mpath = _tmp_candidate(env)
    env.review(cid)
    victim = env.tmp / "victim"
    victim.mkdir()
    (victim / "keep.md").write_text("keep", "utf-8")
    lnk = env.rhome / "tmp" / "lnk"
    link(victim, lnk, True)
    env.edit_state(cid, cleanup=[str(lnk)])
    say_id(env, cid)
    lifecycle.approve(cid, "alice")
    assert (victim / "keep.md").read_text("utf-8") == "keep"
    assert os.path.lexists(lnk)
    assert "warning" in capsys.readouterr().err
    assert env.rec(cid)["status"] == "promoted"


def test_cleanup_refuses_path_through_a_symlinked_parent(env, capsys):
    cid, payload, mpath = _tmp_candidate(env)
    env.review(cid)
    victim = env.tmp / "victim"
    victim.mkdir()
    (victim / "keep.md").write_text("keep", "utf-8")
    lnk = env.rhome / "tmp" / "lnkdir"
    link(victim, lnk, True)
    env.edit_state(cid, cleanup=[str(lnk / "keep.md")])
    say_id(env, cid)
    lifecycle.approve(cid, "alice")
    assert (victim / "keep.md").read_text("utf-8") == "keep"
    assert "warning" in capsys.readouterr().err


def test_cleanup_refuses_tmp_root_itself_and_dotdot(env, capsys):
    cid, payload, mpath = _tmp_candidate(env)
    env.review(cid)
    sneaky = str(env.rhome / "tmp" / ".." / "state")
    env.edit_state(cid, cleanup=[str(env.rhome / "tmp"), sneaky, str(env.rhome / "state")])
    say_id(env, cid)
    lifecycle.approve(cid, "alice")
    assert (env.rhome / "tmp").is_dir() and (env.rhome / "state" / "candidates.json").is_file()
    assert payload.is_dir()  # not in the (overwritten) list, so untouched
    assert capsys.readouterr().err.count("warning") >= 3


def test_cleanup_refuses_payload_tree_containing_a_link(env, capsys):
    cid, payload, mpath = _tmp_candidate(env)
    env.review(cid)
    victim = env.tmp / "victim"
    victim.mkdir()
    (victim / "keep.md").write_text("keep", "utf-8")
    link(victim, payload / "sub", True)
    say_id(env, cid)
    # the planted link is outside the hashed candidate copy, so install itself succeeds
    lifecycle.approve(cid, "alice")
    assert (victim / "keep.md").read_text("utf-8") == "keep"
    assert payload.exists() and "warning" in capsys.readouterr().err


def test_cleanup_failure_is_a_warning_not_an_error(env, monkeypatch, capsys):
    cid, payload, mpath = _tmp_candidate(env)
    env.review(cid)
    say_id(env, cid)

    real = shutil.rmtree

    state_tmp = lifecycle.paths.home() / "tmp"

    def boom(path, *a, **k):
        try:
            Path(path).relative_to(state_tmp)
        except ValueError:  # not inside the state home's tmp folder: delete for real
            return real(path, *a, **k)
        raise OSError("locked")

    monkeypatch.setattr(lifecycle.shutil, "rmtree", boom)
    lifecycle.approve(cid, "alice")
    assert env.rec(cid)["status"] == "promoted" and env.target(cid).is_dir()
    assert "warning" in capsys.readouterr().err
    assert "promoted" in [e["event"] for e in env.events()]


def test_cleanup_failure_on_reject_keeps_the_rejection(env, monkeypatch, capsys):
    cid, payload, mpath = _tmp_candidate(env)
    say_id(env, cid)
    monkeypatch.setattr(lifecycle.shutil, "rmtree", lambda *a, **k: (_ for _ in ()).throw(OSError))
    lifecycle.reject(cid, "no")
    assert env.rec(cid)["status"] == "rejected"
    assert "warning" in capsys.readouterr().err


def test_no_cleanup_when_install_fails(env, monkeypatch):
    cid, payload, mpath = _tmp_candidate(env)
    env.review(cid)
    say_id(env, cid)
    monkeypatch.setattr(
        lifecycle.shutil, "copytree", lambda *a, **k: (_ for _ in ()).throw(OSError)
    )
    with pytest.raises(LifecycleError):
        lifecycle.approve(cid, "alice")
    assert payload.is_dir() and mpath.is_file() and (env.cdir(cid) / "payload").is_dir()


def test_missing_payload_is_tolerated_by_show_hash_status(env, capsys):
    cid = env.promoted()
    assert not (env.cdir(cid) / "payload").exists()
    lifecycle._show(env.rec(cid))
    assert cid in capsys.readouterr().out
    with pytest.raises(LifecycleError, match="payload"):
        lifecycle.hash_of(cid)
    assert lifecycle.status(cid)[0]["status"] == "promoted"
    assert lifecycle.status()[0]["id"] == cid


def test_rollback_works_after_payload_cleanup(env):
    cid = env.promoted()
    assert not (env.cdir(cid) / "payload").exists()
    say_id(env, cid)
    lifecycle.rollback(cid)
    assert env.rec(cid)["status"] == "rolled-back" and not env.target(cid).exists()


def test_cleanup_helper_is_safe_without_recorded_paths(env):
    cid = env.promoted()
    rec = env.rec(cid)
    rec.pop("cleanup", None)
    lifecycle._cleanup(rec)  # idempotent, nothing to do, no exception


# ------------------------------------------------------------------ dialog attestations
def _real_human(monkeypatch, tty):
    class Stdin(io.StringIO):
        def isatty(self):
            return tty

    monkeypatch.setattr(lifecycle, "require_human", REAL_REQUIRE_HUMAN)
    monkeypatch.setattr("sys.stdin", Stdin(""))


def _no_input(monkeypatch):
    def never(prompt=""):
        raise AssertionError("no typed confirmation expected")

    monkeypatch.setattr("builtins.input", never)


def _att(sub, cid, extra=(), **over):
    argv = [sub, cid, *extra]
    rec = {
        "session_id": "s-main",
        "agent_type": "",
        "agent_id": "",
        "model": "claude-sonnet-5-5",
        "command_sha": attest.command_sha(argv),
    }
    rec.update(over)
    attest.write(attest.key_for(sub, cid), rec)
    return argv


def _rb_attest(cid, **over):
    return _att("rollback", cid, **over)


def test_attest_key_for_rollback():
    for sub in ("approve", "reject", "rollback"):
        assert lifecycle.attest_key([sub, "cid1"]) == attest.key_for(sub, "cid1")
    with pytest.raises(LifecycleError):
        lifecycle.attest_key(["approve"])
    with pytest.raises(LifecycleError):
        lifecycle.attest_key(["rollback"])


def test_rollback_with_fresh_guard_attestation_needs_no_tty_or_typing(env, monkeypatch, capsys):
    cid = env.promoted()
    argv = _rb_attest(cid)
    _real_human(monkeypatch, tty=False)
    _no_input(monkeypatch)
    t = env.target(cid)
    lifecycle.rollback(cid, argv=argv)
    assert not t.exists() and env.rec(cid)["status"] == "rolled-back"
    assert env.ledger.calls[-1] == ("c1", "counting", True)
    ev = [e for e in env.events() if e["event"] == "rolled-back"][-1]["data"]
    assert ev["via"] == "session" and ev["removed"] is True
    assert "rolled back" in capsys.readouterr().out
    assert attest.peek_fresh(attest.key_for("rollback", cid)) is None  # single use
    assert list((env.rhome / "state" / "attest" / "used").glob("rollback-*"))


def test_rollback_in_terminal_logs_via_terminal(env):
    cid = env.promoted()
    say_id(env, cid)
    lifecycle.rollback(cid)
    ev = [e for e in env.events() if e["event"] == "rolled-back"][-1]["data"]
    assert ev["via"] == "terminal"


def test_rollback_without_attestation_or_tty_refused(env, monkeypatch):
    cid = env.promoted()
    _real_human(monkeypatch, tty=False)
    with pytest.raises(LifecycleError, match="interactive"):
        lifecycle.rollback(cid, argv=["rollback", cid])
    assert env.target(cid).exists() and env.rec(cid)["status"] == "promoted"


def test_rollback_expired_attestation_refused(env, monkeypatch):
    cid = env.promoted()
    argv = _rb_attest(cid, ts=time.time() - 7200)
    _real_human(monkeypatch, tty=False)
    with pytest.raises(LifecycleError, match="interactive"):
        lifecycle.rollback(cid, argv=argv)
    assert env.target(cid).exists()


def test_rollback_attestation_for_another_candidate_refused(env, monkeypatch):
    cid = env.promoted()
    other = "20260101-abcdef"
    _rb_attest(other)
    _real_human(monkeypatch, tty=False)
    with pytest.raises(LifecycleError):
        lifecycle.rollback(cid, argv=["rollback", cid])
    assert env.target(cid).exists()


def test_rollback_attestation_command_sha_mismatch_refused(env, monkeypatch):
    cid = env.promoted()
    _rb_attest(cid, command_sha=attest.command_sha(["rollback", "other"]))
    _real_human(monkeypatch, tty=False)
    with pytest.raises(LifecycleError, match="attest"):
        lifecycle.rollback(cid, argv=["rollback", cid])
    assert env.target(cid).exists() and env.rec(cid)["status"] == "promoted"


def test_rollback_attestation_cannot_be_replayed(env, monkeypatch):
    a = env.promoted()
    argv = _rb_attest(a)
    _real_human(monkeypatch, tty=False)
    _no_input(monkeypatch)
    lifecycle.rollback(a, argv=argv)
    env.ledger.clusters["c1"] = {"id": "c1", "state": "signaled"}
    with monkeypatch.context() as m:
        m.setattr(lifecycle, "require_human", lambda: None)
        m.setattr("builtins.input", lambda prompt="": env.last_cid)
        b = env.promoted(name="second")
    # replaying a's attestation (same file name pattern is for a only) cannot roll b back
    with pytest.raises(LifecycleError):
        lifecycle.rollback(b, argv=argv)
    assert env.target(b).exists()


def test_rollback_via_session_still_refuses_modified_target(env, monkeypatch):
    cid = env.promoted()
    (env.target(cid) / "SKILL.md").write_text("user edit", "utf-8")
    argv = _rb_attest(cid)
    _real_human(monkeypatch, tty=False)
    with pytest.raises(LifecycleError, match="modified"):
        lifecycle.rollback(cid, argv=argv)
    assert (env.target(cid) / "SKILL.md").read_text("utf-8") == "user edit"
    assert env.rec(cid)["status"] == "promoted"


def test_rollback_via_session_still_refuses_symlinked_target(env, monkeypatch):
    cid = env.promoted()
    t = env.target(cid)
    real = env.tmp / "moved"
    shutil.move(str(t), str(real))
    link(real, t, True)
    argv = _rb_attest(cid)
    _real_human(monkeypatch, tty=False)
    with pytest.raises(LifecycleError):
        lifecycle.rollback(cid, argv=argv)
    assert real.exists()


def test_rollback_via_session_refuses_tampered_state_target(env, monkeypatch, tmp_path):
    cid = env.promoted()
    victim = tmp_path / "victim"
    victim.mkdir()
    (victim / "x.md").write_text("keep", "utf-8")
    env.edit_state(cid, target=str(victim))
    argv = _rb_attest(cid)
    _real_human(monkeypatch, tty=False)
    with pytest.raises(LifecycleError):
        lifecycle.rollback(cid, argv=argv)
    assert (victim / "x.md").exists()


def test_rollback_via_session_wrong_state_refused(env, monkeypatch):
    cid = env.reviewed()
    argv = _rb_attest(cid)
    _real_human(monkeypatch, tty=False)
    with pytest.raises(LifecycleError, match="status"):
        lifecycle.rollback(cid, argv=argv)
    assert env.rec(cid)["status"] == "reviewed"


def test_rollback_with_tty_still_requires_typed_confirmation(env, monkeypatch):
    """A live terminal never takes the attestation shortcut: the typed id stays mandatory."""
    cid = env.promoted()
    argv = _rb_attest(cid)
    _real_human(monkeypatch, tty=True)
    env.answers.append("nope")
    with pytest.raises(LifecycleError, match="abort"):
        lifecycle.rollback(cid, argv=argv)
    assert env.target(cid).exists()
    assert attest.peek_fresh(attest.key_for("rollback", cid)) is not None  # not consumed


def test_rollback_target_gone_via_session(env, monkeypatch):
    cid = env.promoted()
    shutil.rmtree(env.target(cid))
    argv = _rb_attest(cid)
    _real_human(monkeypatch, tty=False)
    lifecycle.rollback(cid, argv=argv)
    ev = [e for e in env.events() if e["event"] == "rolled-back"][-1]["data"]
    assert ev["via"] == "session" and ev["removed"] is False


def test_promote_still_needs_a_terminal_even_with_an_attestation(env, monkeypatch):
    cid = env.approved()
    _att("promote", cid)
    _real_human(monkeypatch, tty=False)
    with pytest.raises(LifecycleError, match="interactive"):
        lifecycle.promote(cid)
    assert not env.target(cid).exists()


# ------------------------------------------------------------------ approve / reject via a dialog
def _call_sub(sub, cid, argv, by=None, reason="why", **kw):
    if sub == "approve":
        return lifecycle.approve(cid, by, argv=argv, **kw)
    if sub == "reject":
        return lifecycle.reject(cid, reason, argv=argv)
    return lifecycle.rollback(cid, argv=argv)


def test_attested_approve_installs_without_tty_or_typing(env, monkeypatch, capsys):
    cid = env.reviewed()
    argv = _att("approve", cid)
    _real_human(monkeypatch, tty=False)
    _no_input(monkeypatch)
    monkeypatch.setattr(lifecycle.getpass, "getuser", lambda: "bob")
    lifecycle.approve(cid, None, argv=argv)
    rec = env.rec(cid)
    assert rec["status"] == "promoted" and env.target(cid).is_dir()
    assert rec["approval"]["by"] == "bob (os_user=bob, via=session)"
    ev = [e for e in env.events() if e["event"] == "approved"][-1]["data"]
    assert ev["via"] == "session" and "via=session" in ev["by"]
    assert attest.peek_fresh(attest.key_for("approve", cid)) is None
    out = capsys.readouterr().out
    assert "approved and installed" in out and "/reload-skills" in out


def test_attested_approve_uses_given_name_with_os_user(env, monkeypatch):
    cid = env.reviewed()
    argv = _att("approve", cid, ("--by", "Alice"))
    _real_human(monkeypatch, tty=False)
    _no_input(monkeypatch)
    lifecycle.approve(cid, "Alice", argv=argv, os_user="bob")
    assert env.rec(cid)["approval"]["by"] == "Alice (os_user=bob, via=session)"


def test_terminal_approve_records_via_terminal(env):
    cid = env.reviewed()
    say_id(env, cid)
    lifecycle.approve(cid, "alice", os_user="bob")
    assert env.rec(cid)["approval"]["by"] == "alice (os_user=bob)"
    ev = [e for e in env.events() if e["event"] == "approved"][-1]["data"]
    assert ev["via"] == "terminal"


@pytest.mark.parametrize("sub", ["approve", "reject"])
def test_call_without_attestation_or_tty_refused(env, monkeypatch, sub):
    cid = env.reviewed()
    _real_human(monkeypatch, tty=False)
    argv = [sub, cid] + (["why"] if sub == "reject" else [])
    with pytest.raises(LifecycleError, match="interactive"):
        _call_sub(sub, cid, argv)
    assert env.rec(cid)["status"] == "reviewed"


@pytest.mark.parametrize("sub", ["approve", "reject", "rollback"])
@pytest.mark.parametrize("defect", ["expired", "wrong-key", "wrong-sha"])
def test_defective_attestation_refused(env, monkeypatch, sub, defect):
    cid = env.promoted() if sub == "rollback" else env.reviewed()
    extra = ("why",) if sub == "reject" else ()
    argv = [sub, cid, *extra]
    if defect == "expired":
        _att(sub, cid, extra, ts=time.time() - 7200)
    elif defect == "wrong-key":
        _att(sub, "20260101-abcdef", extra)
    else:
        _att(sub, cid, extra, command_sha=attest.command_sha([sub, cid, "other"]))
    _real_human(monkeypatch, tty=False)
    before = env.rec(cid)["status"]
    with pytest.raises(LifecycleError):
        _call_sub(sub, cid, argv)
    assert env.rec(cid)["status"] == before


@pytest.mark.parametrize("sub", ["approve", "reject"])
def test_attestation_is_single_use(env, monkeypatch, sub):
    cid = env.reviewed()
    extra = ("why",) if sub == "reject" else ()
    argv = _att(sub, cid, extra)
    _real_human(monkeypatch, tty=False)
    _no_input(monkeypatch)
    _call_sub(sub, cid, argv)
    assert attest.peek_fresh(attest.key_for(sub, cid)) is None
    assert list((env.rhome / "state" / "attest" / "used").glob(f"{sub}-*"))
    with pytest.raises(LifecycleError):  # replay (state also forbids it)
        _call_sub(sub, cid, argv)


def test_attested_approve_still_checks_hashes(env, monkeypatch):
    cid = env.reviewed()
    argv = _att("approve", cid)
    (env.cdir(cid) / "payload" / "SKILL.md").write_text("tampered", "utf-8")
    _real_human(monkeypatch, tty=False)
    with pytest.raises(LifecycleError, match="payload"):
        lifecycle.approve(cid, None, argv=argv)
    assert env.rec(cid)["status"] == "reviewed" and not env.target(cid).exists()


def test_attested_approve_still_checks_state_and_target(env, monkeypatch):
    cid = env.reviewed()
    argv = _att("approve", cid)
    env.target(cid).mkdir(parents=True)
    _real_human(monkeypatch, tty=False)
    with pytest.raises(LifecycleError, match="exists"):
        lifecycle.approve(cid, None, argv=argv)
    other = env.inject("inactive", "20260102-abcdef")
    argv2 = _att("approve", other)
    with pytest.raises(LifecycleError, match="status"):
        lifecycle.approve(other, None, argv=argv2)


def test_attested_reject(env, monkeypatch):
    cid = env.reviewed()
    argv = _att("reject", cid, ("not needed",))
    _real_human(monkeypatch, tty=False)
    _no_input(monkeypatch)
    lifecycle.reject(cid, "not needed", argv=argv)
    assert env.rec(cid)["status"] == "rejected" and env.rec(cid)["reject_reason"] == "not needed"
    ev = [e for e in env.events() if e["event"] == "rejected"][-1]["data"]
    assert ev["via"] == "session"
    assert env.ledger.calls[-1] == ("c1", "counting", True)


def test_attested_reject_reason_is_bound_by_command_sha(env, monkeypatch):
    cid = env.reviewed()
    _att("reject", cid, ("the reason the dialog showed",))
    _real_human(monkeypatch, tty=False)
    with pytest.raises(LifecycleError, match="attest"):
        lifecycle.reject(cid, "other", argv=["reject", cid, "other"])
    assert env.rec(cid)["status"] == "reviewed"


def test_terminal_reject_records_via_terminal(env):
    cid = env.reviewed()
    say_id(env, cid)
    lifecycle.reject(cid, "no")
    ev = [e for e in env.events() if e["event"] == "rejected"][-1]["data"]
    assert ev["via"] == "terminal"


@pytest.mark.parametrize("sub", ["approve", "reject"])
def test_tty_never_takes_the_attestation_shortcut(env, monkeypatch, sub):
    cid = env.reviewed()
    extra = ("why",) if sub == "reject" else ()
    argv = _att(sub, cid, extra)
    _real_human(monkeypatch, tty=True)
    env.answers.append("wrong")
    with pytest.raises(LifecycleError, match="abort"):
        _call_sub(sub, cid, argv, by="alice")
    assert env.rec(cid)["status"] == "reviewed"
    assert attest.peek_fresh(attest.key_for(sub, cid)) is not None
