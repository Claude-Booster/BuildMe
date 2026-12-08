# Runbook

Run these in your own terminal, not through Claude. `reusectl` below stands for `python ~/.claude-reuse/bin/reusectl.py`.

## Review a candidate

1. Open a new terminal and run `claude --agent reuse-reviewer --model <most capable model>`.
2. Type `Review candidate <id>.`
3. The reviewer writes a verdict. It is advice only.

The reviewer's `review` command needs a fresh guard attestation, which expires after 60 seconds and works once. If it reports an expired attestation, ask the reviewer to run the command again. On Windows, give the reviewer paths in single quotes, with forward slashes, or relative to the current folder. An unquoted `C:\dir\file.md` is read differently by the guard and is denied.

## Approve and activate

```bash
reusectl status
reusectl approve <id> --by "<your name>"   # shows target, files, hash, creator and reviewer; type the id to confirm
reusectl promote <id>                 # restart Claude Code afterwards
```

Promotion refuses: unapproved candidates, changed payloads, targets outside the allowlist, protected names, and existing targets.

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

## Known limits

- **Linked asset folders are refused.** If `~/.claude/skills`, `~/.claude/agents`, `~/.claude/rules` or a workspace `.claude/...` folder is a symlink or junction (for example from a dotfile manager), promotion and proposals are refused, because a link could redirect an install anywhere. Link individual skill folders inside a real `skills` folder instead.
- **Developing BuildMe with Claude Code:** the guard denies shell commands that mention `reusectl` or the state folder, including `grep`, `pytest` runs and commit messages. Run those in your own terminal, or install BuildMe only on machines where you do not develop it.
- Candidates that are rejected stay under `~/.claude-reuse/candidates/<id>` with status `rejected`.

## Allowed targets

Global: `~/.claude/{skills,agents,rules}`. Workspace: `.claude/{skills,agents,rules}` and `scripts/reuse`.
