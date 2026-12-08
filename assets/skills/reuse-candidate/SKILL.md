---
name: reuse-candidate
description: Use when a REUSE THRESHOLD message appears. Decides whether to stage an inactive reusable asset candidate, or to decline because none is needed.
allowed-tools: Read, Grep, Glob, Bash({{REUSECTL}} inventory *), Bash({{REUSECTL}} propose *), Bash({{REUSECTL}} status *), Bash({{REUSECTL}} decline *), Write(~/.claude-reuse/tmp/**)
---

# Reuse candidate procedure

`reusectl` below means the command `{{REUSECTL}}`.

## 1. Confirm
State the repeated task family in one sentence and the cluster id from the
REUSE THRESHOLD message (run `reusectl status` if unknown). If the
repetitions were retries, corrections, or governance work, go to step 6
(decline).

## 2. Inventory
Run `{{REUSECTL}} inventory "<absolute cwd>"` with the literal path, no
shell variables. Also read ~/.claude/CLAUDE.md, ./CLAUDE.md,
./.claude/rules, and any scripts the task used.

## 3. Decide (pick the smallest thing that works)
| Need | Asset |
|---|---|
| Always-true short fact for one project | rule in .claude/rules (workspace) |
| Multi-step procedure run in the main conversation | skill |
| Isolated context, restricted tools, or noisy output | subagent |
| Deterministic, testable steps | script under scripts/reuse + skill that calls it |
| Nothing reusable, or an existing asset covers >=80% | no asset needed: go to step 6 |

Scope = workspace unless the task is clearly project-independent AND the
threshold message said `global-eligible`.

## 4. Deduplicate
For every inventory item compare name, description, trigger, tools, and
purpose. If an item overlaps, prefer recommending an edit to that item (as a
text proposal to the user) over creating a new asset. Never reuse an
existing name; if no new asset is justified, go to step 6.

## 5. Stage (inactive)
Write the payload into a temporary folder under ~/.claude-reuse/tmp/<name>/
(for a skill: <name>/SKILL.md plus resources; for an agent: one .md file).
The payload is exactly what will be installed at the target. Layout: a skill
payload is tmp/<name>/SKILL.md (the folder is the skill's contents, no extra
nesting); an agent or rule payload is tmp/<name>/<name>.md. Write the manifest
at ~/.claude-reuse/tmp/<name>.manifest.json, outside the payload:
{"name":"...","type":"skill|agent|rule|script",
 "scope":"workspace|global",
 "target":".claude/skills/<name> or ~/.claude/skills/<name>",
 "workspace":"<absolute cwd>","cluster":"<id>",
 "rationale":"...","dedup_report":"<items compared and why no conflict>",
 "tests":"<how a human verifies it works>"}
Run: `reusectl propose <manifest> <payload_dir>`

Then tell the user: candidate id, what it is, why, conflicts checked, and
"Review in a NEW session: claude --agent reuse-reviewer --model <most capable model>. The human then runs
reusectl approve and promote." Do not review, approve, or promote.

## Argument rules
Free-text arguments (reasons, rationale) must be plain words only: no
$ ; & | < > or backticks.

## 6. Decline (no asset needed)
If no asset is needed (retries, governance work, existing asset covers it,
or nothing reusable), run `reusectl decline <cluster> "<one-line reason>"`
and tell the user briefly why. This ends the procedure.
