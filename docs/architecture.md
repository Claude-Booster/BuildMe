# Architecture

BuildMe is a launcher (`reusectl.py`) plus a stdlib-only package (`reusectl_core/`), installed to `~/.claude-reuse/bin/`. State lives in `~/.claude-reuse`, outside every folder Claude Code discovers.

![Lifecycle](img/lifecycle.svg)

## Hooks

| Hook | Command | Job |
|---|---|---|
| SessionStart, PostModelSwitch | `session` | Record session id, model, agent type, and whether the session is nested |
| UserPromptSubmit | `capture` | Hash the prompt into a cluster and mark it pending |
| Stop | `stop` | Count a finished occurrence; on the third, add a REUSE THRESHOLD note |
| PreToolUse | `guard` | Deny or ask for risky tool calls; stamp the session onto allowed `propose` and `review` calls |

`capture`, `stop` and `session` never fail a turn. `guard` fails closed when the input mentions governance paths.

## State

`state/candidates.json` is the only authority for a candidate's status, target and hashes (manifest, payload, review). `manifest.json` is informational. Approve and promote recompute every hash and refuse on a mismatch. Promotion installs from a staged copy, never from a path the model can edit.

## Independence

`review` only succeeds when a fresh, single-use attestation shows a different session from the creator, running as the `reuse-reviewer` agent, not as a subagent and not from a nested `claude -p` call. The model name comes from the recorded session, not from the reviewer.

## Status machine

![States](img/states.svg)

Clusters move `counting`, `signaled`, `candidate`, `done`. A decline, reject or rollback sends a cluster back to `counting` with a 14-day cooldown. A signal that is not acted on expires after 7 days.
