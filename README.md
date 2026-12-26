# BuildMe

[![CI](https://github.com/Claude-Booster/BuildMe/actions/workflows/ci.yml/badge.svg)](https://github.com/Claude-Booster/BuildMe/actions/workflows/ci.yml)

![BuildMe lifecycle: a repeated task is counted, staged as an inactive candidate, reviewed automatically by the most capable model in the same session, and activated when you approve](docs/img/lifecycle.svg)

Claude Code repeats itself. BuildMe notices when you have done the same kind of task **three times**, lets Claude *propose* a reusable skill, subagent, rule or script, and keeps that proposal **inactive** until a higher-capability reviewer has checked it and **you** approve it.

Everything happens in your normal Claude Code conversation. Claude never writes into your active setup on its own. Every step is logged, every approval is bound to a content hash, and every installed asset can be rolled back.

## Install

```bash
git clone https://github.com/Claude-Booster/BuildMe.git
cd BuildMe
python install.py --dry-run   # shows exactly what will change (use python3 or, on Windows, py if python is not found)
python install.py             # installs; backs up settings.json first
```

Needs Python 3.10 or newer and **Claude Code 2.1.345 or later** (older versions cannot tell BuildMe which model the reviewer ran on, so reviews are refused). Works on Windows, macOS and Linux. No packages to install. `python install.py --uninstall` removes the hooks, the CLAUDE.md block, the skill, the agent and `~/.claude-reuse/bin`, and restores `settings.json`. Your state, backups and promoted assets stay in `~/.claude-reuse`; roll back promoted assets first, then delete that folder to remove everything.

## How it works

1. **Count.** A hook compares each finished task to earlier ones using salted token hashes. Your prompts are never stored.
2. **Propose.** On the third similar task, Claude decides whether a reusable asset is justified and checks it does not duplicate anything you already have. It stages an inactive draft, or records that none is needed.
3. **Pre-review checks (v1.3, skills and agents).** Before the reviewer sees a draft, BuildMe lints its frontmatter against the fields Claude Code documents. This is a hard gate: a draft with lint errors is not staged. Claude also supplies 2-3 sample prompts that match the repeated task and 1-2 that should not. A read-only `reuse-tester` subagent then runs a trigger check (would a session select this skill or agent for each sample, given its description and your existing items?) and a dry run (what would it do for a sample?). Both are simulations by a model reading text, not the real selector or the real asset, and the launching session reports the results, so they are advice, not proof. The reviewer sees everything and the approve dialog shows a one-line summary. Rules and scripts get lint only. **Privacy trade-off:** the sample prompts and the tester replies are stored until the candidate closes and deleted by cleanup; the token hashes of step 1 are unchanged. To turn the samples, trigger check and dry run off (lint still runs), set `"pre_review_checks": false` in `~/.claude-reuse/config.json`.
4. **Review.** Claude automatically hands the draft to a reviewer subagent in the same session, run on the most capable model family available (never below Sonnet or the author's own tier; the default ranking is Fable, Opus, Sonnet, Haiku, overridable with `model_ranking` in `~/.claude-reuse/config.json`). If the top model is unavailable it retries one tier down. A same-tier review is allowed but flagged as "same capability tier as the author; no stronger model was used". You do not open anything or launch anything. The reviewer reads the draft and gives a verdict.
5. **Approve.** Say `approve <id>` or `reject <id> <reason>` in the same conversation. Claude Code shows a confirmation dialog with the details (what it is, where it would go, who reviewed it and the verdict). Click Allow. Approval activates it immediately, so there is no separate promote step. BuildMe then prints how it loads: per the Claude Code docs, skills and agents are available in the running session (run `/reload-skills`, or restart, if one isn't listed; a first install into a new `skills` or `agents` folder needs a restart), rules apply from your next session. Claude uses a skill or agent on its own only when a request matches its description; you can always ask for it by name.
6. **Cleanup.** Draft files and stored samples are removed automatically, whether you approved or rejected. The record and audit trail stay.

Rolling back an installed asset works the same way: say `rollback <id>` and click Allow.

**Permission modes.** The confirmation dialog only appears in the default permission mode. In auto, bypass, accept-edits and plan modes the guard refuses approve, reject and rollback, and tells you the terminal command to run instead (see below). Switch to default mode, or use a terminal.

![Candidate status machine](docs/img/states.svg)

## Everyday commands

You normally just talk to Claude. The terminal commands below do the same things and always work. `reusectl` is `python ~/.claude-reuse/bin/reusectl.py` (on Windows, run `python "$HOME/.claude-reuse/bin/reusectl.py"` in PowerShell).

| You want to | Say in the session | Or run in a terminal |
|---|---|---|
| See clusters and candidates | "show reuse status" | `reusectl status` |
| Approve and activate a reviewed candidate | `approve <id>` | `reusectl approve <id> --by "<your name>"` (`--by` defaults to your OS user) |
| Turn a candidate down (14-day cooldown) | `reject <id> <reason>` | `reusectl reject <id> "<reason>"` |
| Undo an installed asset | `rollback <id>` | `reusectl rollback <id>` |
| Retry an install that failed after approval | not needed | `reusectl promote <id>` |
| Check the audit log | not needed | `reusectl verify-audit` |

More detail: [runbook](docs/runbook.md), [architecture](docs/architecture.md), [threat model](docs/threat-model.md).

## What it protects against, and what it does not

BuildMe stops an over-eager or prompt-injected model from changing your Claude setup. Direct writes, shell commands that touch your assets, edits to candidates after review, and self-review are refused or sent to you for a decision, as tripwires. The reviewer runs in your session, so its independence rests on a fresh reviewer subagent whose identity and model the guard records, a fixed launch prompt, hash-bound candidates and your own click. The creating session can also message a running reviewer, so the fixed launch prompt is not a complete independence control; the reviewer is told to ignore such messages, and you see the verdict, reviewer identity and model before deciding. You can still click Allow without reading the dialog, so read it.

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
