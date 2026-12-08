# BuildMe

[![CI](https://github.com/Claude-Booster/BuildMe/actions/workflows/ci.yml/badge.svg)](https://github.com/Claude-Booster/BuildMe/actions/workflows/ci.yml)

![BuildMe lifecycle: a repeated task is counted, staged as an inactive candidate, reviewed in a separate session, and activated only by a human](docs/img/lifecycle.svg)

Claude Code repeats itself. BuildMe notices when you have done the same kind of task **three times**, lets Claude *propose* a reusable skill, subagent, rule or script, and keeps that proposal **inactive** until a separate reviewer session checks it and **you** approve it.

Claude never writes into your active setup on its own. Every step is logged, every approval is bound to a content hash, and every promotion can be rolled back.

## Install

```bash
git clone https://github.com/Claude-Booster/BuildMe.git
cd BuildMe
python install.py --dry-run   # shows exactly what will change (use python3 or, on Windows, py if python is not found)
python install.py             # installs; backs up settings.json first
```

Needs Python 3.10 or newer. Works on Windows, macOS and Linux. No packages to install. `python install.py --uninstall` removes the hooks, the CLAUDE.md block, the skill, the agent and `~/.claude-reuse/bin`, and restores `settings.json`. Your state, backups and promoted assets stay in `~/.claude-reuse`; roll back promoted assets first, then delete that folder to remove everything.

## How it works

1. **Count.** A hook compares each finished task to earlier ones using salted token hashes. Your prompts are never stored.
2. **Propose.** On the third repeat, Claude is asked to decide whether a reusable asset is justified and to check it does not duplicate anything you already have. It stages an inactive candidate or records that none is needed.
3. **Review.** In a new terminal run `claude --agent reuse-reviewer --model <most capable model>`. This independent session reads the candidate and gives a verdict.
4. **Approve.** You run `reusectl approve` and `reusectl promote` in your own terminal. You see who created and reviewed it before you confirm.

![Candidate status machine](docs/img/states.svg)

## Everyday commands

Run these in your own terminal. `reusectl` below is `python ~/.claude-reuse/bin/reusectl.py` (on Windows use `python "$HOME\.claude-reusein
eusectl.py"` in PowerShell).

| You want to | Run |
|---|---|
| See clusters and candidates | `reusectl status` |
| Approve a reviewed candidate | `reusectl approve <id> --by "<your name>"` (`--by` defaults to your OS user) |
| Activate it (then restart Claude Code) | `reusectl promote <id>` |
| Turn a candidate down (14-day cooldown) | `reusectl reject <id> "<reason>"` |
| Undo a promotion | `reusectl rollback <id>` |
| Check the audit log | `reusectl verify-audit` |

More detail: [runbook](docs/runbook.md), [architecture](docs/architecture.md), [threat model](docs/threat-model.md).

## What it protects against, and what it does not

BuildMe stops an over-eager or prompt-injected model from changing your Claude setup. Direct writes, shell commands that touch your assets, edits to candidates after review, and self-review are refused or sent to you for a decision, as tripwires.

It does **not** stop a hostile program running as your own user. It also does not cover a model that writes a script into `~/.claude-reuse/tmp/` and runs it, or one that fakes an interactive terminal. On macOS and Linux the Claude Code sandbox `denyWrite` setting closes these (see the threat model). Read the [threat model](docs/threat-model.md) before relying on it.

## Develop

```bash
pip install pytest ruff
ruff check .
pytest
```

CI runs on Ubuntu, macOS and Windows with Python 3.10 and 3.13.

## License

[MIT](LICENSE)
