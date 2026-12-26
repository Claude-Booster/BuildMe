#!/usr/bin/env python3
"""reusectl: thin launcher for BuildMe reuse governance. Stdlib only.

The launcher's own directory goes on sys.path (so it also works under `python -I` /
PYTHONSAFEPATH) and bytecode writing is disabled before reusectl_core is imported.
"""

import os
import sys

sys.dont_write_bytecode = True
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

import argparse  # noqa: E402
import getpass  # noqa: E402
import json  # noqa: E402

HOOK_NAMES = ("session", "capture", "stop", "guard")


def _run_hook(name: str) -> int:
    """Hooks are dispatched before any other core import. A PreToolUse hook that fails
    must exit 2 (blocking); any other failure exit would let the tool call proceed."""
    try:
        from reusectl_core import hooks

        getattr(hooks, name)()
    except Exception as exc:  # noqa: BLE001 - import or hook failure
        if name == "guard":
            print(f"reusectl guard unavailable ({type(exc).__name__}); closed", file=sys.stderr)
            sys.exit(2)
    return 0


def _parser() -> argparse.ArgumentParser:
    ap = argparse.ArgumentParser(prog="reusectl", description="BuildMe reuse governance")
    sub = ap.add_subparsers(dest="cmd", required=True, metavar="COMMAND")

    def add(name, help_, *args):
        sp = sub.add_parser(name, help=help_, description=help_)
        for a in args:
            sp.add_argument(a)
        return sp

    add("session", "hook: record session model/agent type (stdin JSON)")
    add("capture", "hook: remember a prompt signature (stdin JSON)")
    add("stop", "hook: count the finished turn (stdin JSON)")
    add("guard", "hook: PreToolUse guard (stdin JSON)")
    sp = sub.add_parser("status", help="show candidates", description="show candidates")
    sp.add_argument("id", nargs="?")
    sp = sub.add_parser(
        "inventory", help="list existing assets", description="list existing assets"
    )
    sp.add_argument("workspace", nargs="?", default=None)
    sp = add("propose", "stage a candidate", "manifest", "payload")
    sp.add_argument("--samples", default=None, help="JSON file of sample prompts (inside tmp)")
    add("review", "record an independent review", "id", "verdict")
    add("trial-input", "print the prompt for one trigger or dry run", "id", "kind", "n")
    add("evidence", "record a trigger or dry-run reply", "id", "kind", "n", "file")
    add("evidence-show", "show lint, samples and recorded runs of a candidate", "id")
    add("decline", "no asset needed for a cluster", "cluster", "reason")
    add("hash", "print the payload hash of a candidate", "id")
    sp = add("approve", "human: approve a reviewed candidate and install it", "id")
    sp.add_argument("--by", default=None, help="approver name (default: OS user)")
    add("promote", "human: retry the install of an approved candidate", "id")
    add("rollback", "human: remove a promoted asset", "id")
    add("reject", "human: reject a candidate", "id", "reason")
    add("verify-audit", "verify the audit hash chain")
    return ap


def _lifecycle():
    from reusectl_core import lifecycle

    return lifecycle


def _read_bytes(path: str, what: str) -> bytes:
    try:
        with open(path, "rb") as f:
            return f.read()
    except OSError as e:
        raise _lifecycle().LifecycleError(f"cannot read {what}: {e.strerror or e}") from None


def _emit(text: str) -> None:
    """Write text as UTF-8 bytes whatever the console locale (Claude Code reads UTF-8)."""
    data = (text + "\n").encode("utf-8")  # encode first: nothing is written on failure
    buf = getattr(sys.stdout, "buffer", None)
    if buf is None:
        sys.stdout.write(text + "\n")
        sys.stdout.flush()
        return
    buf.write(data)
    buf.flush()


def _dispatch(a: argparse.Namespace, argv: list[str]) -> int:
    lifecycle = _lifecycle()
    c = a.cmd
    if c == "status":
        print(json.dumps(lifecycle.status(a.id), indent=2))
    elif c == "inventory":
        print(json.dumps(lifecycle.inventory(a.workspace or os.getcwd()), indent=2))
    elif c == "propose":
        try:
            manifest = json.loads(_read_bytes(a.manifest, "manifest").decode("utf-8-sig"))
        except ValueError:
            raise lifecycle.LifecycleError("manifest is not valid UTF-8 JSON") from None
        print("proposed " + lifecycle.propose(manifest, a.payload, argv=argv))
    elif c == "trial-input":
        prompt = lifecycle.trial_input(a.id, a.kind, a.n, argv=argv)
        try:
            _emit(prompt)
        except BaseException:
            lifecycle.void_trial_input(prompt)  # undelivered: the run must not count
            raise
    elif c == "evidence":
        lifecycle.record_evidence(
            a.id, a.kind, a.n, _read_bytes(a.file, "evidence file"), argv=argv
        )
        print(f"recorded {a.kind} evidence for {a.id} sample {a.n}")
    elif c == "evidence-show":
        _emit(lifecycle.evidence_show(a.id))
    elif c == "review":
        lifecycle.review(a.id, argv=argv, verdict_bytes=_read_bytes(a.verdict, "verdict"))
        print(f"reviewed {a.id}")
    elif c == "decline":
        lifecycle.decline(a.cluster, a.reason)
        print(f"declined {a.cluster}")
    elif c == "hash":
        print(lifecycle.hash_of(a.id))
    elif c == "approve":
        try:
            user = getpass.getuser()
        except Exception:  # noqa: BLE001
            raise lifecycle.LifecycleError("cannot determine the OS user") from None
        # the OS user (and via=terminal/session) is recorded next to the name by lifecycle
        lifecycle.approve(a.id, (a.by or "").strip() or None, argv=argv, os_user=user)
    elif c == "promote":
        lifecycle.promote(a.id)
    elif c == "rollback":
        lifecycle.rollback(a.id, argv=argv)
    elif c == "reject":
        lifecycle.reject(a.id, a.reason, argv=argv)
    elif c == "verify-audit":
        from reusectl_core import audit

        ok, n = audit.verify()
        print(f"audit ok ({n} records)" if ok else f"audit FAILED at record {n}")
        return 0 if ok else 1
    return 0


def main(argv: list[str] | None = None) -> int:
    argv = list(sys.argv[1:] if argv is None else argv)
    if len(argv) == 1 and argv[0] in HOOK_NAMES:
        return _run_hook(argv[0])
    a = _parser().parse_args(argv)  # argparse errors exit 2 with usage
    try:
        return _dispatch(a, argv)
    except KeyError as e:
        print(
            f"reusectl: unknown cluster or candidate: {e.args[0] if e.args else ''}",
            file=sys.stderr,
        )
    except OSError as e:
        print(f"reusectl: {e.strerror or type(e).__name__}", file=sys.stderr)
    except Exception as e:  # noqa: BLE001 - never show a traceback
        if type(e).__name__ == "LifecycleError":  # refusal; message is meant for the user
            print(f"reusectl: {e}", file=sys.stderr)
        else:
            print(f"reusectl: internal error ({type(e).__name__})", file=sys.stderr)
    return 1


if __name__ == "__main__":
    sys.exit(main())
