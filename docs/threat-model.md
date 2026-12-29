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
- Candidate status lives in one state file, bound to content hashes recomputed at review, approve and install.
- Review needs a recorded, single-use attestation, stamped by the guard, from the `reuse-reviewer` subagent (non-empty `agent_id`, different from the creator's) whose runtime model is ranked, at least Sonnet and at least as capable as the author's.
- The reviewer launch is gated: the guard denies a `reuse-reviewer` launch unless the prompt is exactly `Review candidate <id>.` and any per-call model argument is a ranked family at or above the floor (Sonnet) and the author's tier.
- Approve, reject and rollback need a human decision: a Claude Code confirmation dialog (default permission mode only) or an interactive terminal. The installer never writes allow rules for `approve`, `reject`, `rollback` or `promote`, so the dialog cannot be skipped by a rule, and a test asserts this.
- A headless `claude --agent reuse-reviewer` launched from a shell is still denied (tripwire).

## Changes in v1.1

**Weaker: the reviewer shares the session.** The reviewer is a subagent of the creator's session, and the creator writes its launch prompt, so the creator could try to steer it. Mitigations: the launch prompt is fixed and enforced by the guard (the id only, no summary or suggested verdict); the agent file tells the reviewer to ignore verdict hints and judge only the staged files and the hash; the guard stamps the reviewer's identity and runtime model, so a less capable, unranked or non-reviewer caller is refused; a project-level or modified reviewer agent file is refused; the review is hash-bound and single use; and you see the verdict, reviewer model and agent id before confirming. The creator main session still cannot run or write a review (it has no `agent_id`).

**Residual risk: messages to a running reviewer.** The creating session can send a message to a running reviewer subagent. The reviewer is told to ignore any message after its launch prompt, but that is an instruction, not a technical control, and the guard does not gate that channel. So the fixed launch prompt is not a complete independence control. You see the verdict, the reviewer identity and the model before you decide, so check them.

**Weaker: capability limits.** BuildMe cannot query which models a plan offers, so the skill finds the most capable available model by trying and retrying one tier down. If only the author's own tier works, the review is allowed but weaker: it is flagged ("same capability tier as the author; no stronger model was used") and shown to you in the approve and reject dialogs and in `status`, so the human decides knowing that. A future model family that is not in the ranking is refused until you add it to `model_ranking` in `~/.claude-reuse/config.json`. The ranking is read from your own config, which the guard protects like other BuildMe state. A `model_ranking` override can move a family above the floor, so the file is user-owned and guard-protected and you should change it only on purpose.

**Click-through.** In-session approval relies on you reading the dialog. A person can click Allow without reading, and the model chooses when to ask. Mitigations: the dialog states asset, target, hash prefix, verdict, reviewer and creator; it appears only in default permission mode (other modes are denied with a terminal instruction); attestations are single use, time-boxed and bound to the exact command; every hash and state check is re-run at execution.

**Declined dialogs.** If you decline a dialog, the attestation the guard already stamped stays valid for 15 minutes for that exact command only, and is single use. It cannot be used for another id or another command, and `lifecycle` re-checks the state when it runs. The 15 minute window exists because reading a dialog can take minutes; `propose` and `review` stay at 60 seconds.

**Rollback risk.** A model could ask to roll back a guardrail rule. The dialog names the asset and target, and rollback only removes; it refuses if you modified the installed file.

**Allow rules and why they are safe.** The installer adds allow rules (Bash and PowerShell forms, plus Read of candidates and tmp and Write of tmp) only for `propose`, `review`, `hash`, `status`, `inventory` and `decline`. `propose` and `review` are gated by guard-written attestations that `lifecycle` re-checks even if the guard is absent; the rest are read-only or only set a cooldown. Rules are best effort on Windows, because backslash handling in Bash specifiers is not documented. No rule exists for approve, reject, rollback or promote, and no Edit or Write rule exists for `~/.claude` or the asset folders: the guard's "ask" on writes to active asset directories remains the control.

**Unchanged.** The model cannot approve, promote or write state on its own; every transition is hash-verified; the guard fails closed.

## Changes in v1.3: pre-review checks

**Evidence is advice.** The trigger check and dry run are a model reading text in a `reuse-tester` subagent, not the real skill selector or the real asset, and the launching session reports the results. BuildMe does not capture the tester's output itself (no `SubagentStop` capture), so a creating session that wanted to could record text that is not the tester's reply. Tickets prove a launch with BuildMe's exact prompt happened, not what it returned. The evidence is hash-bound and shown to the reviewer and in the dialog, but it is not an attested control.

**Cherry-picking.** The creator could re-run until a sample passes. Tickets limit this to 2 launches per sample and payload hash, enforced by BuildMe, and all runs are kept and shown; a sample passes only if every run passed. Residual: the creator chooses which samples to submit.

**Flattering negatives and paraphrased positives.** The creator writes the samples. Easy negatives make the trigger check look clean. Positives are bounded by a similarity check against the stored cluster signature, which stops unrelated prompts but allows paraphrase within the threshold. The reviewer is told to judge sample quality, and the dialog shows a sample count and the first 80 characters of each, which is not a guarantee of representativeness.

**Injection through a sample prompt.** A sample could contain text telling the tester to answer a fixed JSON. Prompts are built by BuildMe with the sample inside delimited DATA blocks, and the tester is told to treat them as untrusted, but that is an instruction to a model, so the risk is residual. The tester has `tools: Glob` only, and the prompt forbids tool use; the guard denies any tester tool call its matcher sees, and the allowlist covers the rest.

**Messages to a running tester.** As with the reviewer, the creating session can message a running tester. The tester is told to ignore later messages; that is not a technical control.

**Privacy reversal.** v1.0 stored only salted token hashes. v1.3 stores sample prompts and tester replies in `candidates/<id>/samples.json` and `evidence/` (and `tmp/evidence-<id>-*`) until the candidate closes; cleanup deletes them and keeps hashes. The dialog shows a sample count and the start of each sample. If your prompts are sensitive, set `pre_review_checks` to `false`. Samples are written by Claude, but they paraphrase or copy your prompts and can contain what you typed.

**Lint is the only hard gate.** Static validation is deterministic and refuses unsafe frontmatter (hooks, MCP servers, permission modes, broad tool grants, unknown keys), but it checks fields, not behaviour, and its parser is stricter than, and possibly different from, Claude Code's undocumented one. The command check is a best-effort deny-list of interpreters and wrappers, so it cannot be exhaustive. Accepted residual risks: commands that run code through their own arguments (`find -exec`, `git -c core.pager=...`, `npm exec`, `make`, `uv run`, `pnpm dlx`, `yarn dlx`, `poetry run`, and other project or package runners such as `npm run`, `cargo run`, `go run`, `bundle exec`, `pipx run`, `conda run`, `nix run`, `docker run`, `kubectl exec`), and a rooted absolute path to an executable (`/opt/x`, `C:\\tools\\x.exe`), which cannot be told apart from a normal tool by name. The check does refuse relative and home paths and script files (`./x`, `~/x`, `x.ps1`, `x.py`), wildcard or shell-expansion characters in the command name, redirection, newlines, Unicode line breaks and ASCII or curly quote splicing. The human reviewer and the approval dialog are the backstop. Everything else in this section is advisory.

## Version requirements

- Claude Code 2.1.295 or later for `"onFailure": "block"` on the guard hook. On older versions a guard that times out does not block the call; how they treat the unknown field is unverified.
- Claude Code 2.1.345 or later for the hook input `model` field inside a subagent. If `agent_id` or `model` is absent, reviews are refused, not trusted. The installer warns when `claude --version` is older than 2.1.345.
- It is not documented whether a subagent shares the parent's `session_id`, so ownership uses `(session_id, agent_id)` and nothing depends on either answer.

## What it does not defend against

BuildMe is a tripwire and a human checkpoint, not a sandbox.

- **Script indirection.** A model that writes a script into `tmp/` and runs it can do what you can do. The guard sees the literal command, not what the script does.
- **Forged terminals.** A pseudo-terminal passes the interactive check. That check is a speed bump, which is why approval shows you the creator and reviewer identities, models and times, so you can verify independence yourself.
- **Hostile local processes** running as your user.
- **Hash privacy.** Token hashes use a salt stored on the same disk, so they are pseudonymous, not private.
- **Runtime-computed paths and hard links.** Commands that build a path at run time (`find ... -exec`, `Join-Path`), names assembled from variables, and hard links are not seen by the guard.
- **Cloud and remote sessions** where the local hooks and state do not run.

## Optional hardening

On macOS and Linux, enable the Claude Code sandbox with `denyWrite` for `~/.claude-reuse` and your asset folders. This closes script indirection. Sandbox availability on native Windows has not been verified.
