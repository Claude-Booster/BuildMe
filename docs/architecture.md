# Architecture

BuildMe is a launcher (`reusectl.py`) plus a stdlib-only package (`reusectl_core/`), installed to `~/.claude-reuse/bin/`. State lives in `~/.claude-reuse`, outside every folder Claude Code discovers. Requires Claude Code 2.1.345 or later.

![Lifecycle](img/lifecycle.svg)

## Hooks

| Hook | Command | Job |
|---|---|---|
| SessionStart, PostModelSwitch | `session` | Record session id, model, agent type, and whether the session is nested |
| UserPromptSubmit | `capture` | Hash the prompt into a cluster and mark it pending (subagent turns are ignored) |
| Stop | `stop` | Count a finished occurrence; on the third, add a REUSE THRESHOLD note |
| PreToolUse (Bash, PowerShell, file tools, `Agent`, `Task`) | `guard` | Deny or ask for risky tool calls; stamp the caller onto allowed `propose` and `review` calls; gate the reviewer launch; handle approve, reject and rollback |

`capture`, `stop` and `session` never fail a turn. `guard` fails closed when the input mentions governance paths, and when `permission_mode` is missing for approve, reject or rollback.

## State

`state/candidates.json` is the only authority for a candidate's status, target and hashes (manifest, payload, review). `manifest.json` is informational. Approve and promote recompute every hash and refuse on a mismatch. Installation uses a staged copy, never a path the model can edit.

## Reviewer (in the same session)

After `propose`, the `reuse-candidate` skill launches `Agent(subagent_type="reuse-reviewer")` with exactly the prompt `Review candidate <id>.`. The guard denies any other prompt for that agent type, and denies a per-call `model` argument that is not a ranked family at or above the floor (Sonnet) and the author's own tier. The agent file pins no model: the skill passes an explicit `model` argument set to the most capable family in the ranking (`reusectl_core/models.py`; default order fable, opus, sonnet, haiku; optional override `model_ranking` in `~/.claude-reuse/config.json`), and retries one tier down if that model is unavailable, never below Sonnet or the author's own tier. BuildMe cannot query which models a plan offers, so availability is found by trying.

`review` only succeeds when a fresh, single-use attestation, stamped by the guard from the hook input, shows:

- `agent_type == "reuse-reviewer"` and a non-empty `agent_id` that differs from the creator's;
- a runtime `model` that is ranked, at least Sonnet and at least as capable as the author's model (read from the hook input, never from the sessions table; a missing model means "needs Claude Code 2.1.345 or later");
- the same command hash and verdict hash, within 60 seconds, used once.

Attestations are owned by the pair `(session_id, agent_id)`, so nothing depends on whether a subagent shares the parent's session id. `review` is also refused if a project-level `.claude/agents/reuse-reviewer.md` shadows the installed agent, or if the installed agent file no longer matches the hash recorded at install (`installinfo.reviewer_agent_ok`).

A same-tier review (reviewer and author on the same capability tier) is allowed but flagged "same capability tier as the author; no stronger model was used" in the approve and reject dialogs and in `status`. A model family that is not in the ranking is refused until it is added to `model_ranking`.

## Approve, reject and rollback

`approve <id>`, `reject <id> "<reason>"` and `rollback <id>` can run from the session or a terminal.

- **In session.** The guard stamps an attestation (single use, bound to the exact command) and returns an `ask` decision only when `permission_mode` is `default`. The dialog reason names the asset, type, target, file count, payload hash prefix, reviewer verdict, model and agent id, and creator. In any other mode the guard denies and prints the terminal command. Attestations for these three commands live for 15 minutes; `propose` and `review` stay at 60 seconds. `lifecycle` accepts a valid attestation in place of the terminal check and typed confirmation, records the approver as `<name> (os_user=<user>, via=session)`, and re-runs every hash and state check.
- **Terminal.** The interactive path is unchanged.
- **Approve is one step.** It re-verifies hashes, records the approval and installs the asset under one lock. If the install fails, the state stays `approved` and `promote <id>` retries (it adopts an existing target whose hash equals the payload hash). After a successful install, `approve` and `promote` print a type-specific load hint (v1.2); BuildMe itself reloads nothing.
- **Cleanup.** After a successful install or a reject, the payload, staged copy and review temp file are deleted. Only paths recorded at propose are deleted, only inside `REUSE_HOME/tmp`, never through symlinks or junctions. A failed delete is a warning. Manifest, review, hashes, record and audit entries remain. `needs-revision` payloads are kept until a later approve or reject.

## Status machine

![States](img/states.svg)

Clusters move `counting`, `signaled`, `candidate`, `done`. A decline, reject or rollback sends a cluster back to `counting` with a 14-day cooldown. A signal that is not acted on expires after 7 days.
