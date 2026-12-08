# Threat model

## What BuildMe defends against

An over-eager or prompt-injected Claude Code model, working through Claude Code tools as your OS user, that tries to:

- write a skill, agent or rule straight into `~/.claude` or `<project>/.claude`;
- edit BuildMe state, candidates, the audit log or its own code;
- approve, promote or roll back its own proposal;
- review its own candidate;
- swap a candidate's payload after it was reviewed.

## How

- A guard hook allows only exact `reusectl` commands, denies writes under `~/.claude-reuse` (except `tmp/`), and asks you before anything touches your asset folders.
- Candidate status lives in one state file, bound to content hashes recomputed at review, approve and promote.
- Review needs a recorded, single-use attestation from a different session running the reviewer agent.
- Approve, promote, rollback and reject need an interactive terminal.
- A review from a nested `claude -p` session is refused, and `Agent(reuse-reviewer)` is denied in permissions.

## What it does not defend against

BuildMe is a tripwire and a human checkpoint, not a sandbox.

- **Script indirection.** A model that writes a script into `tmp/` and runs it can do what you can do. The guard sees the literal command, not what the script does.
- **Forged terminals.** A pseudo-terminal passes the interactive check. That check is a speed bump, which is why `approve` shows you the creator and reviewer sessions, models and times, so you can verify independence yourself.
- **Hostile local processes** running as your user.
- **Hash privacy.** Token hashes use a salt stored on the same disk, so they are pseudonymous, not private.

- **Runtime-computed paths and hard links.** Commands that build a path at run time (`find ... -exec`, `Join-Path`), names assembled from variables, and hard links are not seen by the guard.
- **Guard failure on older Claude Code.** The installer sets `"onFailure": "block"` on the guard hook, so a guard that crashes, times out or prints invalid output blocks the tool call. That field needs Claude Code v2.1.295 or later. On older versions a timed-out guard does not block the call. How those versions treat the unknown field is unverified.

## Optional hardening

On macOS and Linux, enable the Claude Code sandbox with `denyWrite` for `~/.claude-reuse` and your asset folders. This closes script indirection. Sandbox availability on native Windows has not been verified.
