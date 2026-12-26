# Runbook

Most steps happen in your Claude Code session. Terminal commands also work and are the fallback. `reusectl` below stands for `python ~/.claude-reuse/bin/reusectl.py`. Requires Claude Code 2.1.345 or later.

## Pre-review checks (v1.3)

For skill and agent candidates, Claude lints the draft, supplies sample prompts, and has the read-only `reuse-tester` subagent run a trigger check and a dry run before the reviewer is launched. You do nothing. Lint errors refuse the proposal (nothing is staged); Claude fixes and proposes again.

**Reading the approve dialog.** The pre-review line shows the lint warning count, the trigger summary ("n/n positives selected, m negatives clean, SIMULATED, reported by the launching session"), and whether a dry run exists. Other values: "pre-review checks skipped (privacy setting)" and "no pre-review checks (pre-v1.3)". The same detail is in `reusectl evidence-show <id>`. These lines are advice from a model reading text, reported by the session that created the candidate. They are not proof the skill will trigger in real use.

**`trigger-<n>-<run>` tokens.** A failed trigger run (a positive sample not selected, or a negative that selected the candidate) gets a token such as `trigger-2-1`: sample number `n` as printed by `evidence-show`, run 1 or 2. The reviewer must quote every such token in `blocking` or `non_blocking`, or `review` is refused. If you see one in the verdict, that sample's simulation failed; read why before approving.

**Re-running once.** Each sample allows at most 2 runs (tickets are minted by `reusectl trial-input <id> trigger|dryrun <n>`). If a run failed, ask Claude to re-run that sample once. Both runs are kept and shown, and a sample counts as passing only if every run passed. A third run is refused. Evidence cannot be added after the review.

**Opt out.** Set `"pre_review_checks": false` in `~/.claude-reuse/config.json`. Lint still runs; no samples are stored and no trigger check or dry run happens. The candidate is marked "skipped" and the dialog says so. Sample prompts and tester replies are otherwise stored in `candidates/<id>/` until the candidate closes, then deleted by cleanup (hashes stay). A candidate in `needs-revision` is still open, so its samples and evidence stay until it is rejected.

**Updating lint's pinned field lists.** `reusectl_core/lint.py` pins the documented skill and agent frontmatter keys, enums and limits, with the source pages (the Claude Code skills and sub-agents frontmatter references) and fetch date (`DOCS_DATE`) in its header. To update: fetch both pages, diff the key lists, enums (`effort`, `color`, `model`) and limits against the constants, edit them, bump `LINT_VERSION` and `DOCS_DATE`, add a test for each added or removed key, and run the suite. Lint hashes recorded on open candidates will no longer match after a change; re-propose those.

**Manual cross-check.** `claude plugin validate` (Claude Code 2.1.233 or later) can validate a skill or agent folder. Use it as a second opinion; it is not part of BuildMe's gate.

**Documentation uncertainties.**
- The YAML subset Claude Code accepts is not documented. BuildMe enforces its own strict subset (single-line `key: value`, quoted or inline-list values), so a file can pass lint and still be read differently by Claude Code, or the reverse.
- Claude Code ignores unknown frontmatter keys; BuildMe treats them as errors because BuildMe authors these files.
- Whether `Bash(cmd *)` patterns work in an agent's `tools` list is undocumented. BuildMe-authored agents use plain tool names, and patterns are allowed only when the rationale names them.
- The real auto-invocation prompt (how Claude chooses a skill) is undocumented, so the trigger check is an approximation.

## Review a candidate

Automatic. After Claude proposes a candidate, it launches the `reuse-reviewer` subagent in the same session, on the most capable model family available (never below Sonnet or the author's own tier; one tier down is tried if the top model is unavailable) with the prompt `Review candidate <id>.`. The reviewer also reads the pre-review evidence. The reviewer writes a verdict. It is advice only. You do not need to do anything. If the reviewer could only be the same capability tier as the author, the approve dialog and `status` say so ("same capability tier as the author; no stronger model was used"). If a review is refused because the reviewer's model family is unknown, add it to `model_ranking` in `~/.claude-reuse/config.json`.

The reviewer's `review` command needs a fresh guard attestation, which expires after 60 seconds and works once. If it reports an expired attestation, ask Claude to run the review again. On Windows, reviewer paths should be in single quotes, with forward slashes, or relative to the current folder. An unquoted `C:\dir\file.md` is read differently by the guard and is denied.

If the review is refused with "needs Claude Code 2.1.345 or later", update Claude Code. If it is refused because the agent file is shadowed or changed, remove the project-level `.claude/agents/reuse-reviewer.md` or rerun `python install.py`.

## Approve and activate

In the session, say `approve <id>`. Claude Code shows a confirmation dialog with the asset, target, file count, hash prefix, verdict, reviewer model and agent id, and creator. Read it, then click Allow. Approval installs the asset immediately and cleans up the draft files. BuildMe then prints how the new asset loads (below).

### After approval: when does the new asset load?
BuildMe does not reload the window or restart the session, and neither the terminal CLI nor VS Code offers a documented way to do that. It isn't needed for most assets (per the Claude Code docs; confirm in the live test):
- **Skill / agent:** picked up in the running session. If it isn't listed or found, run `/reload-skills` (skills) or restart Claude Code. A first install that creates the `skills` or `agents` folder needs a restart.
- **Rule:** loaded at launch; applies from your next session.
- **Script:** never runs automatically; run it explicitly.
- Available is not the same as invoked: Claude uses a skill or agent on its own only when a request matches its description. Name it explicitly to be sure.

Terminal equivalent:

```bash
reusectl status
reusectl approve <id> --by "<your name>"   # shows the same details; type the id to confirm
```

`--by` is optional and defaults to your OS user. If the install fails after approval, the state stays `approved` and the error says so. Run `reusectl promote <id>` to retry. `promote` is otherwise not needed.

Installation refuses: unreviewed candidates, changed payloads, targets outside the allowlist, protected names, and existing targets.

## Say no

In the session: `reject <id> <reason>`, then click Allow. Terminal:

```bash
reusectl reject <id> "<reason>"       # 14-day cooldown for that task family
```

The draft files are removed. The record and audit trail stay.

## Undo

In the session: `rollback <id>`, then click Allow. Terminal:

```bash
reusectl rollback <id>                # refused if you edited the installed file since
```

## When the dialog does not appear

The in-session path works only in the default permission mode. In auto, bypass, accept-edits, dontAsk and plan modes the guard denies approve, reject and rollback and tells you the exact command. Run that command in your own terminal, or switch to default mode and ask again. If you decline a dialog, an unused attestation for that exact command stays valid for 15 minutes, single use.

## Check the audit log

```bash
reusectl verify-audit
```

The log is hash-chained for change detection. It is not tamper-proof against a process running as you. Session approvals are logged with `via=session`.

## Known limits

- **Linked asset folders are refused.** If `~/.claude/skills`, `~/.claude/agents`, `~/.claude/rules` or a workspace `.claude/...` folder is a symlink or junction (for example from a dotfile manager), installs and proposals are refused, because a link could redirect an install anywhere. Link individual skill folders inside a real `skills` folder instead.
- **Developing BuildMe with Claude Code:** the guard denies shell commands that mention `reusectl` or the state folder, including `grep`, `pytest` runs and commit messages. Run those in your own terminal, or install BuildMe only on machines where you do not develop it.
- Candidates that are rejected stay under `~/.claude-reuse/candidates/<id>` with status `rejected` (record only; the payload is removed).
- **One session at a time.** A fresh 15 minute attestation held by one session makes the guard deny the same approve, reject or rollback from another session until it expires; the terminal still works.
- **Upgrading to v1.3:** rerun `python install.py` (installs `reuse-tester`, records its hash, updates allow rules). Candidates created before v1.3 are reviewed and approved as before and show "no pre-review checks (pre-v1.3)". If a tester launch is denied for the agent file, remove a project-level `.claude/agents/reuse-tester.md` or rerun the installer.
- **Upgrading from v1.0:** rerun `python install.py`. It adds the allow rules and the `Agent|Task` matcher, and removes the old `Agent(reuse-reviewer)` deny only if v1.0 wrote it.

## Allowed targets

Global: `~/.claude/{skills,agents,rules}`. Workspace: `.claude/{skills,agents,rules}` and `scripts/reuse`.
