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

from reusectl_core import audit, hooks, lifecycle  # noqa: E402

HOOKS = {"session": hooks.session, "capture": hooks.capture, "stop": hooks.stop}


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
    sp = sub.add_parser("inventory", help="list existing assets", description="list assets")
    sp.add_argument("workspace", nargs="?", default=None)
    add("propose", "stage a candidate", "manifest", "payload")
    add("review", "record an independent review", "id", "verdict")
    add("decline", "no asset needed for a cluster", "cluster", "reason")
    add("hash", "print the payload hash of a candidate", "id")
    sp = add("approve", "human: approve a reviewed candidate", "id")
    sp.add_argument("--by", default=None, help="approver name (default: OS user)")
    add("promote", "human: install an approved candidate", "id")
    add("rollback", "human: remove a promoted asset", "id")
    add("reject", "human: reject a candidate", "id", "reason")
    add("verify-audit", "verify the audit hash chain")
    return ap


def _read_bytes(path: str, what: str) -> bytes:
    try:
        with open(path, "rb") as f:
            return f.read()
    except OSError as e:
        raise lifecycle.LifecycleError(f"cannot read {what}: {e.strerror or e}") from None


def _dispatch(a: argparse.Namespace, argv: list[str]) -> int:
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
    elif c == "review":
        lifecycle.review(a.id, argv=argv, verdict_bytes=_read_bytes(a.verdict, "verdict"))
        print(f"reviewed {a.id}")
    elif c == "decline":
        lifecycle.decline(a.cluster, a.reason)
        print(f"declined {a.cluster}")
    elif c == "hash":
        print(lifecycle.hash_of(a.id))
    elif c == "approve":
        lifecycle.approve(a.id, a.by or getpass.getuser())
    elif c == "promote":
        lifecycle.promote(a.id)
    elif c == "rollback":
        lifecycle.rollback(a.id)
    elif c == "reject":
        lifecycle.reject(a.id, a.reason)
    elif c == "verify-audit":
        ok, n = audit.verify()
        print(f"audit ok ({n} records)" if ok else f"audit FAILED at record {n}")
        return 0 if ok else 1
    return 0


def main(argv: list[str] | None = None) -> int:
    argv = list(sys.argv[1:] if argv is None else argv)
    if len(argv) == 1 and argv[0] in HOOKS:
        HOOKS[argv[0]]()
        return 0
    if argv == ["guard"]:
        hooks.guard()
        return 0
    a = _parser().parse_args(argv)  # argparse errors exit 2 with usage
    try:
        return _dispatch(a, argv)
    except KeyError as e:
        print(
            f"reusectl: unknown cluster or candidate: {e.args[0] if e.args else ''}",
            file=sys.stderr,
        )
    except lifecycle.LifecycleError as e:
        print(f"reusectl: {e}", file=sys.stderr)
    except OSError as e:
        print(f"reusectl: {e.strerror or type(e).__name__}", file=sys.stderr)
    return 1


if __name__ == "__main__":
    sys.exit(main())
