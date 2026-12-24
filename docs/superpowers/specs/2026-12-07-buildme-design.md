> Amended by 2026-12-24-buildme-v1.1-in-session-review.md (v1.1): reviewer, approve/promote, cleanup and in-session confirmation changed. Item 13 of the v1.1 addendum replaced the Opus requirement with a capability ranking.

# BuildMe — Design (v1)

Status: APPROVED by owner 2026-12-07 (Opus builder check applied); implemented in v1. Supersedes `Claude_Code_Reuse_Governance_TechSpec.md` v1.0 where they differ (that file stays as the initial document).
Owner decisions: approach A (guard allowlist + hook-recorded attestation), writes to active asset dirs = **ask**, public repo under github.com/Claude-Booster.

## 1. Intent
Claude Code repeats work. BuildMe notices when a materially similar task has been completed 3 times, lets Claude *propose* a reusable asset (skill, subagent, rule, script) as an **inactive candidate**, has a separate reviewer session assess it, and activates it only on explicit human command. Goal: reuse without silent self-modification of the user's Claude setup.

## 2. Goals / non-goals / anti-goals
Goals: cross-session counting; inactive staging; independent review; human-only activation; rollback; full audit trail; works on Windows, macOS, Linux; installable in one command; public, documented, tested.
Non-goals (v1): Copilot platform, `combo` multi-asset candidates, two-approver mode, remote/cloud sessions, semantic (embedding) similarity.
Anti-goals: any path where the model activates an asset by itself; storing raw prompts; shadowing or superseding an existing asset; a design that needs the model to install its own guard hooks.

## 3. Threat model (stated in docs/threat-model.md)
Protects against an over-eager or prompt-injected model acting as the same OS user through Claude Code tools. It is a tripwire plus human checkpoint, **not** a sandbox against a hostile local process. The TTY check is a speed bump only; the real gates are the guard allowlist, the native permission prompt, and hash binding. Optional hardening documented: Claude Code sandbox `denyWrite` on macOS/Linux.

## 4. Approaches considered
- **A (chosen):** guard hook allows only exact `reusectl` commands, asks before writes to asset dirs; a SessionStart hook records `session_id → {model, agent_type}`; the guard stamps the session onto allowed `propose`/`review` calls via a per-id attestation file consumed by `reusectl`; `state/candidates.json` is the sole authority, bound by hashes.
- B: A plus command rewriting with HMAC single-use tokens, sandbox required. ~30% more code, Windows sandbox unverified.
- C: bug-fix the original spec only. Rule 1 stays bypassable.
Reason for A: closes the direct bypass paths at lowest complexity. Residual (stated, not closed): script indirection (model writes `tmp/x.py` then runs it) and pty forgery; only an OS sandbox (`denyWrite`, macOS/Linux) closes them. `approve` shows independence evidence so the human is the final cross-check.

## 5. Architecture
Repo layout:
```
reusectl.py            thin launcher; logic in package reusectl_core/ (stdlib only, >=3.10)
install.py             --dry-run | --uninstall; idempotent; backs up settings.json; writes exec-form absolute hooks
assets/claude-md-block.md, assets/skills/reuse-candidate/SKILL.md, assets/agents/reuse-reviewer.md
tests/                 pytest suite + fixtures
docs/                  architecture.md threat-model.md runbook.md img/*.svg
.github/workflows/ci.yml   ruff + pytest on {ubuntu,macos,windows} x {3.10,3.13} + installer dry-run/install/uninstall
README.md LICENSE(MIT) SECURITY.md
```
State home: `Path.home()/".claude-reuse"` (`REUSE_HOME` env honored only as a test override, passed through `expanduser`). `install.py` copies `reusectl.py` to `~/.claude-reuse/bin/` and hooks point there (so it falls under the REUSE_HOME deny rule). No `env` block in settings.json. No `REUSE_PLATFORM`.

Hooks (installed by `install.py`, exec form `command=<sys.executable>`, `args=[<abs reusectl.py>, <sub>]`):
`SessionStart→session`, `UserPromptSubmit→capture`, `Stop→stop`, `PreToolUse(Edit|Write|MultiEdit|NotebookEdit|Bash|PowerShell)→guard`. All stdin/stdout UTF-8. `capture`/`stop`/`session` never raise and always exit 0 (print nothing when no output). `guard` fails closed on internal error when input mentions governance paths.

## 6. Behavior
**Counting.** Cluster by salted-hash token Jaccard >= 0.6. Prompt needs >= 4 distinct content tokens, not start with `/`, not match a follow-up stoplist (continue, yes, ok, go, ahead, proceed, retry, again, thanks), not mention governance names. Unicode-aware tokenizer. Empty `session_id`/`prompt` → no-op. One occurrence = captured prompt + completed Stop (`stop_hook_active` ignored). Events capped at 50/cluster; clusters idle 90 days pruned. Threshold 3, max open signals 3, cooldown 14 days. At threshold, Stop emits `hookSpecificOutput.additionalContext` carrying "REUSE THRESHOLD …" (non-error feedback). CLAUDE.md block no longer asks Claude to self-count (hook is the single signal).

**State machine (explicit transition table in code):**
`inactive →review→ reviewed | needs-revision | rejected`; `reviewed →approve→ approved`; `approved →promote→ promoted`; `promoted →rollback→ rolled-back` (refused if target hash != promoted hash); `reject` allowed from inactive/needs-revision/reviewed. Cluster states: `counting → signaled → candidate → done` (after promote) or back to `counting` + cooldown (after decline/reject/rollback). `signaled` auto-expires after 7 days. New command `decline <cluster> <reason>` (model-allowed) records "no asset needed".

**Authority & integrity.** `state/candidates.json` holds status, resolved target, scope, workspace, and three hashes (`manifest_hash`, `payload_hash`, `review_hash`), recomputed at review/approve/promote. `manifest.json` is informational. Payload dir = exactly the target's contents; manifest lives outside it. `allow_overwrite` removed. Hash = sha256 over `len|posix-relpath|len|bytes`, symlinks rejected, computed on a staged copy that is also what gets installed (`staging/<id>`, never inside `~/.claude`).

**Targets.** Allowlisted: global `~/.claude/{skills,agents,rules}`, workspace `.claude/{skills,agents,rules}`, `scripts/reuse`. Target's parent must be an allowlisted dir (never the dir itself). Workspace must equal a cwd observed in the cluster's events. Name collision (case-insensitive) in *any* scope or installed plugin is refused at propose and at promote.

**Independence.** `session` hook records `{session_id: model, agent_type, ts}`. On an allowed `propose`/`review` Bash command the guard writes `state/attest/<key>.json` with `session_id`, `agent_type`, `agent_id`, `command_sha`, `ts` (60 s TTL). The guard denies a second `propose`/`review` for the same key while a fresh unconsumed attestation from another session exists; `reusectl` consumes it atomically (`os.replace` to `attest/used/`) and checks `command_sha` equals its own argv. `session` hook also runs on `PostModelSwitch` to update the model and records an informational `nested` flag (`CLAUDE_CODE_SESSION_ID` env differs from the hook's session_id). `CLAUDECODE=1` is set for every Claude-spawned process (verified 2026-12-07), so it cannot be a refusal gate; nested self-review via `claude -p` is blocked only by the guard's deny on `claude ... reuse-reviewer` commands (tripwire) and surfaced to the human at `approve`.  `propose` stores creator session from it. `review` requires: attestation present, session != creator, `agent_type == "reuse-reviewer"`, no `agent_id` (not a subagent), model taken from the recorded value (not reviewer-supplied). Missing anything (incl. recorded model) → refuse and tell the human to restart the reviewer. "Most capable model" is recorded and displayed, not enforced. Reviewer launched `claude --agent reuse-reviewer --model <best>`; `Agent(reuse-reviewer)` denied in permissions.

**Guard.** Reads `tool_input` keys directly (`file_path`, `notebook_path`, `command`). Rules in order: **deny** model writes under REUSE_HOME except `tmp/` (`state/attest/` is written only by the guard process; any model Edit/Write/Bash touching it is denied); **ask** for Edit/Write **and Bash/PowerShell commands mentioning** `~/.claude/{skills,agents,rules,commands}`, `<ws>/.claude`, CLAUDE.md or settings.json (owner decision); for Bash/PowerShell deny any command mentioning REUSE_HOME paths or `reusectl` unless it matches the allowlist `re.fullmatch` of the exact quoted absolute `sys.executable` and installed `reusectl.py` path + `(status|inventory|propose|review|decline|hash)( [^;&|`$<>

]*)?`; allowlisted commands return **no decision** (native prompt stays a gate); deny `python -c`/`import reusectl`; deny Bash/PowerShell invoking `claude` with `reuse-reviewer`; multi-line commands denied. Path compare via `os.path.normcase` + `is_relative_to` (handles case, `..`, symlinks via resolve). Output: exit 0 with `hookSpecificOutput{hookEventName,permissionDecision,permissionDecisionReason}`.

**Human commands** (`approve`, `promote`, `rollback`, `reject`): require TTY (documented speed bump), re-verify all hashes, show absolute target + file list + hash, plus creator and reviewer `session_id`, `agent_type`, model, `nested` flag and timestamps, before confirmation, handle EOF. `verify-audit` checks the chain (change detection, not tamper-proof). New `hash <id>` replaces the reviewer's `python -c import`.

**Rejection & verdict integrity.** `reject` keeps the candidate under `candidates/<id>` with status `rejected` (candidates.json is the sole authority; nothing is moved to `rejected/`). The guard records `verdict_sha` (sha256 of the review verdict file bytes) in the attestation; `review()` takes the bytes read once, checks them against it, and binds it into `review_hash`; only a recorded `reuse-reviewer` session may write `tmp/review-*.json`. Target roots must not be links/junctions (realpath(root) == root).

**Concurrency.** OS lock (`fcntl.flock` / `msvcrt.locking`) on `locks/state.lock`; no stale-lock logic. Salt created with `O_CREAT|O_EXCL` under lock. All state, manifest and audit writes under the lock; `os.replace` retries on Windows `PermissionError`. Corrupt `ledger.json` → quarantine and continue.

**Targets detail.** Agent and rule payloads are exactly one `.md` installed as a file. `needs-revision` closes the candidate; a new `propose` for the cluster is then allowed. `reject` also allowed from `approved`. Plugin collision scan covers `~/.claude/plugins/**/{skills,agents,commands}`.

**Skill/agent assets.** Skill `allowed-tools`: Read, Grep, Glob, `Bash(<python> <reusectl> inventory *)`, `propose *`, `status *`, `decline *`, `Write(~/.claude-reuse/tmp/**)`. Defaults (`disable-model-invocation:false`, `user-invocable:true`) omitted. `Bash(cmd *)` syntax, not `:*`. Reviewer agent: `model: inherit`, `effort: max`; tool restrictions are advisory, the guard is the enforcement.

## 7. Testing (full suite, all mock data)
pytest only. Each test: tmp `REUSE_HOME`/`HOME`/`USERPROFILE`. `run_hook(sub, payload)` fixture runs a subprocess with JSON on stdin and asserts exit code, stdout schema, stderr. Fixtures: documented hook payload samples, candidate layouts (valid/symlink/nested), prompt corpus (paraphrases, trivial, Unicode, 1 MB, URL-only). `require_human()` seam monkeypatched; real pty test POSIX-only plus a test proving pty defeats `isatty` (documents the speed bump). Concurrency via multiprocessing Barrier (8 procs) + killed lock holder. Coverage lists = Opus's minimum list (counting, guard per tool incl. Windows case/8.3/`..`/symlink/indirection, propose, review, approve/promote/rollback/reject, infra/installer idempotency + byte-identical uninstall) plus the original 13 acceptance tests, plus: nested-session review refused; attestation race, TTL and replay; Bash write to `~/.claude/skills` → ask; Write to `state/attest/` → deny; multi-line command → deny; missing recorded model → review refused. Target: every state transition and every guard rule has positive and negative tests.

## 8. Docs & README
README: hero animated SVG of the lifecycle (CSS-animated, no JS), state-machine SVG, install in one command, quickstart, threat-model summary, test badge. No GIF in v1. Docs reviewed by Opus.

## 9. Process (owner rules)
Research via context7 when needed; superpowers flow (plan → TDD → review); parallel subagents for independent modules (reusectl core, guard, installer, assets, tests, docs/graphics); Opus approves each of design, plan, code, tests, docs before repo publish; repo `Claude-Booster/BuildMe` public, created via the repo-setup flow (leak scan + commit guard); no hook bypasses.

## 10. Left to the builder
Exact exit codes/messages, module-internal structure, SVG art direction, CI details, argparse layout.

## 11. Calls made by the assistant (owner may override)
Nested headless self-review: blocked as tripwire (CLAUDECODE flag + guard deny), not claimed airtight. Model capability: recorded/shown, not enforced. Writes to installed `~/.claude-reuse/bin/*`: deny; the repo checkout is outside Claude's governed paths. Python >= 3.10; thresholds unchanged + 4-token minimum; 90-day retention; 7-day signal expiry; MIT license; animated SVG only; `combo`/Copilot/two-approver deferred to v2; threat model = tripwire.
