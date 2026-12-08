# Runbook

Run these in your own terminal, not through Claude. `reusectl` below stands for `python ~/.claude-reuse/bin/reusectl.py`.

## Review a candidate

1. Open a new terminal and run `claude --agent reuse-reviewer --model <most capable model>`.
2. Type `Review candidate <id>.`
3. The reviewer writes a verdict. It is advice only.

## Approve and activate

```bash
reusectl status
reusectl approve <id> "<your name>"   # shows target, files, hash, creator and reviewer; type the id to confirm
reusectl promote <id>                 # restart Claude Code afterwards
```

Promotion refuses: unreviewed candidates, changed payloads, targets outside the allowlist, protected names, and existing targets.

## Say no

```bash
reusectl reject <id> "<reason>"       # 14-day cooldown for that task family
```

## Undo

```bash
reusectl rollback <id>                # refused if you edited the promoted file since
```

## Check the audit log

```bash
reusectl verify-audit
```

The log is hash-chained for change detection. It is not tamper-proof against a process running as you.

## Allowed targets

Global: `~/.claude/{skills,agents,rules}`. Workspace: `.claude/{skills,agents,rules}` and `scripts/reuse`.
