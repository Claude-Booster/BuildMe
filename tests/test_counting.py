"""Counting and cluster ledger: tokens, ledger, hook entry points."""

from __future__ import annotations

import io
import json
import threading
import time

import pytest

from reusectl_core import audit, hooks, ledger, ledger_api, sessions, tokens
from reusectl_core.io import read_json

P1 = "refactor the billing module extract invoice totals into helper"
P2 = "write migration script postgres users table add column"
DAY = 86400


@pytest.fixture
def clock(monkeypatch):
    t = {"now": 1_800_000_000.0}
    monkeypatch.setattr(ledger, "_now", lambda: t["now"])
    return t


def occ(session, prompt=P1, ws="/w"):
    sig = tokens.signature(prompt)
    ledger.record_capture(session, ws, sig)
    return ledger.record_stop(session)


def run(monkeypatch, capsys, fn, payload):
    raw = payload if isinstance(payload, bytes) else json.dumps(payload).encode("utf-8")

    class _In:
        buffer = io.BytesIO(raw)

    monkeypatch.setattr("sys.stdin", _In())
    capsys.readouterr()
    fn()
    return capsys.readouterr().out


def clusters():
    return read_json("state/ledger.json", {}).get("clusters", {})


# ---- tokens ----
def test_signature_eligible_and_stable(rhome):
    assert tokens.signature(P1) == tokens.signature(P1)
    assert len(tokens.signature(P1)) >= 4


@pytest.mark.parametrize(
    "text",
    [
        "continue",
        "yes",
        "fix it",
        "ok go ahead",
        "a b c",
        "/review something long enough here ok",
        "https://example.com/some/long/path?x=1",
        "",
        "   ",
        "please edit reusectl propose candidate for the billing module",
        "continue continue continue continue yes ok retry again thanks",
    ],
)
def test_ineligible_prompts(rhome, text):
    assert tokens.signature(text) is None


def test_fewer_than_four_tokens(rhome):
    assert tokens.signature("refactor billing module") is None


def test_non_ascii_prompt(rhome):
    sig = tokens.signature("прочитай файл конфигурации и обнови настройки сервера")
    assert sig and len(sig) >= 4
    assert tokens.signature("请 更新 配置 文件 的 服务器 设置") is not None


def test_one_megabyte_prompt(rhome):
    big = ("alpha beta gamma delta " * 50000)[:1_000_000]
    t0 = time.time()
    assert tokens.signature(big) is not None
    assert time.time() - t0 < 5


def test_similarity_boundary():
    a, b = ["1", "2", "3", "4"], ["1", "2", "3", "5"]
    assert tokens.similarity(a, b) == pytest.approx(0.6)
    assert tokens.similar(a, b)
    assert not tokens.similar(["1", "2", "3", "4", "5"], ["1", "2", "3", "6", "7"])  # 3/7


# ---- counting ----
def test_same_task_twice_no_signal(rhome, clock):
    assert occ("s1") is None
    assert occ("s2") is None


def test_third_same_session_signals(rhome, clock):
    occ("s1")
    occ("s1")
    out = occ("s1")
    assert out and "REUSE THRESHOLD" in out


def test_third_new_session_signals(rhome, clock):
    occ("s1")
    occ("s2")
    out = occ("s3")
    assert out and "REUSE THRESHOLD" in out
    cid = next(iter(clusters()))
    assert cid in out


def test_no_resignal_while_signaled(rhome, clock):
    for s in ("a", "b", "c"):
        occ(s)
    assert occ("d") is None


def test_unrelated_prompt_new_cluster(rhome, clock):
    occ("s1")
    occ("s1", P2)
    assert len(clusters()) == 2


def test_governance_mention_not_counted(rhome, clock):
    for s in ("a", "b", "c"):
        assert occ(s, "run reusectl propose for the billing module now please") is None
    assert clusters() == {}


def test_trivial_x3_none(rhome, clock):
    for p in ("continue", "yes", "fix it"):
        assert occ("s1", p) is None
    assert clusters() == {}


def test_stop_without_capture(rhome, clock):
    assert ledger.record_stop("nobody") is None
    assert clusters() == {}


def test_capture_capture_stop_counts_once(rhome, clock):
    ledger.record_capture("s1", "/w", tokens.signature(P1))
    ledger.record_capture("s1", "/w", tokens.signature(P1))
    ledger.record_stop("s1")
    ledger.record_stop("s1")
    (c,) = clusters().values()
    assert c["count"] == 1


def test_ineligible_capture_clears_pending(rhome, clock):
    ledger.record_capture("s1", "/w", tokens.signature(P1))
    ledger.record_capture("s1", "/w", None)
    ledger.record_stop("s1")
    assert clusters() == {}


def test_paraphrase_joins_cluster(rhome, clock):
    occ("s1", "refactor the billing module extract invoice totals into helper")
    occ("s2", "refactor the billing module extract invoice totals into helper function")
    (c,) = clusters().values()
    assert c["count"] == 2


def test_events_cap_and_workspaces(rhome, clock):
    for i in range(55):
        occ(f"s{i}", ws=f"/w{i % 2}")
    (c,) = clusters().values()
    assert len(c["events"]) == 50
    assert c["count"] == 55
    cid = next(iter(clusters()))
    assert ledger_api.workspaces(cid) == {"/w0", "/w1"}


def test_prune_idle_90_days(rhome, clock):
    occ("s1")
    occ("s2", P2)
    clock["now"] += 91 * DAY
    occ("s3", "deploy kubernetes cluster helm chart staging environment")
    ids = [c["sig"] for c in clusters().values()]
    assert len(ids) == 1


def test_no_raw_prompt_stored(rhome, clock):
    occ("s1")
    sessions.put("s1", {"model": "m"})
    audit.append("x", note="y")
    for name in ("ledger.json", "sessions.json", "audit.jsonl"):
        text = (rhome / "state" / name).read_text(encoding="utf-8")
        assert "billing" not in text and "invoice" not in text


# ---- signal lifecycle ----
def _signal(prompt, tag):
    out = None
    for i in range(3):
        out = occ(f"{tag}{i}", prompt)
    return out


PROMPTS = [
    P1,
    P2,
    "deploy kubernetes cluster helm chart staging environment",
    "translate documentation pages into german keep markdown headings",
]


def test_max_open_then_freed_by_decline(rhome, clock):
    for p in PROMPTS[:3]:
        assert _signal(p, p[:3]) is not None
    assert _signal(PROMPTS[3], "z") is None  # 4th held back
    cid = next(k for k, v in clusters().items() if v["state"] == "signaled")
    ledger.decline(cid, "no asset needed")
    assert clusters()[cid]["state"] == "counting"
    clock["now"] += 15 * DAY
    out = occ("zz", PROMPTS[3])
    assert out and "REUSE THRESHOLD" in out


def test_cooldown_boundary(rhome, clock):
    _signal(P1, "a")
    cid = next(iter(clusters()))
    ledger.decline(cid, "nope")
    clock["now"] += 14 * DAY - 1
    assert occ("x") is None
    assert clusters()[cid]["state"] == "counting"
    clock["now"] += 2
    out = occ("y")
    assert out and "REUSE THRESHOLD" in out


def test_decline_audited(rhome, clock):
    _signal(P1, "a")
    cid = next(iter(clusters()))
    ledger.decline(cid, "no asset needed")
    ok, n = audit.verify()
    assert ok and n >= 1
    assert clusters()[cid]["reason"] == "no asset needed"


def test_signaled_expires_after_7_days(rhome, clock):
    _signal(P1, "a")
    cid = next(iter(clusters()))
    clock["now"] += 7 * DAY - 1
    ledger.record_capture("q", "/w", tokens.signature(P2))
    ledger.record_stop("q")
    assert clusters()[cid]["state"] == "signaled"
    clock["now"] += 2
    ledger.record_capture("q", "/w", tokens.signature(P2))
    ledger.record_stop("q")
    assert clusters()[cid]["state"] == "counting"
    assert clusters()[cid]["cooldown_until"] > clock["now"]


def test_no_resignal_after_done(rhome, clock):
    _signal(P1, "a")
    cid = next(iter(clusters()))
    ledger_api.set_cluster_state(cid, "done")
    for i in range(5):
        assert occ(f"n{i}") is None
    assert ledger_api.get_cluster(cid)["state"] == "done"


def test_api_set_state_and_get(rhome, clock):
    _signal(P1, "a")
    cid = next(iter(clusters()))
    ledger_api.set_cluster_state(cid, "candidate")
    assert ledger_api.get_cluster(cid)["state"] == "candidate"
    ledger_api.set_cluster_state(cid, "counting", cooldown=True)
    assert ledger_api.get_cluster(cid)["cooldown_until"] > clock["now"]
    assert ledger_api.get_cluster("nope") is None
    with pytest.raises(ValueError):
        ledger_api.set_cluster_state(cid, "bogus")


def test_two_concurrent_stops_one_signal(rhome, clock):
    occ("s0")
    occ("s1")
    results = []
    barrier = threading.Barrier(2)

    def go(sid):
        ledger.record_capture(sid, "/w", tokens.signature(P1))
        barrier.wait()
        results.append(ledger.record_stop(sid))

    ts = [threading.Thread(target=go, args=(f"c{i}",)) for i in range(2)]
    [t.start() for t in ts]
    [t.join() for t in ts]
    assert len([r for r in results if r]) == 1


def test_corrupt_ledger_quarantined(rhome, clock):
    occ("s1")
    (rhome / "state" / "ledger.json").write_text("{not json", encoding="utf-8")
    assert occ("s2") is None
    assert len(clusters()) == 1
    assert list((rhome / "state").glob("ledger.json.corrupt-*"))


def test_non_dict_ledger_quarantined(rhome, clock):
    occ("s1")
    (rhome / "state" / "ledger.json").write_text("[1,2]", encoding="utf-8")
    occ("s2")
    assert list((rhome / "state").glob("ledger.json.corrupt-*"))


def test_get_cluster_is_fresh_view_of_expiry(rhome, clock):
    _signal(P1, "a")
    cid = next(iter(clusters()))
    clock["now"] += 8 * DAY
    assert ledger_api.get_cluster(cid)["state"] == "counting"
    assert clusters()[cid]["state"] == "signaled"  # read path does not write


def test_load_oserror_does_not_quarantine(rhome, clock, monkeypatch):
    occ("s1")
    path = rhome / "state" / "ledger.json"
    before = path.read_bytes()
    real = open

    def flaky(file, *a, **k):
        if str(file).endswith("ledger.json"):
            raise PermissionError("locked")
        return real(file, *a, **k)

    with monkeypatch.context() as m:
        m.setattr(ledger, "open", flaky, raising=False)
        with pytest.raises(PermissionError):
            ledger.record_stop("s1")
    assert path.read_bytes() == before
    assert not list((rhome / "state").glob("ledger.json.corrupt-*"))


def test_malformed_cluster_entries_dropped(rhome, clock):
    occ("s1")
    path = rhome / "state" / "ledger.json"
    led = json.loads(path.read_text(encoding="utf-8"))
    led["clusters"]["bad1"] = "oops"
    led["clusters"]["bad2"] = {"state": "counting"}
    led["clusters"]["bad3"] = {"state": "weird", "sig": ["a"], "count": 1, "events": []}
    led["clusters"]["bad4"] = {"state": "counting", "sig": ["a"], "count": "x", "events": []}
    led["pending"]["p"] = 5
    path.write_text(json.dumps(led), encoding="utf-8")
    occ("s2")
    cs = clusters()
    assert len(cs) == 1 and next(iter(cs.values()))["count"] == 2
    ok, _ = audit.verify()
    assert ok


# ---- hooks ----
def test_hook_capture_stop_flow(rhome, monkeypatch, capsys):
    for i in range(2):
        cap = {"session_id": f"s{i}", "prompt": P1, "cwd": "/w"}
        assert run(monkeypatch, capsys, hooks.capture, cap) == ""
        stp = {"session_id": f"s{i}", "stop_hook_active": True}
        assert run(monkeypatch, capsys, hooks.stop, stp) == ""
    run(monkeypatch, capsys, hooks.capture, {"session_id": "s9", "prompt": P1, "cwd": "/w"})
    out = run(monkeypatch, capsys, hooks.stop, {"session_id": "s9"})
    data = json.loads(out)
    assert data["hookSpecificOutput"]["hookEventName"] == "Stop"
    assert "REUSE THRESHOLD" in data["hookSpecificOutput"]["additionalContext"]


@pytest.mark.parametrize(
    "payload",
    [
        {},
        {"prompt": P1},
        {"session_id": "s"},
        {"session_id": "", "prompt": P1},
        {"session_id": "s", "prompt": ""},
        {"session_id": "s", "prompt": 5},
        {"session_id": 5, "prompt": P1},
        {"session_id": "s", "prompt": "/help me please now"},
        b"",
        b"not json",
        b"\xef\xbb\xbf{}",
        b"\xff\xfe\x00bad",
        b"[1]",
        b"null",
    ],
)
@pytest.mark.parametrize("fn", ["capture", "stop", "session"])
def test_hooks_never_raise_on_bad_input(rhome, monkeypatch, capsys, fn, payload):
    assert run(monkeypatch, capsys, getattr(hooks, fn), payload) == ""
    assert clusters() == {}


def test_hook_one_megabyte_prompt(rhome, monkeypatch, capsys):
    big = json.dumps({"session_id": "s", "prompt": "word " * 200_000 + "alpha beta gamma delta"})
    assert run(monkeypatch, capsys, hooks.capture, big.encode()) == ""


def test_hook_swallows_internal_errors(rhome, monkeypatch, capsys):
    def boom(*a, **k):
        raise RuntimeError("x")

    def timeout(*a, **k):
        raise TimeoutError("lock")

    for fn in (boom, timeout):
        monkeypatch.setattr(ledger, "record_stop", fn)
        monkeypatch.setattr(ledger, "record_capture", fn)
        assert run(monkeypatch, capsys, hooks.stop, {"session_id": "s"}) == ""
        cap = {"session_id": "s", "prompt": P1}
        assert run(monkeypatch, capsys, hooks.capture, cap) == ""


def test_session_hook_records_and_model_switch_updates(rhome, monkeypatch, capsys):
    monkeypatch.setenv("CLAUDE_CODE_SESSION_ID", "parent-session")
    run(
        monkeypatch,
        capsys,
        hooks.session,
        {
            "session_id": "s1",
            "hook_event_name": "SessionStart",
            "model": "m-a",
            "agent_type": "reuse-reviewer",
        },
    )
    rec = sessions.get("s1")
    assert rec["model"] == "m-a" and rec["agent_type"] == "reuse-reviewer" and rec["nested"] is True
    run(
        monkeypatch,
        capsys,
        hooks.session,
        {"session_id": "s1", "hook_event_name": "PostModelSwitch", "to_model": "m-b"},
    )
    rec = sessions.get("s1")
    assert rec["model"] == "m-b" and rec["agent_type"] == "reuse-reviewer"


def test_session_hook_not_nested_without_env(rhome, monkeypatch, capsys):
    monkeypatch.delenv("CLAUDE_CODE_SESSION_ID", raising=False)
    monkeypatch.setenv("CLAUDECODE", "1")  # set for every Claude process; must be ignored
    run(monkeypatch, capsys, hooks.session, {"session_id": "s2", "model": "m"})
    assert sessions.get("s2")["nested"] is False


def test_session_hook_not_nested_when_env_equals_own_id(rhome, monkeypatch, capsys):
    monkeypatch.setenv("CLAUDE_CODE_SESSION_ID", "s3")
    run(monkeypatch, capsys, hooks.session, {"session_id": "s3", "model": "m"})
    assert sessions.get("s3")["nested"] is False


def test_guard_forwards_lazily(rhome, monkeypatch):
    import sys
    import types

    called = []
    fake = types.ModuleType("reusectl_core.guard")
    fake.main = lambda: called.append(1)
    monkeypatch.setitem(sys.modules, "reusectl_core.guard", fake)
    monkeypatch.setattr("reusectl_core.guard", fake, raising=False)
    import io

    class _Stdin:
        buffer = io.BytesIO(b"{}")

    monkeypatch.setattr(sys, "stdin", _Stdin())
    hooks.guard()
    assert called == [1]


def test_unicode_home(tmp_path, monkeypatch, clock):
    monkeypatch.setenv("REUSE_HOME", str(tmp_path / "Zoë Ng" / "reuse state"))
    occ("s1")
    assert len(clusters()) == 1
