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

## Pre-review checks (v1.3)

Flow for a skill or agent candidate: `propose` (lint hard gate, samples verified) -> trigger runs -> dry runs -> evidence recorded -> reviewer (sees everything) -> human approval. Rules and scripts get lint only. Spec: `docs/superpowers/specs/2026-12-26-buildme-v1.3-pre-review-checks.md` (section 13 prevails).

- **`reusectl_core/lint.py`.** Stdlib-only strict parser for a small YAML subset, plus rules against field lists pinned in the file (source and fetch date recorded there). Errors refuse the proposal and nothing is staged; warnings are recorded. It also applies BuildMe policy: unknown keys, hooks, MCP servers, permission modes and broad or interpreter-style tool grants are errors, and an agent must declare `tools`. Output is `candidates/<id>/lint.json`, with `lint_hash` in the record.
- **Samples.** `propose --samples <file>` (the file must be a regular file inside `REUSE_HOME/tmp`) takes 2-3 positive and 1-2 negative prompts. Each positive must have a usable token signature and be similar to the cluster's stored signature, so samples cannot drift far from the repeated task. They are stored in `candidates/<id>/samples.json` (outside `manifest.json`, so manifest and rollback hashes are unaffected), with `samples_hash` in the record.
- **`reuse-tester` agent.** `tools: Glob` only (an empty tool list can fail to launch), no model pin, and an instruction to treat the prompt's DATA blocks as untrusted and never use tools. The installer records its hash (`tester_agent_sha256`); a shadowing project-level file or a changed file fails `installinfo.tester_agent_ok`.
- **Tickets and the launch gate.** BuildMe, not the session, builds each tester prompt. `reusectl trial-input <id> trigger|dryrun <n>` prints the prompt and writes a single-use ticket under `attest/` (id, kind, n, run, prompt hash, frozen inventory, timestamp). At the `Agent` launch of `reuse-tester` the guard hashes the normalised prompt and consumes a fresh matching ticket; no match, a `model` argument or a bad agent file is denied. No third ticket is minted for the same sample and payload hash, so each sample has at most 2 runs. Any tool call from the tester is denied where the hook matcher sees it; the `tools` allowlist covers the rest.
- **`reusectl_core/evidence.py`.** `reusectl evidence <id> <kind> <n> <file>` records the reply (up to 8 KiB, sha256, parsed `selected`/`pass` for trigger runs) against a consumed ticket that has no evidence yet. Only the creating session can record, and only while the candidate is `inactive`. All runs are kept and shown; a sample passes only if every run passed.
- **Schema 2 record and `evidence_hash`.** Records created by v1.3 carry `"schema": 2`; older records are handled exactly as before. `evidence_hash` covers the lint hash, `samples_hash` and all evidence files. It is computed and frozen at `review`, copied into the review and the approval, and re-checked by the integrity check at approve and install.
- **Review rules.** `review` requires every positive and negative sample to have at least one trigger run and every positive at least one dry run. It need not pass, but each failed run's token `trigger-<n>-<run>` must appear in `blocking` or `non_blocking`, and an approve-for-human verdict is refused when no positive was selected in any trigger run. `evidence-show <id>` prints the evidence for the reviewer.
- **Cleanup.** Deletes `samples.json`, `evidence/` and `tmp/evidence-<id>-*`; the hashes stay in the record.
- **Opt-out.** `pre_review_checks: false` in config skips samples, trigger check and dry run (lint stays); the record says `checks: "skipped"` and the dialog shows it.

Evidence is session-reported and advisory. BuildMe does not capture the tester's output itself (no `SubagentStop` hook), so the ticket gate proves a launch happened with the right prompt, not that the recorded text is the reply.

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

- **In session.** The guard stamps an attestation (single use, bound to the exact command) and returns an `ask` decision only when `permission_mode` is `default`. The dialog reason names the asset, type, target, file count, payload hash prefix, reviewer verdict, model and agent id, and creator, plus (v1.3) a pre-review summary: lint warning count, trigger result ("n/n positives selected, m negatives clean, SIMULATED, reported by the launching session"), whether a dry run exists, or "pre-review checks skipped (privacy setting)" / "no pre-review checks (pre-v1.3)". In any other mode the guard denies and prints the terminal command. Attestations for these three commands live for 15 minutes; `propose` and `review` stay at 60 seconds. `lifecycle` accepts a valid attestation in place of the terminal check and typed confirmation, records the approver as `<name> (os_user=<user>, via=session)`, and re-runs every hash and state check.
- **Terminal.** The interactive path is unchanged.
- **Approve is one step.** It re-verifies hashes, records the approval and installs the asset under one lock. If the install fails, the state stays `approved` and `promote <id>` retries (it adopts an existing target whose hash equals the payload hash). After a successful install, `approve` and `promote` print a type-specific load hint (v1.2); BuildMe itself reloads nothing.
- **Cleanup.** After a successful install or a reject, the payload, staged copy and review temp file are deleted. Only paths recorded at propose are deleted, only inside `REUSE_HOME/tmp`, never through symlinks or junctions. A failed delete is a warning. Manifest, review, hashes, record and audit entries remain. `needs-revision` payloads are kept until a later approve or reject.

## Status machine

![States](img/states.svg)

Clusters move `counting`, `signaled`, `candidate`, `done`. A decline, reject or rollback sends a cluster back to `counting` with a 14-day cooldown. A signal that is not acted on expires after 7 days.
