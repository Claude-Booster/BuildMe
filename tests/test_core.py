"""Tests for reusectl_core primitives."""

from __future__ import annotations

import io as stdio
import multiprocessing as mp
import os
import subprocess
import sys
import time
from pathlib import Path

import pytest

from reusectl_core import attest, audit, hashing, paths, sessions
from reusectl_core import io as rio
from reusectl_core.lock import state_lock

SRC_ROOT = str(Path(__file__).resolve().parent.parent)


# ---- spawn-safe workers (top level) ----
def _counter_worker(barrier, counter_path):
    from reusectl_core.lock import state_lock as lk

    barrier.wait(30)
    with lk():
        with open(counter_path, encoding="utf-8") as f:
            n = int(f.read() or "0")
        time.sleep(0.01)
        with open(counter_path, "w", encoding="utf-8") as f:
            f.write(str(n + 1))


def _salt_worker(barrier, out_q):
    from reusectl_core import io as r

    barrier.wait(30)
    out_q.put(r.salt().hex())


# ---- paths ----
def test_home_override_expands_tilde(rhome, monkeypatch, tmp_path):
    monkeypatch.setenv("REUSE_HOME", "~/x-reuse")
    assert paths.home() == Path(os.path.expanduser("~/x-reuse"))
    monkeypatch.delenv("REUSE_HOME")
    assert paths.home() == Path.home() / ".claude-reuse"


def test_home_with_spaces_unicode(tmp_path, monkeypatch):
    h = tmp_path / "Zoë Ng" / "re use"
    monkeypatch.setenv("REUSE_HOME", str(h))
    rio.write_json("state/x.json", {"k": "ü€"})
    assert rio.read_json("state/x.json", None) == {"k": "ü€"}
    with state_lock():
        pass
    audit.append("evt", note="é")
    assert audit.verify() == (True, 1)
    assert len(rio.hid("a")) == 16
    sessions.put("s1", {"model": "m"})
    assert sessions.get("s1") == {"model": "m"}
    assert str(h) in paths.reusectl_cmd()
    assert paths.reusectl_cmd().startswith(f'"{sys.executable}"')


def test_is_within_case_dotdot_symlink_8dot3(tmp_path):
    root = tmp_path / "Root"
    (root / "a").mkdir(parents=True)
    assert paths.is_within(root / "a", root)
    assert paths.is_within(root, root)
    assert not paths.is_within(root / ".." / "other", root)
    assert not paths.is_within(root / "a" / ".." / "..", root)
    assert not paths.is_within(tmp_path / "RootX", root)
    if os.name == "nt":
        assert paths.is_within(Path(str(root / "a").upper()), root)
        import ctypes

        buf = ctypes.create_unicode_buffer(500)
        n = ctypes.windll.kernel32.GetShortPathNameW(str(root), buf, 500)
        if n:
            assert paths.is_within(Path(buf.value) / "a", root)
    outside = tmp_path / "outside"
    outside.mkdir()
    link = root / "lnk"
    try:
        os.symlink(outside, link, target_is_directory=True)
    except (OSError, NotImplementedError):
        if os.name != "nt":
            pytest.skip("symlinks unavailable")
        r = subprocess.run(
            ["cmd", "/c", "mklink", "/J", str(link), str(outside)],
            stdin=subprocess.DEVNULL,
            capture_output=True,
        )
        if r.returncode != 0:
            pytest.skip("cannot create symlink or junction")
    assert not paths.is_within(link, root)


# ---- io ----
def test_atomic_write_survives_replace_permissionerror(rhome, monkeypatch):
    real = os.replace
    calls = {"n": 0}

    def flaky(a, b):
        calls["n"] += 1
        if calls["n"] < 3:
            raise PermissionError("locked")
        return real(a, b)

    monkeypatch.setattr(os, "replace", flaky)
    rio.write_json("state/a.json", {"v": 1})
    assert calls["n"] == 3
    assert rio.read_json("state/a.json", None) == {"v": 1}
    assert not list((rhome / "state").glob("*.tmp"))


def test_read_json_default_on_missing_or_corrupt(rhome):
    assert rio.read_json("state/none.json", {"d": 1}) == {"d": 1}
    (rhome / "state").mkdir(parents=True)
    (rhome / "state" / "bad.json").write_text("{nope", encoding="utf-8")
    assert rio.read_json("state/bad.json", []) == []


def _stdin(monkeypatch, data: bytes):
    monkeypatch.setattr(sys, "stdin", stdio.TextIOWrapper(stdio.BytesIO(data), encoding="utf-8"))


def test_stdin_non_utf8_1mb_empty(monkeypatch):
    _stdin(monkeypatch, b"\xff\xfe" + b"\x80" * (1024 * 1024))
    assert rio.read_stdin_json() == {}
    _stdin(monkeypatch, b"[1,2]")
    assert rio.read_stdin_json() == {}
    _stdin(monkeypatch, b"")
    assert rio.read_stdin_json() == {}
    big = b'{"p":"' + b"x" * (1024 * 1024) + b'"}'
    _stdin(monkeypatch, big)
    assert len(rio.read_stdin_json()["p"]) == 1024 * 1024
    _stdin(monkeypatch, '{"p":"é"}'.encode())
    assert rio.read_stdin_json() == {"p": "é"}


def test_salt_race_single_value(rhome):
    ctx = mp.get_context("spawn")
    barrier = ctx.Barrier(8)
    q = ctx.Queue()
    env_pp = os.environ.get("PYTHONPATH", "")
    os.environ["PYTHONPATH"] = SRC_ROOT + os.pathsep + env_pp
    try:
        procs = [ctx.Process(target=_salt_worker, args=(barrier, q)) for _ in range(8)]
        for p in procs:
            p.start()
        vals = {q.get(timeout=60) for _ in procs}
        for p in procs:
            p.join(30)
    finally:
        os.environ["PYTHONPATH"] = env_pp
    assert len(vals) == 1
    assert rio.salt().hex() in vals
    assert rio.hid("x") == rio.hid("x") != rio.hid("y")


# ---- lock ----
def test_lock_two_processes_serialize(rhome, tmp_path):
    counter = tmp_path / "counter.txt"
    counter.write_text("0", encoding="utf-8")
    ctx = mp.get_context("spawn")
    barrier = ctx.Barrier(8)
    env_pp = os.environ.get("PYTHONPATH", "")
    os.environ["PYTHONPATH"] = SRC_ROOT + os.pathsep + env_pp
    try:
        args = (barrier, str(counter))
        procs = [ctx.Process(target=_counter_worker, args=args) for _ in range(8)]
        for p in procs:
            p.start()
        for p in procs:
            p.join(60)
    finally:
        os.environ["PYTHONPATH"] = env_pp
    assert all(p.exitcode == 0 for p in procs)
    assert counter.read_text(encoding="utf-8") == "8"


def test_lock_is_reentrant_in_thread(rhome):
    with state_lock():
        with state_lock():
            pass
        audit.append("inside-lock")
    assert audit.verify() == (True, 1)


def test_lock_released_when_holder_killed(rhome):
    code = (
        "import sys,time\n"
        f"sys.path.insert(0, {SRC_ROOT!r})\n"
        "from reusectl_core.lock import state_lock\n"
        "with state_lock():\n"
        "    print('held', flush=True)\n"
        "    time.sleep(120)\n"
    )
    holder = subprocess.Popen(
        [sys.executable, "-c", code],
        stdin=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        env=os.environ.copy(),
    )
    try:
        assert holder.stdout.readline().strip() == b"held"
        holder.kill()
        holder.wait(10)
        t0 = time.time()
        with state_lock():
            pass
        assert time.time() - t0 < 10
    finally:
        holder.kill()
        holder.stdout.close()


# ---- audit ----
def test_audit_chain_detects_edit(rhome):
    for i in range(3):
        audit.append("e", i=i)
    assert audit.verify() == (True, 3)
    log = rhome / "state" / "audit.jsonl"
    text = log.read_text(encoding="utf-8")
    log.write_text(text.replace('"i": 1', '"i": 9').replace('"i":1', '"i":9'), encoding="utf-8")
    ok, _ = audit.verify()
    assert ok is False


def test_audit_verify_empty_and_truncated(rhome):
    assert audit.verify() == (True, 0)
    for i in range(3):
        audit.append("e", i=i)
    log = rhome / "state" / "audit.jsonl"
    lines = log.read_text(encoding="utf-8").splitlines()
    log.write_text("\n".join(lines[:2]) + "\n", encoding="utf-8")  # drop last record
    assert audit.verify()[0] is False
    log.write_text("\n".join(lines) + "\n", encoding="utf-8")
    assert audit.verify() == (True, 3)
    log.write_text("\n".join(lines)[:-20], encoding="utf-8")  # cut mid-record
    assert audit.verify()[0] is False
    log.write_text("", encoding="utf-8")
    assert audit.verify()[0] is False


# ---- hashing ----
def test_tree_hash_posix_stable_and_symlink_rejected(tmp_path):
    d = tmp_path / "t"
    (d / "sub").mkdir(parents=True)
    (d / "a.txt").write_bytes(b"A")
    (d / "sub" / "b.txt").write_bytes(b"B")
    h1 = hashing.tree_hash(d)
    assert len(h1) == 64 and h1 == hashing.tree_hash(d)
    (d / "a.txt").write_bytes(b"AA")
    assert hashing.tree_hash(d) != h1
    (d / "a.txt").write_bytes(b"A")
    assert hashing.tree_hash(d) == h1
    # same content, different name boundary must differ
    e = tmp_path / "e"
    e.mkdir()
    (e / "a.txt").write_bytes(b"A")
    (e / "b.txt").write_bytes(b"B")
    assert hashing.tree_hash(e) != h1
    link = d / "ln"
    try:
        os.symlink(d / "a.txt", link)
    except (OSError, NotImplementedError):
        pytest.skip("symlinks unavailable")
    with pytest.raises(ValueError):
        hashing.tree_hash(d)
    with pytest.raises(ValueError):
        hashing.tree_hash(link)


# ---- attest ----
def test_attest_ttl_expired_sha_mismatch_replay(rhome):
    argv = ["propose", "c1", "--x"]
    key = attest.key_for("propose", "c1")
    assert attest.peek_fresh(key) is None
    attest.write(key, {"session_id": "s", "command_sha": attest.command_sha(argv)})
    assert attest.peek_fresh(key)["session_id"] == "s"
    rec = attest.consume(key, argv)
    assert rec["session_id"] == "s"
    assert (rhome / "state" / "attest" / "used").is_dir()
    with pytest.raises(attest.AttestError):  # replay
        attest.consume(key, argv)
    # sha mismatch
    attest.write(key, {"session_id": "s", "command_sha": attest.command_sha(argv)})
    with pytest.raises(attest.AttestError):
        attest.consume(key, ["propose", "c1", "--y"])
    with pytest.raises(attest.AttestError):  # consumed even on mismatch
        attest.consume(key, argv)
    # expired
    old = time.time() - attest.TTL - 5
    attest.write(key, {"session_id": "s", "command_sha": attest.command_sha(argv), "ts": old})
    assert attest.peek_fresh(key) is None
    with pytest.raises(attest.AttestError):
        attest.consume(key, argv)
    assert attest.TTL == 60


def test_attest_argv_from_command():
    cmd = f'"{sys.executable}" "/h/bin/reusectl.py" propose c1 --name "a b"'
    assert attest.argv_from_command(cmd) == ["propose", "c1", "--name", "a b"]


def test_ledger_api_is_implemented_and_reports_unknown_clusters(rhome):
    """Task 2 implements the Task 1 interface; names and unknown-cluster behaviour are fixed."""
    from reusectl_core import ledger_api

    assert ledger_api.get_cluster("nope") is None
    with pytest.raises(KeyError):
        ledger_api.set_cluster_state("nope", "counting")
    assert not ledger_api.workspaces("nope")


@pytest.mark.skipif(os.name != "nt", reason="junctions are Windows-only")
def test_tree_hash_rejects_junction(tmp_path):
    d = tmp_path / "t"
    d.mkdir()
    (d / "a.txt").write_bytes(b"A")
    target = tmp_path / "target"
    target.mkdir()
    r = subprocess.run(
        ["cmd", "/c", "mklink", "/J", str(d / "j"), str(target)],
        stdin=subprocess.DEVNULL,
        capture_output=True,
    )
    if r.returncode != 0:
        pytest.skip("cannot create junction")
    with pytest.raises(ValueError):
        hashing.tree_hash(d)


def test_salt_regenerated_when_short_file(rhome):
    (rhome / "state").mkdir(parents=True)
    (rhome / "state" / "salt").write_bytes(b"")
    v = rio.salt()
    assert len(v) == 32 and rio.salt() == v
    (rhome / "state" / "salt").write_bytes(b"abc")
    assert len(rio.salt()) == 32


def test_attest_consume_corrupt_and_permissionerror(rhome, monkeypatch):
    argv = ["hash", "c"]
    key = attest.key_for("hash", "c")
    d = rhome / "state" / "attest"
    d.mkdir(parents=True)
    (d / f"{key}.json").write_text("{nope", encoding="utf-8")
    with pytest.raises(attest.AttestError):
        attest.consume(key, argv)
    real = os.replace
    calls = {"n": 0}

    def flaky(a, b):
        calls["n"] += 1
        if calls["n"] < 3:
            raise PermissionError("locked")
        return real(a, b)

    attest.write(key, {"command_sha": attest.command_sha(argv)})
    monkeypatch.setattr(os, "replace", flaky)
    attest.consume(key, argv)
    assert calls["n"] >= 3


def test_stdin_utf8_bom(monkeypatch):
    _stdin(monkeypatch, b"\xef\xbb\xbf" + b'{"a": 1}')
    assert rio.read_stdin_json() == {"a": 1}


def test_audit_accepts_non_json_values(rhome):
    audit.append("e", p=Path("x"), s={1, 2})
    assert audit.verify() == (True, 1)


def test_reusectl_cmd_rejects_shell_metachar_paths(tmp_path, monkeypatch):
    monkeypatch.setenv("REUSE_HOME", str(tmp_path / "a$b"))
    with pytest.raises(ValueError):
        paths.reusectl_cmd()


@pytest.mark.skipif(os.name != "nt", reason="windows spin lock only")
def test_lock_acquire_timeout_on_windows(rhome, monkeypatch):
    from reusectl_core import lock

    code = (
        "import sys,time\n"
        f"sys.path.insert(0, {SRC_ROOT!r})\n"
        "from reusectl_core.lock import state_lock\n"
        "with state_lock():\n"
        "    print('held', flush=True)\n"
        "    time.sleep(60)\n"
    )
    holder = subprocess.Popen(
        [sys.executable, "-c", code],
        stdin=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        env=os.environ.copy(),
    )
    try:
        assert holder.stdout.readline().strip() == b"held"
        monkeypatch.setattr(lock, "ACQUIRE_TIMEOUT", 0.3)
        with pytest.raises(TimeoutError), state_lock():
            pass
    finally:
        holder.kill()
        holder.wait(10)
        holder.stdout.close()
