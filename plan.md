Audit & fix this:
# Builder Directive (Opus 5.5)

You are building **Relay**, specified in full below (Revision 9, locked). Work on **exactly one milestone (M0 to M9) per session**. If the user names a milestone, execute that milestone; otherwise read `PROGRESS.md` and execute the next incomplete milestone (if `PROGRESS.md` is missing, you are on **M0**—create it).

Operating rules for every session:
- Read `PROGRESS.md` and the spec sections relevant to your milestone before writing code.
- Write Pydantic models, function signatures, and failing tests first, observe the failure locally, implement until the full check script passes, and **only then** commit. Never commit failing tests or weaken a test to make it pass.
- Run the full check script (`check.ps1` / `check.sh`) before every commit.
- Verify provider API details against official docs before writing M7 adapters; record URLs and dates in `docs/provider-notes.md`. Use SSE streaming for real provider calls to avoid idle-timeout phantom spend. Normalize reported usage to the four disjoint non-negative counts inside each adapter (clamping `input = max(0, prompt_tokens - cached_input - cache_write)` where prompt totals include cached tokens); no other module may read raw provider usage.
- Target Windows 10/11 first while preserving Linux/macOS support. Start every subprocess through `proc.py` (`argv` list, `shell=False`, `shutil.which` with `PATHEXT` for both bare names and relative paths, case-insensitively deduplicated/stripped host venv & provider-key UTF-8 env, `merge_stderr=True` single pipe with replacement decoding for command logs and `merge_stderr=False` concurrently drained pipes + `binary=True` option for machine-parsed `git_ops.py` calls, `hStdInput=NUL` / `stdin=DEVNULL`, Windows suspended `CreateProcessW` via `STARTUPINFOEXW` + `PROC_THREAD_ATTRIBUTE_HANDLE_LIST` whitelisting only stdio handles, `lpApplicationName=None` for executables and resolved `%COMSPEC%` `lpApplicationName` + explicit `/d /s /c ""tool" "arg""` outer quoting with hard rejection of raw newlines and cmd metacharacters for `.bat`/`.cmd` shims, case-insensitively sorted `CREATE_UNICODE_ENVIRONMENT` block, non-inheritable parent read pipe handles, Job Object without `CREATE_BREAKAWAY_FROM_JOB` with `TerminateProcess` cleanup on assignment failure, closing the Job handle immediately on both normal exit and timeout before joining pipe reader threads / POSIX process-group tree kill on exit and timeout). Never use `shlex`, `shell=True`, or command-string parsing.
- Never execute model output as a command and never add a shell tool. Enforce normalized, case-folded (`casefold()`), custom recursive glob-to-regex matched (never Python 3.12 `fnmatch`/`PurePosixPath.match`), symlink/junction-safe (resolving both root and target so Windows 8.3 short paths match, and checking policy against **both** lexical and resolved repo-relative paths), colon/control-char/Windows-device-name-safe path guards across every worker tool, policy check, staging step, and cleanup step.
- `edit_file` rejects `old == ""` and binary/non-UTF-8 files, detects UTF-8 BOM and line endings from raw bytes (majority `\r\n` vs bare `\n`, first-line tie-break, `\n` if none), matches on LF-normalized text (normalizing `\r\n` and bare `\r` to `\n` in file text, `old`, and `new`), and writes back original line endings and BOM. `write_file` refuses binary/non-UTF-8 existing files, auto-creates validated parent directories, LF-normalizes `content` before re-applying an existing UTF-8 file's BOM and line endings, and writes new files as LF without BOM. Test with CRLF, bare CR, BOM, and binary fixtures.
- Manage all worktrees (including integration) strictly through `git_ops.py`: bootstrap once on host `PATH`, sync with `path_prepend` updating its hash only on exit 0, stage builder changes with `git add -A -- . :(exclude,glob,icase)...`, reset worktrees with `git reset --hard` + untracked file/nested-repo removal (`git ls-files --others -z -- . :(exclude,glob,icase)...` without `--exclude-standard`, handling directories/nested `.git` repos and junctions safely) + bottom-up pruning of **all** empty non-excluded directories, sweep only branches matching `^relay/[0-9a-f]{6}/[^/]+-a[0-9]+$` while explicitly excluding `integration_branch`, teardown with Windows `\\?\` extended-length path handling, retries, read-only clearing, prune, and `_trash/` without raising.
- Never land an unverified task merge on `integration_branch`: squash-merge on detached `HEAD` using strictly orchestrator-generated commit messages (never embedding model `finish` summaries), verify post-merge cumulative gates if the tree differs from `GATES_PASSED`, and advance `integration_branch` via atomic `git update-ref` only after gates pass.
- Write every event/ledger record in exact crash-safe order and test every crash window: pre-dispatch `pending` ledger line (with `session_id`) before HTTP call, `git update-ref` before `MERGED`, `MERGED` before `DECISIONS.md`, standing audit test saved before `AUDIT_DONE`, `AUDIT_DONE` before `ATTEMPT_FAILED` (and `TASK_PARKED` when `next_tier` is `null`), `ATTEMPT_DISCARDED` on uncounted discard, amendment commit before `TEST_AMENDED`, `RUN_RESET` before any deletion in `relay reset`, and every step of `promote.json`. Retry atomic `os.replace()` on Windows sharing violations and tolerate a single torn trailing JSONL line on replay.
- Send only provider-valid conversations (no orphan tool results, no empty assistant messages, plain user nudge on non-truncated no-tool-call continuations), enforce per-turn tool-call count and tool-output byte caps (3.5) across all roles, reject terminal tools (`finish`, `submit_verdict`, `write_repo_map`, `write_tasks`) if batched with other tool calls in the same turn, and handle truncated responses before any no-tool-call exit rule.
- Name worktrees, attempt directories, and trailers from `attempt_seq` (never reset) and branches from `run_id` + `attempt_seq`. Drive retries, status, and parking from `cycle_standard`, `cycle_escalated`, `audit_rejections`, and event-recorded `initial_tier` / `next_tier`.
- Use the exact config keys, tool signatures, reason codes, event types, and CLI commands in Sections 3.5, 3.6, and 4.9. Do not invent new ones; if something is missing or contradictory, stop and ask.
- Keep modules small, strictly typed (`mypy --strict`), and purely deterministic in `machine.py`, `guillotine.py`, `ledger.py`, and `scrub.py`.
- End the session by updating `PROGRESS.md` (status, files added, decisions, next step — under 60 lines).

---

# Relay: Context-Guillotine Orchestrator — Spec and Build Plan
Dec 1, 2026 · @Ashton Epler · **Revision 9 (Locked, Build-Ready)**

## 1. Core Architecture & Refinements

Deterministic Python owns control flow, workers are disposable, durable memory lives on disk, and a separate model family audits every diff. Twelve concrete choices make it buildable:

- **The orchestrator writes state; workers never do.** Workers emit structured events through tools; only the Python loop mutates state files under an exclusive repo lock.
- **Discard by deleting the worktree.** Each attempt gets its own git worktree and branch outside the repo; a failed attempt is removed whole, with extended-length path handling and retries for Windows file locks.
- **The guillotine measures the disposable tail.** Frozen prefix and pre-loaded task block are budgeted separately; kill thresholds apply to tail tokens, turn count, repeated/oscillating failure signatures, turns without a successful edit, cost, and wall clock.
- **Log scrubbing and failure lessons are 100% deterministic.** Parsers, deduplication, and head/tail cuts reduce command output without an extra LLM call that could hallucinate a root cause, always preserving the raw log on disk for exact range reads.
- **Auditor rejections require independently verified failing tests.** A blocking finding must cite a spec clause, invariant, or built-in policy rule and supply a standalone failing test. The auditor gets a short, capped loop (with a token-bounded diff) to write, run, and fix it; the orchestrator verifies each blocker in a fresh worktree and environment at the gated commit. Unbacked findings are advisory only. Incomplete audits never waive code into merge.
- **Acceptance tests are protected, verified in-memory, and cumulative.** Architect-written tests sit on protected paths that builder edit tools refuse. Each task's tests live in `.relay/acceptance/` and are read once, hash-verified in memory, and written verbatim into the worktree at `STAGE`. Post-commit gates verify the current task's tests, all previously merged tasks' acceptance/audit tests, and any pre-existing committed acceptance tests from earlier runs so later tasks cannot regress earlier work.
- **Decisions are recorded for later workers.** Builders get a `note_decision` tool; entries land in `DECISIONS.md` as single UTC-dated canonical lines and reach later workers through the prompt.
- **Prefill is optional.** Structure-first output is enforced through tool schemas and the architect pass, using prefill only where an adapter/role reports support.
- **Target files are pre-loaded.** Each task's target files go into the builder's first prompt (outlined when oversized), letting simple tasks finish in two tool calls.
- **Strict append-only tail with prompt caching.** Frozen prefix sits first behind a cache breakpoint; the tail is strictly append-only behind a moving breakpoint and is never rewritten mid-attempt.
- **Every worktree gets its own clean environment.** Bootstrap creates the environment once; sync installs dependencies and reruns when trigger files change; `proc.py` strips host Python/Conda env leaks, whitelists only stdio handles, closes Job Objects on exit/timeout to prevent pipe-EOF hangs, and resolves worktree executables first.
- **No model output is executed as a command; atomic git refs are the crash tiebreaker.** Workers have no shell tool. Relay runs only user-written `argv` arrays from `relay.toml` and `git`. Task merges land on detached `HEAD` with orchestrator-only commit messages and advance `integration_branch` via `git update-ref` only after gates pass, with trailers reconciled against the event log on every resume.

## 2. Locked Decisions

| Area | Decision |
|---|---|
| Worker engine | Raw API calls; orchestrator supplies its own tool layer |
| API access | Native Anthropic adapter plus OpenAI-compatible endpoint (OpenAI, OpenRouter, etc.) using SSE streaming; each role maps to a provider, model, and optional capability overrides in config |
| Builder style | Mini agent loop with a small tool set, target files pre-loaded into the first prompt |
| Builder commands | No `run_command` tool in v1; builders use `run_gates` plus file and search tools |
| Auditor verification | Capped loop (default 6 turns): auditor writes, runs, and fixes repro tests in the worktree before submitting; orchestrator verifies each blocker in a fresh worktree at the gated commit. Unbacked findings are advisory; incomplete audits never merge |
| Autonomy | Human approves spec and task list once, then the run is hands-off; plan is immutable during an unfinished run |
| Target repos | Language-agnostic; repo declares gate commands, single/batch test templates, and worktree bootstrap/sync steps as `argv` arrays |
| Starting point | Greenfield from a brief, and existing repos (with a repo-mapping step) |
| Interface | CLI with a live terminal dashboard |
| Runtime | Windows 10/11 native (and Linux/macOS); isolated git worktree and environment per attempt |
| Failure policy | Fresh-worker retries, then escalate to a stronger model, then park and continue with independent tasks |
| Budget | Crash-durable locally estimated dollar caps per plan, run, task, builder tier, and auditor (append-only `ledger.jsonl` with per-session pre-dispatch reservations) |
| Parallelism | Sequential in v1 behind a `Scheduler` interface ready for parallel workers later |

Working name: **Relay**, command `relay`.

## 3. Spec: Foundations

### 3.1 Purpose & Trust Boundary
Relay is a Python CLI tool that turns a written brief into merged, gated commits by running short-lived model sessions under a deterministic state machine, keeping every model call on a small, clean context during long builds.

**Host trust assumption:** Fixed `argv` arrays from `relay.toml` control which executable Relay launches, preventing shell injection and arbitrary command invocation by models. However, repository code, build scripts, and tests still execute unsandboxed with the host OS user's permissions.

Out of scope for v1: parallel execution, web UI, CLI-agent backends (Claude Code, Codex), local models, container sandboxing, automatic pushes/PRs, arbitrary worker shell commands, mid-run plan edits.

### 3.2 Principles
- Control flow is plain Python. No model decides when to stop, retry, kill, or merge.
- Every model call is stateless and receives only what its role needs.
- All durable knowledge lives under `.relay/` and in git.
- Deterministic gates outrank model opinions. A model verdict counts only when backed by an independently verified command exit code.
- Relay executes only commands the user wrote in `relay.toml` and `git`. Configured test commands substitute only validated paths, directories or stems restricted to `[A-Za-z0-9_./-]`. Relay chooses Git operations and options, passing validated paths, generated refs and orchestrator-formatted commit messages as data.
- Every limit is configurable with sane defaults. Spend caps are never overridden silently during a run.
- A run can be killed at any instant and resumed without corruption. The event log is the record of what happened; `tasks.json` and `current_run.json` are projections of it. Task merges must pass gates before advancing `integration_branch`. A human may override failed gates only for a test amendment with `relay amend-test --force` (4.9). Where the event log and git disagree after a crash, git wins.

### 3.3 Stack and Layout
Python 3.12+, Windows 10/11 native (also Linux and macOS).
Dependencies: `httpx`, `pydantic` v2, `typer`, `rich`, `tomli-w`, `pytest`. Standard library `tomllib` reads TOML; `ctypes` handles Windows suspended process creation (`STARTUPINFOEXW` / `PROC_THREAD_ATTRIBUTE_HANDLE_LIST`) and Job Objects. Git runs through the `git` executable. Every subprocess goes through `proc.py`: an `argv` list, `shell=False`, `argv[0]` resolved with `shutil.which`. No command string is ever parsed or split; `shlex` is never used. Paths use `pathlib`; all glob matching uses an internal glob-to-regex compiler (never Python 3.12 `fnmatch` or `PurePosixPath.match`).

```text
relay/
  cli.py            # typer commands, repo lock, and startup promotion/reset roll-forward hook
  config.py         # relay.toml loading and validation
  state/            # pydantic models, atomic JSON writes, event log, approval record, repo lock
  machine.py        # run-level and task-level state machines
  scheduler.py      # picks next runnable task (sequential impl behind interface)
  proc.py           # argv resolution, clean child env, merged/split pipes, timeouts, suspended Job Object / killpg
  git_ops.py        # worktrees (create, bootstrap, sync, reset, teardown), branches, diffs, detached merge, update-ref, trailers
  providers/        # base.py, anthropic.py, openai_compat.py, fake.py
  roles/            # mapper.py, architect.py, builder.py, auditor.py
  tools/            # worker tool implementations and normalized case-folded path policy + glob compiler
  gates.py          # runs configured gates and single/batch acceptance tests, captures logs
  scrub.py          # deterministic log reduction and failure-signature extractors
  guillotine.py     # kill-condition evaluation
  ledger.py         # append-only ledger.jsonl reservations, token/dollar accounting, cap enforcement
  tui.py            # rich live dashboard
  prompts/          # one template file per role
tests/
```

### 3.4 On-Disk State
Relay reads and writes live state only in `.relay/` at the root of the user's main checkout; it never reads state from a worktree. `.relay/.gitignore` (created by `relay init`) ignores `runs/`, `plan/`, `current_run.json`, and `relay.lock`. Everything else in `.relay/` is meant to be committed by the user; Relay never commits on the user's checked-out branch. Worktrees inherit the committed `.relay/` snapshot from their branch point, which stays inert via the three rules in 4.11.

| Path | Written by | Contents |
|---|---|---|
| `relay.toml` (repo root) | user, `relay init` | Gates, test templates, worktree bootstrap/sync, role-to-model map, caps, policies |
| `.relay/.gitignore` | `relay init` | Ignores `runs/`, `plan/`, `current_run.json`, `relay.lock` |
| `.relay/relay.lock` | mutating CLI commands | OS-level exclusive non-inheritable lock file (`msvcrt.locking` / `fcntl.flock`) serializing all writers |
| `.relay/BRIEF.md` | user | Project brief |
| `.relay/SPEC.md` | architect, user edits | Requirements with numbered clauses (`S-12`) |
| `.relay/INVARIANTS.md` | architect, user edits | Numbered rules that must always hold (`I-3`) |
| `.relay/REPO_MAP.md` | mapper (existing repos only) | Directory purpose, key modules, public interfaces as of planning time |
| `.relay/DECISIONS.md` | orchestrator | One UTC-dated canonical line per decision (4.3) |
| `.relay/tasks.json` | orchestrator only | `schema_version`, `greenfield`, task graph and runtime status |
| `.relay/acceptance/<task_id>/<repo-relative path>` | plan promotion; orchestrator for audit tests; user via `relay amend-test` | Staged acceptance and audit tests under the path they will occupy in the worktree |
| `.relay/approval.json` | `relay approve`, `relay amend-test` | `schema_version`, `plan_hash`, `test_hashes` (`{task_id: {path: sha256}}`), `approved_at` |
| `.relay/plan/` | `relay plan` | Planning `ledger.jsonl`/transcripts; `staging/` holds plan outputs until validation passes; `promote.json` marks an in-progress promotion |
| `.relay/current_run.json` | orchestrator (at run start; deleted on `relay reset`) | `schema_version`, `run_id` (6 hex chars), `base_commit`, `integration_branch`, `plan_hash` |
| `.relay/runs/<run_id>/events.jsonl` | orchestrator | Append-only event log; source of truth for resume, reconciled against git (4.12) |
| `.relay/runs/<run_id>/prefix.json` | orchestrator | `schema_version`, rendered frozen prefix, `config_hash`, `decisions_count` |
| `.relay/runs/<run_id>/ledger.jsonl` | orchestrator | Append-only per-call ledger (`pending` reservation before HTTP dispatch, `settled` actuals when usage is available): `schema_version`, `call_id`, `session_id`, `status`, `reserved_usd`, `input`, `cached_input`, `cache_write`, `output`, `local_input_estimate`, `cost_usd`, `role`, `scope` (`plan`, `build`, or `audit`), `task`, `attempt` |
| `.relay/runs/<run_id>/logs/` | orchestrator | Raw gate, test, bootstrap, and sync output, one file per invocation |
| `.relay/runs/<run_id>/attempts/<task>/<attempt_seq>/` | orchestrator | `transcript.json`, `diff.patch`, `failure_record.json` (on failure), `audit_findings.json` (on audit); every JSON file has a Pydantic schema with `schema_version` |

Worktrees live outside the repo under `worktree.root` (4.11). Non-JSONL state files are written atomically via temp file in the same directory + `os.replace()`, retrying `os.replace()` up to 5 times with exponential backoff (starting at 20 ms) on Windows `PermissionError` (`ERROR_SHARING_VIOLATION`) so concurrent read-only `relay status`/`relay report`/`relay doctor` never crashes a writer. JSONL files (`events.jsonl`, `ledger.jsonl`) are appended and flushed (`flush()` + `os.fsync()`). Readers ignore a single torn final line (incomplete JSON or missing newline) and reject interior corruption. Before any further append to an affected journal, the writer under the repo lock truncates it to the end of the last complete record (byte zero if none) and flushes and `fsync`s it. Mutating recovery records `WARNING(jsonl_trailing_truncation)` after repair. Read-only commands only print a notice.

### 3.5 Task Schema, Path Policy, Reason Codes, Events, and Tools

```json
{
  "id": "T-007",
  "kind": "standard",
  "title": "Add retry with backoff to fetch_puzzle",
  "spec_refs": ["S-12", "I-3"],
  "description": "At most 40 lines. What to change and the observable result.",
  "target_files": ["src/fetch.py", "tests/test_fetch.py"],
  "context_files": ["src/http.py"],
  "acceptance": {
    "test_files": ["tests/acceptance/test_t007.py"]
  },
  "audit_tests": [],
  "depends_on": ["T-003"],
  "status": "pending",
  "park_reason": null,
  "attempt_seq": 0,
  "cycle_standard": 0,
  "cycle_escalated": 0,
  "audit_rejections": 0,
  "added_usd": 0.0,
  "tier": "standard",
  "lessons": []
}
```

- `id` must be a single portable filename component under 3.5 and produce a valid attempt branch under the 3.6 Git ref-format check (`relay/<run_id>/<id>-a<seq>`). `kind` is `standard` or `scaffold`.
- `status` is `pending`, `running`, `auditing`, `merged`, `parked`, or `blocked`. Exact event-to-`status` transition table:
  - Initial / `RUN_STARTED`: `pending`
  - `ATTEMPT_STARTED`: `running`
  - `GATES_PASSED`: `auditing`
  - `AUDIT_DONE`: stays `auditing` (until `MERGED`, `ATTEMPT_FAILED`, or `ATTEMPT_DISCARDED`)
  - `MERGED` / `MERGE_RECOVERED`: `merged`
  - `ATTEMPT_FAILED`: `pending` (immediately followed by `TASK_PARKED` -> `parked` when `next_tier is None`)
  - `ATTEMPT_DISCARDED`: `pending`
  - `TASK_PARKED`: `parked`
  - `TASK_UNPARKED`: `pending`
  - Derived `blocked` (recomputed after every park, unpark, and merge): any task not in `merged`, `parked`, `running`, or `auditing` is `blocked` iff any direct or transitive dependency is `parked`, else `pending`.
- `tier` is `standard` or `escalated`. Default initial tier (at new run or unpark without `--escalated`) is `standard` when `retries.fresh_attempts > 0`, else `escalated`. All tier initialization and transitions are persisted in `events.jsonl` (`initial_tier`, `next_tier`) so replay never depends on later edits to `relay.toml`.
- Attempt counters:
  - `attempt_seq` increments on every attempt start and is never reset. It names the worktree, attempt directory, `Relay-Attempt` trailer, and (with `run_id`) the branch.
  - `cycle_standard` and `cycle_escalated` count failed attempts per tier since the task was last unparked. `relay unpark` resets `cycle_standard`, `cycle_escalated`, `audit_rejections` to `0` and sets `tier` to the recorded `initial_tier`.
- `added_usd` is extra task budget from `relay unpark --add-task-usd`. Effective task cap is `caps.task_usd + added_usd`.
- A task's acceptance run executes `tests.single` on every file in the targeted test set (or `tests.batch` where applicable), continuing past failures so one run reports every failing file (`PRECHECK` is the one exception, stopping at the first failure).
- **Hashes:** The plan fields are `id`, `kind`, `title`, `spec_refs`, `description`, `target_files`, `context_files`, `acceptance.test_files`, and `depends_on`. `plan_hash` hashes `SPEC.md`, `INVARIANTS.md`, and the plan fields of every task. `approval.json`'s `test_hashes[task_id][path]` holds the SHA-256 of each file in `acceptance.test_files` (normalized forward-slash paths). During an unfinished run, an audit test's reference hash is the latest SHA-256 recorded for its path in `events.jsonl` by `AUDIT_DONE` or a later `TEST_AMENDED`. Orchestrator-mutated task fields (`audit_tests`, `status`, `park_reason`, `attempt_seq`, `cycle_standard`, `cycle_escalated`, `audit_rejections`, `added_usd`, `tier`, `lessons`) sit outside `plan_hash`.
- **Clause definition grammar (`SPEC.md`, `INVARIANTS.md`):** A clause ID is defined only by a line matching `^(?:#{1,6}\s+|[-*]\s+)?(?:\*\*)?(S-\d+|I-\d+)\b` (exact ID match, case-sensitive; `S-1` never matches `S-12`). Both plan validation and auditor ref checks resolve against this exact set of defined IDs (plus `POLICY-RUNNER-CONFIG` in the auditor).

**Path normalization, recursive glob matching, and policy (all OSes):**
- Normalize `\` separators to `/`, strip a single leading `./`, and require a non-empty relative path with no leading `/`, no empty segments (`//`), and no `.` or `..` segments.
- Reject any path containing `:` (blocks Windows drive-relative paths like `C:foo.py` and NTFS Alternate Data Streams like `foo.py:evil`), any ASCII control character (`ord(c) < 32`) or DEL (`0x7f`), or any segment that ends with `.` or space, or whose stem (text before the first `.`, case-folded) matches a Windows reserved device name (`con`, `prn`, `aux`, `nul`, `com1`–`com9`, `lpt1`–`lpt9`).
- **Recursive glob matcher:** Compile **all** glob patterns in Relay (`policy.protected_paths`, `policy.runner_config_paths`, `worktree.exclude`, `worktree.resync_on`, and `search(pattern, glob?)`) using an explicit internal glob-to-regex compiler (never Python 3.12 `fnmatch` or `PurePosixPath.match`):
  - Normalize patterns to forward slashes and case-fold both pattern and candidate path.
  - Reject malformed intra-segment `**` (e.g., `foo**bar` where `**` is not a full segment) and unclosed `[` character classes.
  - Normalize any trailing `/` pattern (e.g., `.relay/`, `tests/acceptance/`) to `/**` for both Python matching and Git `:(exclude,glob,icase)` pathspecs (matching the directory itself or any descendant).
  - Leading `**/` matches zero or more path segments (`(?:.*/)?`), so `**/conftest.py` matches both `conftest.py` and `a/b/conftest.py`, and `**/.venv/**` matches both `.venv/Scripts/python.exe` and `pkg/.venv/lib/x.py`.
  - Interior `/**/` matches zero or more directories (`(?:/|/.*/)`), trailing `/**` matches everything underneath (`(?:/.*)?`), `*` matches `[^/]*`, `?` matches `[^/]`, and `[abc]`/`[!abc]` matches a single non-`/` character class matching Git `:(glob)` semantics (escaping all other regex metacharacters).
- **Symlink/junction and dual-path confinement:** Every worker file access resolves **both** the root and the target (`root_resolved = root.resolve()`; for existing targets `target.resolve().is_relative_to(root_resolved)`, and for non-existent targets resolving the nearest existing ancestor `ancestor.resolve().is_relative_to(root_resolved)` while rejecting any symlinked/junctioned component along the remaining subpath). Resolving both sides ensures Windows 8.3 short paths (e.g. `RUNNER~1` in `%TEMP%`) match cleanly while blocking external symlink/junction escapes. Furthermore, hidden-path (`.git/`, `.relay/`), `policy.protected_paths`, `policy.runner_config_paths`, and `worktree.exclude` checks are evaluated against **both** the normalized lexical repo-relative path AND the resolved repo-relative path (`target_resolved.relative_to(root_resolved)`), blocking in-repo symlinks pointing into `.git/`, `.relay/`, protected paths, or runner configs.
- All comparisons against hidden paths, `policy.protected_paths`, `policy.runner_config_paths`, `worktree.exclude`, and cross-task path uniqueness use case-folded (`casefold()`) normalized paths on every OS, preventing NTFS case-bypass bugs and keeping plans portable. Treat the historical test paths selected in 4.2 GATES as exact protected paths even when a later plan uses different directories.
- `.git/` and `.relay/` are hidden from every worker tool in every role: `read_file`, `list_dir`, and all write tools refuse them, `list_dir` omits them, and `search` never descends into them. `search` also skips `worktree.exclude` matches; `read_file` and `list_dir` may still open excluded non-hidden paths by name (e.g., inspecting an installed dependency).
- Standalone runner/linter configuration files matching `policy.runner_config_paths` are forbidden in `standard` tasks (refused by builder `edit_file`/`write_file` and rejected at `TAMPER`), while `scaffold` tasks may create or edit them outside `policy.protected_paths`.

**Active-run predicate:** An unfinished run exists iff `.relay/current_run.json` exists and its replayed event log has neither `RUN_STOPPED(state="DONE")` nor `RUN_RESET`. (`STOPPED_CAP`, `STOPPED_ALL_PARKED`, `STOPPED_INFRA`, and `STOPPED_INTERRUPTED` remain unfinished runs.)

**Reason codes (used verbatim across Section 4):**

| Group | Values |
|---|---|
| Run states | `AWAITING_APPROVAL`, `RUNNING`, `DONE`, `STOPPED_CAP`, `STOPPED_ALL_PARKED`, `STOPPED_INFRA`, `STOPPED_INTERRUPTED` |
| Infra stop reasons | `setup_failed`, `command_not_found`, `audit_provider_broken`, or `null` for an interrupted builder stream |
| Attempt failure reasons | `tail_tokens`, `max_turns`, `same_failure`, `oscillation`, `no_edit_spin`, `no_tool_call`, `wall_clock`, `attempt_cap`, `empty_diff`, `gate_failed`, `tamper`, `audit_rejected`, `merge_conflict`, `post_merge_gate` |
| Attempt discard reasons | `interrupted`, `infra`, `cap` |
| Park reasons | `attempts_exhausted`, `acceptance_already_passes`, `task_cap` |
| Finding disqualification reasons | `no_test`, `unresolved_ref`, `invalid_test_path`, `test_passed`, `test_timeout`, `disqualify_exit_code`, `disqualify_pattern` |
| Warning codes | `preload_over_budget`, `output_truncated`, `post_merge_retry`, `audit_incomplete`, `audit_diff_truncated`, `worktree_leak`, `jsonl_trailing_truncation` |

**Event types:** Every event carries `ts` (UTC ISO-8601 timestamp). Every orchestrator-mutated run and task field is rebuilt strictly from these events plus git:

| Event | Payload |
|---|---|
| `RUN_STARTED` | `run_id`, `base_commit`, `plan_hash`, `initial_tier` |
| `RUN_RESUMED` | `added_usd` (float, default `0.0`), `reset_audit_streak` (bool, default `false`) |
| `RUN_STOPPED` | `state`, `reason` (nullable) |
| `RUN_RESET` | none |
| `ATTEMPT_STARTED` | `task`, `attempt_seq`, `tier` |
| `ATTEMPT_FAILED` | `task`, `attempt_seq`, `tier`, `next_tier` (`standard` \| `escalated` \| `null`), `reason`, `lesson` |
| `ATTEMPT_DISCARDED` | `task`, `attempt_seq`, `reason` (`interrupted` \| `infra` \| `cap`) |
| `GATES_PASSED` | `task`, `attempt_seq`, `commit_sha`, `tree_sha` |
| `AUDIT_DONE` | `task`, `attempt_seq`, `outcome` (`accept` \| `reject` \| `incomplete`), `added_audit_tests` (`[{path, sha256}]`), `standing_findings` (`[{refs, claim, path}]`) |
| `MERGED`, `MERGE_RECOVERED` | `task`, `attempt_seq`, `merge_commit_sha` |
| `TASK_PARKED` | `task`, `park_reason` |
| `TASK_UNPARKED` | `task`, `lesson`, `added_usd`, `initial_tier` |
| `TEST_AMENDED` | `task`, `changes` (`[{path, old_hash, new_hash}]`) |
| `DECISION_NOTED` | `task`, `attempt_seq`, `text`, `files` |
| `WARNING` | `code`, `detail` |

**Worker tool signatures & turn execution rules:** No other worker tools exist. A tool call failing schema validation or path policy returns an error tool result in the same session and counts as a turn; it never ends a session or planning phase. If an assistant response emits multiple tool calls:
- Any terminal tool (`finish`, `submit_verdict`, `write_repo_map`, `write_tasks`) batched alongside another tool call in the same response is rejected with an error tool result without ending the session/phase.
- Across all roles, execute non-terminal calls sequentially in emission order, up to `context.max_tool_calls_per_turn`. Bound each tool result to the UTF-8 bytes remaining under `context.turn_output_max_bytes`. Skip calls beyond either allowance and answer each with the fixed error `turn tool-call or byte limit exceeded; split across turns`. This mandatory reply and provider framing are outside the tool-output byte count so every call receives a result.

| Role | Tools |
|---|---|
| Mapper | `read_file(path, start?, end?)`, `search(pattern, glob?)`, `list_dir(path)`, `write_repo_map(content)` |
| Architect, plan phase | `read_file(path, start?, end?)`, `search(pattern, glob?)`, `list_dir(path)`, `write_spec(content)`, `write_invariants(content)`, `write_tasks(tasks)` |
| Architect, test phase | `read_file(path, start?, end?)`, `search(pattern, glob?)`, `list_dir(path)`, `write_acceptance_test(path, content)` |
| Builder | `read_file(path, start?, end?)`, `search(pattern, glob?)`, `list_dir(path)`, `edit_file(path, old, new)`, `write_file(path, content)`, `run_gates(names?)`, `read_log(path, start, end)`, `note_decision(text, files)`, `finish(summary)` |
| Auditor | `read_file(path, start?, end?)`, `search(pattern, glob?)`, `read_log(path, start, end)`, `write_audit_test(path, content)`, `run_test(path)`, `submit_verdict(verdict, findings)` |

**Git trailers on integration-branch commits:** `Relay-Run`, `Relay-Task`, `Relay-Attempt` (equals `attempt_seq`) on every task merge commit, plus one `Relay-Test: <path>` trailer per distinct acceptance or audit test belonging to the merged task; `Relay-Run`, `Relay-Task`, `Relay-Amend: true` (no `Relay-Attempt`) on a test amendment commit. Commit messages are strictly orchestrator-generated (`Relay: <task_id> <sanitized_title>` + trailers; never embedding model-authored `finish(summary)` text), and trailers are parsed strictly via `git log --format=%(trailers:...)`.

### 3.6 Config
Every command is an `argv` array. Relay never accepts a command as a single string.

```toml
[project]
integration_branch = "relay/integration"   # merges land here; main is untouched

[worktree]
root = ""                      # "" = sibling directory "<repo>.relay-wt" beside the repo
bootstrap = [                  # run once per fresh worktree on host PATH; repo-relative scripts go in sync
  ["python", "-m", "venv", ".venv"],
]
sync = [                       # run after bootstrap and when resync_on files change
  ["python", "-m", "pip", "install", "-e", ".[dev]"],
]
setup_timeout_seconds = 1800   # per bootstrap or sync command
resync_on = ["pyproject.toml", "requirements*.txt"]
path_prepend = [".venv/Scripts", ".venv/bin"]
exclude = [                    # recursive globs excluded from bulk staging and untracked cleanup
  "**/.venv/**",
  "**/*.egg-info/**",
  "**/__pycache__/**",
  "**/.pytest_cache/**",
  "**/.mypy_cache/**",
  "**/.ruff_cache/**",
  ".relay/**",
]

[gates]
timeout_seconds = 900          # per gate command

[gates.commands]               # run in file order; lint/typecheck/test MUST exclude .relay and tests/acceptance
lint  = ["ruff", "check", "--exclude", ".relay", "--exclude", "tests/acceptance", "."]
types = ["mypy", "src"]
test  = ["pytest", "--ignore=tests/acceptance", "-q"]

[tests]
single = ["pytest", "{path}", "-q"]   # placeholders: {path}, {dir}, {stem}
batch  = ["pytest", "{paths}", "-q"]  # optional; {paths} expands into multiple argv args (chunked to OS command-line limits)
timeout_seconds = 300
disqualify_exit_codes = [2, 3, 4, 5]  # pytest: collection/internal/usage/empty
disqualify_patterns = [               # regexes matched per raw-log line (stack-specific defaults via relay init)
  '^E\s+(ImportError|ModuleNotFoundError|SyntaxError|IndentationError|NameError)\b',
  "fixture '.*' not found",
]

[context]
file_max_tokens = 6000
preload_share = 0.5
repo_delta_max_lines = 200
read_max_lines = 400
line_max_chars = 500
search_max_results = 50
list_max_entries = 200
tool_output_max_bytes = 24576
max_tool_calls_per_turn = 8
turn_output_max_bytes = 49152
audit_diff_max_tokens = 12000
outline_pattern = '^\s*(async\s+def|def|class|function|func|fn|interface|struct|enum|impl|trait|type|export|public|private|protected)\b'

[providers.anthropic]
kind = "anthropic"
api_key_env = "ANTHROPIC_API_KEY"
cache_ttl = "default"          # "default" | "extended"

[providers.openrouter]
kind = "openai_compat"
base_url = "https://openrouter.ai/api/v1"
api_key_env = "OPENROUTER_API_KEY"
cache_ttl = "default"

[roles]
# Optional per-role boolean capability overrides: caching, extended_cache_ttl, prefill, strict_tools, forced_tool_choice
mapper            = { provider = "anthropic",  model = "<mid-tier>",         max_output_tokens = 8192 }
architect         = { provider = "anthropic",  model = "<top-tier>",         max_output_tokens = 16384 }
builder           = { provider = "anthropic",  model = "<mid-tier>",         max_output_tokens = 8192 }
builder_escalated = { provider = "anthropic",  model = "<top-tier>",         max_output_tokens = 16384 }
auditor           = { provider = "openrouter", model = "<different family>", max_output_tokens = 8192 }

[prices]           # USD per million tokens; key is "<provider>/<model>" or "<model>"
# Set cache_write to the rate matching the provider's cache_ttl
"<model>" = { input = 0.0, cached_input = 0.0, cache_write = 0.0, output = 0.0 }

[caps]
plan_usd = 5.00
run_usd = 35.00
task_usd = 12.00
attempt_usd = 1.50
escalated_attempt_usd = 4.00
audit_usd = 1.50

[planner]
mapper_max_turns = 12
architect_max_turns = 20
test_writer_max_turns = 8

[guillotine]
tail_tokens = 40000
max_turns = 30
same_failure_repeats = 3
oscillation_cycles = 2
no_edit_turns = 8
wall_clock_minutes = 20

[auditor]
max_turns = 6
max_consecutive_incomplete = 2

[retries]
fresh_attempts = 2
escalated_attempts = 1
audit_rounds = 2

[policy]
protected_paths = [".relay/", "relay.toml", "tests/acceptance/"]
runner_config_paths = [
  "**/conftest.py",
  "pytest.ini",
  "tox.ini",
  "ruff.toml",
  ".ruff.toml",
  "mypy.ini",
  "jest.config.*",
  "vitest.config.*",
  "setupTests.*",
  "jest.setup.*",
  "vitest.setup.*",
]
```

**Hard config validation (refuse to load):**
- Any command given as a single string or empty `argv` list.
- `gates.commands` empty, or a gate named `acceptance` or `setup` (reserved).
- `tests.single` missing or contains none of `{path}`, `{dir}`, `{stem}`.
- `tests.batch` (when set) does not contain `{paths}` as a standalone element.
- `project.integration_branch` is `"relay"`, matches `^relay/[0-9a-f]{6}/`, or is not a valid git branch name (checked via strict ref-format rules matching `git check-ref-format --branch`).
- `worktree.root` (when explicitly set) resolves equal to, inside, or as an ancestor of the repo root.
- Any glob in `policy.protected_paths`, `policy.runner_config_paths`, `worktree.exclude`, or `worktree.resync_on` fails glob-compiler validation (e.g., intra-segment `**` or unclosed `[`).
- Any regex in `tests.disqualify_patterns` or `context.outline_pattern` fails to compile.
- Numeric bounds violated: any cap `<= 0` or non-finite; any price `< 0` or non-finite; any `role.max_output_tokens <= 0`; any timeout, turn limit, or `[context]` integer bound (`file_max_tokens`, `repo_delta_max_lines`, `read_max_lines`, `line_max_chars`, `search_max_results`, `list_max_entries`, `tool_output_max_bytes`, `max_tool_calls_per_turn`, `turn_output_max_bytes`, `audit_diff_max_tokens`) `<= 0`; `preload_share` not in `(0, 1]`; `fresh_attempts < 0`, `escalated_attempts < 0`, or `fresh_attempts + escalated_attempts < 1`; `audit_rounds < 1`.
- Any role referencing an unknown provider, or any configured role model lacking a price entry (`"<provider>/<model>"` checked first, then `"<model>"`).

**`relay doctor` warnings:**
- Auditor and builder share a model family.
- Any configured role model has all-zero prices (disables cap protection).
- `worktree.bootstrap` and `worktree.sync` are both empty.
- `tests.disqualify_patterns` and `tests.disqualify_exit_codes` are both empty.
- `policy.protected_paths` does not cover `.relay/`, or `worktree.exclude` does not cover `.relay/**`.
- `.relay/runs`, `.relay/plan`, `.relay/current_run.json`, or `.relay/relay.lock` is not git-ignored (`git check-ignore`).
- Any `worktree.bootstrap` command has a relative `argv[0]` containing a path separator (names a repo file absent during greenfield bootstrap; belongs in `worktree.sync`).
- `caps.task_usd` is smaller than one full retry cycle: `retries.fresh_attempts * (caps.attempt_usd + caps.audit_usd) + retries.escalated_attempts * (caps.escalated_attempt_usd + caps.audit_usd)` ($11.50 default against $12.00 `task_usd`).

---

## 4. Spec: Behavior

### 4.1 Run Lifecycle
`init -> plan (map + architect) -> AWAITING_APPROVAL -> approve -> RUNNING -> DONE | STOPPED_CAP | STOPPED_ALL_PARKED | STOPPED_INFRA | STOPPED_INTERRUPTED`

**Locking & startup roll-forward hooks:**
- Every **mutating** CLI command (`plan`, `approve`, `run`, `resume`, `reset`, `unpark`, `amend-test`, and `doctor --fix`) acquires a non-blocking exclusive OS lock on `.relay/relay.lock` before touching state: open `.relay/relay.lock` in binary read/write mode (`a+b`), call `os.set_inheritable(f.fileno(), False)`, call `f.seek(0)` before `msvcrt.locking(fd, msvcrt.LK_NBLCK, 1)` on Windows or `fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)` on POSIX, `f.seek(0)` before unlocking on Windows, and **never `unlink()`** `.relay/relay.lock` on release (unlinking breaks POSIX `fcntl.flock` mutual exclusion on the underlying inode). If already locked, exit non-zero immediately naming the lock file.
- Immediately after acquiring the lock, mutating commands run two idempotent startup hooks:
  1. If `.relay/plan/promote.json` exists, finish the idempotent promotion (step 3 below).
  2. If `.relay/current_run.json` exists and its `events.jsonl` contains `RUN_RESET`, finish the idempotent reset (4.9).
- Read-only commands (`relay status`, `relay report`, and default `relay doctor` without `--fix`) **never** acquire `.relay/relay.lock` and **never** run startup roll-forward hooks; they read on-disk state directly, work gracefully even before `relay init`, and print a notice if `promote.json`, `RUN_RESET`, `_trash/`/branch leaks, or a torn trailing JSONL line is present.

**Lifecycle stages:**
1. **`relay init`** writes a starter `relay.toml`, `.relay/BRIEF.md`, and `.relay/.gitignore` (ignoring `runs/`, `plan/`, `current_run.json`, `relay.lock`). It detects likely stacks (`pyproject.toml`, `package.json`, `gradlew`) and suggests `gates.commands` (with `.relay` and `tests/acceptance` excluded from lint, typecheck, and test gates), stack-appropriate `tests` (`single`, `batch`, `disqualify_exit_codes`, and `disqualify_patterns` covering Python/pytest, Node/Jest/Vitest, or Java/Gradle syntax/compile/import failures), and `worktree` tables for user confirmation. In an empty directory, tables are written as commented examples.
2. **`relay plan`** refuses while an unfinished run exists, naming `relay reset`. If `git rev-parse --verify HEAD` succeeds, it checks for uncommitted tracked changes outside `.relay/` and `relay.toml` and warns (since `relay run` branches from `HEAD`); if `HEAD` is unborn, it skips the `HEAD` diff without crashing. It computes `greenfield` deterministically: let `allowlist` be `.relay/`, `relay.toml`, `.gitignore`, `.gitattributes`, `README*`, and `LICENSE*`. If `git ls-files` lists nothing outside `allowlist`, check `git ls-files --others --exclude-standard`; if untracked files exist outside `allowlist`, refuse `relay plan` instructing the user to commit/stage existing files (or remove untracked files) so an uncommitted repo is never misclassified as greenfield. Otherwise `greenfield = true` iff `git ls-files` lists nothing outside `allowlist`. Every planning call reserves against `caps.plan_usd` in `.relay/plan/ledger.jsonl` (each planning session gets a fresh `session_id`); crossing it stops `relay plan` with an error naming `caps.plan_usd` and leaves live files untouched. All planning outputs go to `.relay/plan/staging/` (emptied at start). Planning tools read from the main checkout under 3.5 path confinement:
   - **Mapper (existing repos only):** up to `planner.mapper_max_turns` turns with read-only tools plus `write_repo_map(content)` (terminal tool). Input: brief + top-level directory listing.
   - **Architect, plan phase:** up to `planner.architect_max_turns` turns with read-only tools plus `write_spec(content)`, `write_invariants(content)`, and `write_tasks(tasks)`, accepted in strict monotonic order: `write_spec` may overwrite `SPEC.md` until `write_invariants` succeeds; `write_invariants` may overwrite `INVARIANTS.md` until `write_tasks` succeeds; calling an out-of-order write tool returns an error tool result in-session without ending the phase. Input: brief, staged `REPO_MAP.md` (if present), clause-formatting grammar (`S-1`, `I-1`), and `gates`, `tests`, `worktree`, `policy` tables. `write_tasks` accepts plan fields only with strict schema validation and ends the phase when called standalone.
   - **Architect, test phase (one fresh session per task):** up to `planner.test_writer_max_turns` turns with read-only tools plus `write_acceptance_test(path, content)` (restricted to that task's `acceptance.test_files`, written to `.relay/plan/staging/acceptance/<task_id>/`). Prompt uses a **shared cached prefix** (cache breakpoint after it) containing role instructions, tool definitions, staged `SPEC.md`, staged `INVARIANTS.md`, staged `REPO_MAP.md` (if present), `tests`/`policy` tables, and a compact index of all tasks (`id`, `kind`, `title`, `target_files`, `depends_on`), followed by the per-task suffix (full task JSON + direct `depends_on` task descriptions). Ends cleanly when a non-truncated response carries no tool call **and** every file in that task's `acceptance.test_files` has been written in staging; if files are still missing and turns remain, append a plain user nudge listing the unwritten paths and continue.
   - **No-tool-call nudges & terminal-tool forcing:** In Mapper and Architect plan phase, a non-truncated response with no tool call when turns remain appends a plain user nudge instructing the model to call a tool or its terminal tool (keeping turns provider-valid). On the last turn of Mapper, offer only `write_repo_map` (forced tool choice if supported). On the last turn of Architect plan phase, if `write_spec` and `write_invariants` have already succeeded, offer only `write_tasks` (forced if supported); if either is still missing, fail the phase immediately without making a doomed final call. A phase ending without its terminal tool consumes a rerun. A schema-invalid tool call or terminal tool batched with other calls returns an error tool result in-session and consumes no rerun.
3. **Plan validation and idempotent promotion.** Deterministic checks on `.relay/plan/staging/`:
   - All task IDs satisfy the 3.5 ID rule and are unique (case-folded). Every `depends_on` entry references an existing task ID.
   - Task graph is acyclic.
   - Every task has non-empty `target_files` and at least one `acceptance.test_files` entry.
   - Every `spec_refs` entry resolves to an exact clause ID defined via the 3.5 clause grammar in staged `SPEC.md` or `INVARIANTS.md`.
   - Every path in `target_files`, `context_files`, and `acceptance.test_files` passes 3.5 path policy and is non-hidden (not under `.git/` or `.relay/`).
   - Every `acceptance.test_files` path uses only `[A-Za-z0-9_./-]`, matches `policy.protected_paths` (case-folded), is unique across all tasks (case-folded), does not collide (case-folded) with any already-tracked file on `HEAD` (preventing a later run from overwriting an earlier run's committed acceptance tests), and exists in staged `acceptance/<task_id>/`.
   - No `target_files` entry matches `policy.protected_paths` (case-folded) or equals any task's `acceptance.test_files` (case-folded), and for `standard` tasks no `target_files` entry matches `policy.runner_config_paths` (case-folded).
   - When `greenfield` is `true`, exactly one `scaffold` task exists with no dependencies and every other task depends on it directly or transitively; when `greenfield` is `false`, zero `scaffold` tasks exist.
   - Failures rerun from the owning phase in a fresh session given the error list: plan phase for graph/ID/ref/path/scaffold errors (followed by test phase); **only the failing task(s)' test session(s)** for missing test files; mapper if it missed its terminal tool. At most two reruns per `relay plan`. Oversized files emit an outline notice, never an error.
   - On pass, copy-based promotion keeps `.relay/plan/staging/` intact until the very end so roll-forward is trivially idempotent:
     1. Write `.relay/plan/promote.json`.
     2. Atomically copy staged `SPEC.md`, `INVARIANTS.md`, and (if non-greenfield) `REPO_MAP.md` into `.relay/`; if `greenfield` is `true`, delete any stale live `.relay/REPO_MAP.md`.
     3. Sync `.relay/acceptance/` to match `.relay/plan/staging/acceptance/`: atomically copy every staged test file into `.relay/acceptance/`, then delete any live file or empty directory under `.relay/acceptance/` not present in staging.
     4. Atomically copy staged `tasks.json` into `.relay/tasks.json` last.
     5. Delete `.relay/plan/promote.json`, then delete `.relay/plan/staging/`.
4. **`relay approve`** refuses while an unfinished run exists (naming `relay reset`). Otherwise it runs plan validation (step 3 checks against live files), displays the task list, model map, worst-case uncached cost range, and caps, and warns when any task's estimated first builder call reservation exceeds `caps.attempt_usd` or `caps.escalated_attempt_usd`, or when a worst-case first auditor call reservation exceeds `caps.audit_usd`. It writes `.relay/approval.json` with `plan_hash` and per-file `test_hashes[task_id][path]` covering every task's `acceptance.test_files`. Before running or resuming, `relay run` and `relay resume` verify:
   - `HEAD` resolves to an existing commit (if unborn, fail fast instructing the user to create an initial commit).
   - `project.integration_branch` is not currently checked out in the main checkout or any other worktree (fail fast if checked out).
   - `approval.json` exists and matches current `plan_hash` (else ask user to run `relay approve`).
   - For a new run or a `DONE` no-op, verify the current plan’s acceptance files against `approval.json`. For an unfinished run, verify those files and that run’s recorded audit tests after attempt reconciliation in 4.12, before scheduling. A mismatch names `relay amend-test <task_id>`.
5. **`relay run [--allow-diverged-integration]`** checks `.relay/current_run.json` and takes one of five paths:
   - No current run: start a new run.
   - Current run is `DONE`, same `plan_hash`: print that nothing is left to build and exit 0 (no event-log writes, no worktree creation).
   - Current run is `DONE`, different `plan_hash`: start a new run.
   - Current run is unfinished, same `plan_hash`: continue via `relay resume` (4.12).
   - Current run is unfinished, different `plan_hash`: refuse; plan is immutable mid-run (restore files or run `relay reset`).
   `relay resume` refuses unless an unfinished run exists with matching `plan_hash` and `config.project.integration_branch == current_run.json.integration_branch`. One run has one event log; state is never seeded from an earlier run.
   Starting a new run executes in this exact order so `current_run.json` never points to an uninitialized run:
   1. Resolve `base_commit`: if `integration_branch` exists and its tip differs from `HEAD`, refuse unless `--allow-diverged-integration` is passed (explaining that `relay plan` ran against `HEAD` while `integration_branch` points elsewhere); if it matches `HEAD` or `--allow-diverged-integration` is set, use `integration_branch`'s tip; if `integration_branch` does not exist, create it at `HEAD` and use `HEAD`. Before proceeding, repeat the case-folded acceptance-path collision check from step 3 against the selected `base_commit`, including when divergence was allowed.
   2. Tear down any leftover worktrees and delete any files under `.relay/acceptance/` not listed in the current plan's `acceptance.test_files` (clearing prior runs' audit tests).
   3. Generate a 6-hex-char `run_id`.
   4. Compute `initial_tier = "standard" if retries.fresh_attempts > 0 else "escalated"`. Rewrite `tasks.json` with all orchestrator-mutated fields reset to initial values (`status = "pending"`, `tier = initial_tier`, counters `0`, `audit_tests = []`, `lessons = []`, `added_usd = 0.0`).
   5. Create `.relay/runs/<run_id>/`, append `RUN_STARTED(run_id, base_commit, plan_hash, initial_tier)`, and render `prefix.json`.
   6. Write `.relay/current_run.json` atomically last.
   7. Enter the task loop.

### 4.2 Task Loop

```text
pick next runnable task (deps all merged)
  BUDGET       task remaining budget >= tier build cap + caps.audit_usd, and run budget covers exact Call-1 reservation
  WORKTREE     create worktree + branch relay/<run_id>/T-007-a4 from integration tip; run bootstrap
  STAGE        read task's acceptance + audit tests once, verify SHA-256 in memory, write exact bytes, commit if changed
  SYNC         run worktree.sync                             (standard tasks)
  PRECHECK     run task's acceptance tests                   (standard tasks)
  BUILD        fresh builder session, capped agent loop
  SYNC2        run worktree.sync if due                      (before COMMIT!)
  COMMIT       stage and commit builder changes on attempt branch
  TAMPER_DIFF  verify protected paths (and runner configs on standard tasks) untouched in diff
  GATES        configured gates in order, then cumulative current + merged + prior-run acceptance/audit tests
  TAMPER_TREE  verify no protected/runner-config tracked edits or untracked files exist post-GATES -> emit GATES_PASSED
  AUDIT        fresh auditor session (different model family), capped diff, fresh detached verification worktree per blocker
  MERGE        squash-merge onto detached HEAD in integration worktree, post-merge GATES if tree differs, atomic git update-ref
  RECORD       append MERGED, update tasks.json, append DECISIONS.md, delete worktree
```

- **BUDGET.** Before creating a worktree:
  1. Verify `(caps.task_usd + task.added_usd - task_spend) >= tier_build_cap + caps.audit_usd` (where `tier_build_cap` is `caps.attempt_usd` for `standard` and `caps.escalated_attempt_usd` for `escalated`, and `task_spend` includes any unsettled `pending` ledger entries). If insufficient, append `TASK_PARKED(task_cap)`, recompute `blocked`, update `tasks.json`, and spend nothing.
  2. Compute the exact 4.7 Call-1 builder reservation for this tier (`local_input_estimate * reservation_input_price + role.max_output_tokens * output_price`) from `prefix.json`, the task block (reading `target_files`, `context_files`, and `git diff --name-status <base_commit>..<integration_branch>` directly from `integration_branch` via `git show` with 4.3 outline/downgrade rules applied, plus `.relay/acceptance/<task_id>/`). Verify remaining run budget (`caps.run_usd + run_added_usd - run_spend`) is `> 0` and `>= call_1_reserved_usd`. If insufficient, append `RUN_STOPPED(state="STOPPED_CAP", reason=null)` without creating a worktree.
- **WORKTREE.** Increment `attempt_seq`, append `ATTEMPT_STARTED`, create worktree `<worktree.root>/<run_id>/<task>-a<seq>` on branch `relay/<run_id>/<task>-a<seq>`, and run `worktree.bootstrap` (4.11).
- **STAGE.** Read each file in `task.acceptance.test_files` and `task.audit_tests` once from `.relay/acceptance/<task_id>/` into memory. Verify each SHA-256 against `approval.json` for acceptance tests or the latest `AUDIT_DONE`/`TEST_AMENDED` hash for audit tests. On mismatch, take the uncounted `interrupted` discard below, then report `relay amend-test <task_id>`. On success, write the verified bytes verbatim and stage only those paths with `git --literal-pathspecs add -f -- <path>`, including ignored tests. Commit if the index changed and record `stage_commit_sha`. For a clean index, record `stage_commit_sha = rev-parse HEAD`.
- **SYNC and PRECHECK (standard tasks).** Run `worktree.sync` and resolve `argv[0]` of every `gates.commands` entry, `tests.single`, and (if set) `tests.batch`. Unresolvable executable -> discard attempt with `ATTEMPT_DISCARDED(reason="infra")` + `STOPPED_INFRA(command_not_found)`; non-zero sync -> discard attempt with `ATTEMPT_DISCARDED(reason="infra")` + `STOPPED_INFRA(setup_failed)`. Run `PRECHECK`: execute `tests.single` on each of the current task's test files, stopping at the first non-zero exit or timeout (which satisfies `PRECHECK`). If every test exits 0, append `TASK_PARKED(acceptance_already_passes)`, recompute `blocked`, update `tasks.json`, **delete the attempt worktree**, and make zero model calls. `scaffold` tasks skip `SYNC` and `PRECHECK`; their sync runs before their first gate run or `COMMIT`.
- **SYNC2 and COMMIT.** After `finish`, if `worktree.sync` is due (4.11), run it before `COMMIT` so any lockfile update lands inside the gated commit. A sync failure here fails the attempt with `gate_failed` (gate name `setup`). Stage changes per 4.11; if nothing is staged, fail with `empty_diff`. Otherwise commit on the attempt branch.
- **TAMPER_DIFF (pre-gate).** Immediately after `COMMIT` and **before** `GATES`, fail the attempt with `tamper` if the diff between `stage_commit_sha` and builder commit touches any case-folded `policy.protected_paths` match, or (when `task.kind != "scaffold"`) any case-folded `policy.runner_config_paths` match.
- **GATES.** One shared procedure for builder `run_gates` and orchestrator post-commit verification:
  - Run due `worktree.sync` first.
  - Execute selected gates in `gates.commands` order, stopping at the first non-zero exit (marking later gates and `acceptance` as `skipped`).
  - If all selected gates pass and `acceptance` is selected:
    - **Builder `run_gates`:** run `tests.single` on every file in the current task's `acceptance.test_files` and `audit_tests` without short-circuiting.
    - **Post-commit `GATES`:** always selects all gates plus `acceptance`, running the case-folded deduplicated union of: (1) the current task's `acceptance.test_files` + `audit_tests`, (2) all previously `merged` tasks' `acceptance.test_files` + `audit_tests`, (3) test paths still tracked at the integration tip used as the base for this checkout, identified by `Relay-Test` trailers on reachable Relay task merges, and (4) any other tracked files already committed in the worktree under the distinct parent directories of the plan's `acceptance.test_files` (excluding `policy.runner_config_paths` and `__init__.py`). A required path missing from the candidate tree fails the gate. Execute via `tests.batch` (chunked to OS command-line limits per 4.11) if configured, else `tests.single` per file without short-circuiting.
  - Returns one entry per gate and per test target (`acceptance:<path>` or `acceptance:batch`) with `passed | failed | skipped` and raw log path, plus deterministically scrubbed output of the first failure only.
- **TAMPER_TREE (post-gate) and `GATES_PASSED`.** After post-commit `GATES` pass, inspect:
  1. **All tracked modifications**, staged and unstaged. Take the union of `git diff --cached --no-renames --name-only -z HEAD --` and `git diff --no-renames --name-only -z --`, without `worktree.exclude` filtering.
  2. **All untracked files without `--exclude-standard`** (`git ls-files --others -z -- . :(exclude,glob,icase)<entry>...` for `worktree.exclude`, double-filtered by the shared normalized case-folded path policy).
  Fail the attempt with `tamper` if any tracked modification OR non-excluded untracked file matches `policy.protected_paths`—or (when `task.kind != "scaffold"`) `policy.runner_config_paths` (catching even `.gitignore`d runtime-dropped `conftest.py` and tracked `.relay/` edits while ignoring untracked `**/__pycache__/*.pyc`). **Only after both `GATES` and `TAMPER_TREE` pass**, append `GATES_PASSED(task, attempt_seq, commit_sha, tree_sha)`.
- **AUDIT.** Never commits to the attempt branch; worktree files written by the auditor disappear with the worktree.
- **MERGE (detached-HEAD gated update).**
  1. Record `expected_old_tip = rev-parse refs/heads/<integration_branch>`.
  2. Reset the integration worktree to detached `HEAD` at `expected_old_tip` (4.11).
  3. Run `git merge --squash <gated_commit_sha>`. If it conflicts, reset the integration worktree cleanly and fail the attempt with `merge_conflict`. If the resulting index has no staged changes relative to `expected_old_tip`, reset the integration worktree cleanly and fail the attempt with `empty_diff`.
  4. Commit on detached `HEAD` with an orchestrator-generated commit message (`Relay: <task_id> <sanitized_title>`) and the task-merge trailers in 3.5, including `Relay-Test` for each of this task’s acceptance and audit tests (never embedding the builder’s `finish` summary), producing `merge_commit_sha` and `merge_tree_sha`.
  5. Compare `merge_tree_sha` with `GATES_PASSED.tree_sha`:
     - Equal (always true in sequential mode unless `integration_branch` moved externally): skip post-merge gates.
     - Different: sync the integration worktree and run full cumulative post-commit `GATES`. On failure, rerun once with `WARNING(post_merge_retry)`; on second failure, reset the integration worktree cleanly (leaving `integration_branch` untouched) and fail the attempt with `post_merge_gate`.
  6. Advance `integration_branch` atomically: `git update-ref refs/heads/<integration_branch> <merge_commit_sha> <expected_old_tip>`. If `update-ref` fails because `integration_branch` moved concurrently, reset the integration worktree cleanly and fail the attempt with `merge_conflict`.
- **RECORD order:** `git update-ref` -> `MERGED` -> `tasks.json` -> `DECISIONS.md` (UTC-dated lines from this attempt's `DECISION_NOTED` events) -> delete attempt worktree.
- **Run completion:** When all tasks are `merged`, append `RUN_STOPPED(state="DONE", reason=null)`, update `tasks.json`, tear down the integration worktree, and exit 0.
- **Failure handling & tier transitions.** On attempt failure: write `failure_record.json` (reason, failing gate, up to 40 lines of scrubbed output, raw log path, touched files), build the deterministic lesson (for `audit_rejected`, one line per standing blocker up to 5: `Audit: <claim> [<refs>], failing test <path>`; for all other reasons, `<reason> (<gate>): <first 5 scrubbed lines> [log: <path>]`), compute `next_tier`, append `ATTEMPT_FAILED(task, attempt_seq, tier, next_tier, reason, lesson)`, update `tasks.json`, and delete the worktree:
  - Increment `cycle_standard` if `tier == "standard"`, else `cycle_escalated`.
  - If `reason == "audit_rejected"`, increment `audit_rejections`.
  - Compute `next_tier` (`retries.audit_rounds` is strictly a standard-tier early-escalation threshold; once on `escalated`, attempts are bounded solely by `retries.escalated_attempts`):
    - From `standard`: if `cycle_standard < retries.fresh_attempts` and `audit_rejections < retries.audit_rounds`, `next_tier = "standard"`. Else if `retries.escalated_attempts > 0`, `next_tier = "escalated"`. Else `next_tier = null` and append `TASK_PARKED(attempts_exhausted)`.
    - From `escalated`: if `cycle_escalated < retries.escalated_attempts`, `next_tier = "escalated"`. Else `next_tier = null` and append `TASK_PARKED(attempts_exhausted)`.
  - Recompute `blocked` across the graph after parking. When nothing is runnable and parked tasks remain, append `RUN_STOPPED(state="STOPPED_ALL_PARKED", reason=null)` and exit.
- **Uncounted discards:** On `STOPPED_INFRA`, `STOPPED_CAP`, a `STAGE` hash mismatch, or clean `Ctrl+C`, if an attempt is active, append `ATTEMPT_DISCARDED(task, attempt_seq, reason)` (`infra`, `cap`, or `interrupted`), append `RUN_STOPPED(...)` (using `state="STOPPED_INTERRUPTED", reason=null` for a hash mismatch or `Ctrl+C`), update `tasks.json` (returning the task to `pending` without incrementing `cycle_standard`/`cycle_escalated`, while `attempt_seq` stays consumed), and tear down the attempt worktree.

### 4.3 Builder Session
Prompt layout (exact order for cache stability):
1. **Frozen prefix (cache breakpoint after it):** role instructions (stating `.relay/` belongs to Relay and any linter/typechecker/test-runner config the builder creates must exclude `.relay` and `tests/acceptance`), tool definitions, `gates`/`tests`/`worktree` tables from `relay.toml`, `SPEC.md`, `INVARIANTS.md`, `REPO_MAP.md` (with planning date if present), and `DECISIONS.md` snapshot. Stored in `prefix.json` with `config_hash` and `decisions_count` (count of canonical decision lines in `DECISIONS.md` at render time; clamped to `min(decisions_count, len(entries))` on read); reused byte-for-byte across the run unless `config_hash` changes on resume (4.12).
2. **Task block:** task JSON, prior lessons, `DECISIONS.md` canonical entries added after `decisions_count`, repo delta since `base_commit` (`git diff --name-status`, capped at `context.repo_delta_max_lines`), `target_files`, acceptance & audit test files, and `context_files`.
3. **Tail:** strictly append-only tool-call conversation of this attempt, with a moving cache breakpoint on the latest tail message where supported. Earlier messages are never rewritten.

**Pre-load rules:** Files `<= context.file_max_tokens` load in full; larger files load as line-numbered outlines (lines matching `context.outline_pattern`, falling back to first 60 + last 30 lines if `< 5` matches). Binary or non-UTF-8 files are omitted with a short notice rather than crashing. If pre-loaded files exceed `context.preload_share * guillotine.tail_tokens`, downgrade largest-first in order: `context_files`, then `target_files`, then acceptance/audit tests. If still over budget, send fully outlined with `WARNING(preload_over_budget)`. Local token estimate is `ceil(len(utf8_bytes) / 3)`.

**Builder tools:**

| Tool | Behavior |
|---|---|
| `read_file(path, start?, end?)` | Rejects binary (NUL byte) or invalid UTF-8 files with a clean tool error; returns line-numbered content capped at `context.read_max_lines` lines, `context.line_max_chars` chars/line, and `context.tool_output_max_bytes` total bytes, with total-line/truncation notice |
| `search(pattern, glob?)` | Regex search using the 3.5 glob compiler for `glob`, skipping hidden paths, `worktree.exclude`, and binary/non-UTF-8 files; capped at `context.search_max_results` hits, `context.line_max_chars` chars/line, and `context.tool_output_max_bytes` total bytes |
| `list_dir(path)` | One level, sorted, omits hidden paths; capped at `context.list_max_entries` entries with total-count truncation notice |
| `edit_file(path, old, new)` | Rejects empty `old == ""`, binary/invalid UTF-8 files (never decodes with `errors="replace"`), protected/hidden/invalid paths, and `policy.runner_config_paths` on `standard` tasks; reads raw bytes to detect UTF-8 BOM (`b"\xef\xbb\xbf"`) and original line ending (majority count of `\r\n` vs bare `\n`, first line's ending on tie, `\n` if no newlines exist); normalizes `\r\n` and bare `\r` to `\n` in file text, `old`, and `new` for exact single-match replacement; writes back using the file's original BOM and line endings |
| `write_file(path, content)` | Refuses protected/hidden/invalid paths, `policy.runner_config_paths` on `standard` tasks, and overwriting existing binary/non-UTF-8 files (returning a clean tool error); auto-creates missing parent directories after validating every segment against 3.5 path/symlink confinement; LF-normalizes `content` (`\r\n` and bare `\r` -> `\n`) before re-applying an existing UTF-8 file's detected BOM and line endings; writes new files as LF without BOM |
| `run_gates(names?)` | `names` are keys of `gates.commands` plus `acceptance` (omitted = all + current task's `acceptance`); runs 4.2 GATES |
| `read_log(path, start, end)` | Capped like `read_file` (lines, line chars, and `context.tool_output_max_bytes`); accepts only log paths returned earlier in the same session |
| `note_decision(text, files)` | Collapses all whitespace/newlines in `text` to single spaces and cuts at 300 chars; validates `files` (max 20 entries, each normalized via 3.5 path rules, control-char/newline-free, max 200 chars); appends `DECISION_NOTED` |
| `finish(summary)` | Ends builder loop when called standalone (rejected with error tool result if batched with other tool calls); orchestrator runs `SYNC2`, `COMMIT`, `TAMPER_DIFF`, cumulative `GATES`, `TAMPER_TREE` independently |

**Canonical `DECISIONS.md` line format** (UTC date derived from `DECISION_NOTED.ts`):
`- [<YYYY-MM-DD>][<task_id>] <text> (<files, comma-separated>)`

### 4.4 Guillotine
Evaluated deterministically after every model response and every tool result. Any match immediately kills the attempt:
- **`tail_tokens`:** tail exceeds `guillotine.tail_tokens`. After a model response, tail is `latest_input - first_input` (both provider `total_input` when both calls reported usage, else both local estimates). Immediately after appending tool results (before the next call), Relay evaluates `last_tail + local_estimate(unsubmitted_messages) > guillotine.tail_tokens` so oversized tool output is killed before paying to send it.
- **`max_turns`:** turn count exceeds `guillotine.max_turns`.
- **`same_failure`:** any single gate (or `acceptance`) has produced the exact same failure signature on its last `guillotine.same_failure_repeats` failing runs without an intervening pass of that gate (or a full-suite pass). Each failing gate run emits one signature from its first failure: `(gate_name, test_identifier_if_known, sha256(normalized_first_error))` with paths/line numbers stripped. A passing partial `run_gates(names)` clears failure history **only** for the gates actually executed and passed in that call (leaving other gates' failure histories intact); a passing full suite (`all gates + acceptance`) clears all `same_failure` and `oscillation` history globally.
- **`oscillation`:** recent non-cleared failure signatures alternate `A, B, A, B` for `guillotine.oscillation_cycles` full cycles without an intervening clearing pass.
- **`no_edit_spin`:** `guillotine.no_edit_turns` consecutive turns without a successful `edit_file` or `write_file`.
- **`attempt_cap`:** next call's reservation would cross `caps.attempt_usd` (`standard`) or `caps.escalated_attempt_usd` (`escalated`) for this `session_id`.
- **`wall_clock`:** elapsed time since the attempt's first model call exceeds `guillotine.wall_clock_minutes` (excludes bootstrap/sync/PRECHECK).
- **`no_tool_call`:** two consecutive responses carry no usable tool call and no `finish` (a truncated response counts as one). On the first non-truncated no-tool-call response, preserve assistant text (or a fixed placeholder if empty) and append a plain user nudge instructing the builder to call a tool or `finish`.

### 4.5 Log Scrubbing
Purely deterministic pipeline for every command log: strip ANSI escape codes, collapse consecutive duplicate lines and repeated stack frames, apply known-format extractors (pytest node ID + first failure, mypy/tsc file + error code, jest test name, Gradle test class/method `FAILED` blocks, generic `error|Error|FAILED` windows), and bound output to at most 40 lines via head+tail preservation. Raw log path is always returned alongside.

### 4.6 Auditor
**Input:** task JSON, cited spec clauses/invariants, `tests` and `policy` tables, bounded builder diff (`stage_commit_sha` to builder commit), gate results (whose raw log paths are pre-seeded into the auditor's `read_log` allowlist), and acceptance/audit test files in full. No builder transcript or summary.
- **Diff bounding:** Binary diffs and lockfiles (`package-lock.json`, `yarn.lock`, `pnpm-lock.yaml`, `uv.lock`, `poetry.lock`, `Cargo.lock`, `composer.lock`, `Gemfile.lock`, `*.lock`) are automatically collapsed to `git diff --stat` summaries. If the remaining diff still exceeds `context.audit_diff_max_tokens`, collapse the largest file hunks first to `--stat` + bounded excerpt with a truncation notice (directing the auditor to `read_file` if needed) and emit `WARNING(audit_diff_truncated)`.
- Standing instructions tell the auditor to: test only public interfaces named in `SPEC.md` or `target_files` (never private helpers); follow the repo's test-file naming convention; flag weakened test/lint/typecheck tool configurations in shared manifests (`pyproject.toml`, `package.json`, `build.gradle*`) by citing `POLICY-RUNNER-CONFIG` with a standalone test asserting that runner options were not weakened; and probe missing exports inside test functions (`hasattr`/`getattr`) so failures are assertions, not collection errors.

**Loop:** up to `auditor.max_turns` responses in the attempt worktree (forced `submit_verdict` on the last turn if supported; on any non-truncated response without a tool call while turns remain, append a plain user nudge instructing the auditor to call a tool or `submit_verdict`). Each auditor session gets a fresh `session_id` reserved against `caps.audit_usd` (scoped by `session_id`) and remaining run budget; crossing `caps.audit_usd` ends the loop as if the turn cap were hit.

| Tool | Behavior |
|---|---|
| `read_file`, `search`, `read_log` | Same read-only rules and byte/line caps as builder; `read_log` allowlist is pre-seeded with the gate log paths passed in the auditor's initial prompt plus logs returned by `run_test` |
| `write_audit_test(path, content)` | Creates or overwrites a file created in this session. Must pass 3.5 path policy, match `[A-Za-z0-9_./-]`, have exact parent directory (`Path(path).parent == Path(acc).parent`, case-folded) equal to one of the task's `acceptance.test_files`, match `policy.protected_paths` (case-folded), not match `policy.runner_config_paths` or `__init__.py` (case-folded), not exist prior to the session (case-folded), and not equal any task's `acceptance.test_files` or `audit_tests` (case-folded) |
| `run_test(path)` | Runs `tests.single` on a session-created file; returns exit code, scrubbed output, log path |
| `submit_verdict(verdict, findings)` | Ends loop when called standalone (rejected with error tool result if batched with other tool calls) with `{verdict: "accept | reject", findings: [{severity: "blocker | advisory", refs: [...], claim, evidence: {kind: "test", path}}]}` |

**Isolated blocker verification.** When `submit_verdict` returns, the orchestrator copies the session-created files into memory. Verify each blocker independently:
1. Create a fresh detached worktree at `GATES_PASSED.commit_sha` through `git_ops.py`. Run its own bootstrap and sync. If setup fails here, discard the active attempt as `infra` and stop with `command_not_found` for a missing executable or `setup_failed` for a failed command.
2. Write only that blocker’s validated `evidence.path` from the captured bytes and run `tests.single`.
3. Tear down the verification worktree and its environment before checking the next blocker. Include an interrupted verification worktree in normal attempt cleanup.

A blocker stands iff:
- `evidence.path` was created by `write_audit_test` in this session and still passes every path rule (`no_test`, `invalid_test_path`).
- Every entry in `refs` resolves to a defined clause in `SPEC.md` or `INVARIANTS.md` (3.5 grammar) or the built-in policy clause `POLICY-RUNNER-CONFIG` (`unresolved_ref`).
- Orchestrator's run of `tests.single` exits non-zero (`test_passed`) within `tests.timeout_seconds` (`test_timeout`).
- Exit code is not in `tests.disqualify_exit_codes` (`disqualify_exit_code`).
- No raw-log line matches any `tests.disqualify_patterns` regex (`disqualify_pattern`).

Disqualified blockers are downgraded to `advisory` and persisted in `audit_findings.json`. Outcome is decided by standing blockers alone:
- **Rejection (`>= 1` standing blocker):** deduplicate standing test paths by case-folded path (preserving all distinct `standing_findings` referencing a shared path). Then in exact crash-safe order: (1) atomically save each unique standing test to `.relay/acceptance/<task_id>/`; (2) append `AUDIT_DONE(outcome="reject", added_audit_tests, standing_findings)` with claims whitespace-collapsed and cut at 300 chars; (3) append `ATTEMPT_FAILED(reason="audit_rejected", ...)` with code-built lesson and `next_tier` (and if `next_tier is None`, append `TASK_PARKED(attempts_exhausted)`); (4) update `tasks.json`.
- **Acceptance (`0` standing blockers, verdict submitted):** append `AUDIT_DONE(outcome="accept", added_audit_tests=[], standing_findings=[])` and proceed to `MERGE`.
- **No verdict (loop hit turn cap or `caps.audit_usd` without `submit_verdict`):** **Never proceed to `MERGE`.** Append `WARNING(audit_incomplete, detail="turn_cap | budget")` and `AUDIT_DONE(outcome="incomplete", added_audit_tests=[], standing_findings=[])`. Count `audit_incomplete_streak` as the number of `AUDIT_DONE(outcome="incomplete")` events since the last `AUDIT_DONE(outcome="accept" | "reject")` or `RUN_RESUMED(reset_audit_streak=true)`:
  - If `audit_incomplete_streak >= auditor.max_consecutive_incomplete` (default 2): discard the current attempt uncounted (`ATTEMPT_DISCARDED(reason="infra")`) and stop with `STOPPED_INFRA(audit_provider_broken)`. Resuming from `STOPPED_INFRA(audit_provider_broken)` emits `RUN_RESUMED(reset_audit_streak=true)` to reset the streak to `0`, whereas resuming after any other crash/interrupt emits `RUN_RESUMED(reset_audit_streak=false)` so the streak survives crashes.
  - Otherwise, before starting an audit retry, verify remaining task budget (`caps.task_usd + task.added_usd - task_spend >= caps.audit_usd`) and run budget (`caps.run_usd + run_added_usd - run_spend > 0`); if task budget is exhausted, discard the attempt uncounted (`ATTEMPT_DISCARDED(reason="cap")`), park the task (`TASK_PARKED(task_cap)`), recompute `blocked`, update `tasks.json`, and tear down the worktree. If budgets permit, hard-reset the attempt worktree to `GATES_PASSED.commit_sha` and retry the audit in a fresh auditor session (new `session_id`) on the same gated commit.

### 4.7 Budget & Crash-Durable Reservations
Dollar caps are enforced as **crash-durable, locally estimated bounds** (using `ceil(utf8_bytes / 3)` where provider token counts are not yet known). Every session (planning phase, builder attempt, or auditor attempt/retry) gets a unique `session_id`.

Before every billable model call:
1. Compute `reserved_usd`:
   - On call 1 of a session (`prev_total_input` absent): `local_input_estimate * reservation_input_price + role.max_output_tokens * output_price`, where `reservation_input_price` is `max(input_price, cache_write_price)` when a cache breakpoint is set on a caching-capable role/adapter, else `input_price`.
   - On call `N > 1` of a session (`prev_total_input` known from call `N-1`'s usage): `prev_total_input * warm_input_price + delta_local_estimate * reservation_input_price + role.max_output_tokens * output_price`, where `warm_input_price = max(input_price, cached_input_price)` on a caching-capable role/adapter (else `input_price`) and `delta_local_estimate` is the local estimate of messages appended since call `N-1` (falling back to full call-1 formula if prior usage was missing). This avoids charging the already-cached prefix at `cache_write_price` on every subsequent turn.
2. Check all applicable caps against `settled_spend + unsettled_pending_reservations + reserved_usd` for each cap's scope.
3. Append and `fsync` a `status="pending"` line with a unique `call_id`, `session_id`, and `reserved_usd` to `ledger.jsonl` **before** dispatching the HTTP request.
4. Once the HTTP call finishes:
   - On a valid response with usage, append and `fsync` a `status="settled"` line with the same `call_id`/`session_id` and actual cost for the four token counts. If usage is unavailable, use the response and leave its full reservation charged as `pending`. Use the call-1 formula for the next reservation.
   - On definitively unbilled errors (connect failure before send, HTTP 4xx, or 502/503/529 before a response body): append and `fsync` a `status="settled"` line with `cost_usd = 0.0`.
   - On read timeout, mid-stream drop, or process crash after request dispatch: **never** auto-retry the POST (prevents double billing) and leave the `pending` reservation unsettled so caps remain conservatively charged across retries and resumes. If the builder stream times out or drops before a complete response, discard any partial tool calls, report the transport error, and take the 4.2 uncounted infra discard with `RUN_STOPPED(state="STOPPED_INFRA", reason=null)`. Resume starts a fresh attempt.

**Six caps:**

| Cap | Scope | When reservation crosses it |
|---|---|---|
| `caps.plan_usd` | All calls in `relay plan` (`plan`) | `relay plan` stops with error; live files untouched |
| `caps.run_usd + run_added_usd` | Every call in the run (`build`, `audit`) | `ATTEMPT_DISCARDED(reason="cap")` (if active) + `STOPPED_CAP`; worktrees cleaned; resume with `relay resume --add-usd N` |
| `caps.task_usd + task.added_usd` | All calls tagged with the task | Checked at `BUDGET` before worktree creation (and before `audit_incomplete` retries) -> `TASK_PARKED(task_cap)`; add budget via `relay unpark --add-task-usd N` |
| `caps.attempt_usd` | Standard builder `session_id` (`build`) | Attempt fails with `attempt_cap` |
| `caps.escalated_attempt_usd` | Escalated builder `session_id` (`build`) | Attempt fails with `attempt_cap` |
| `caps.audit_usd` | Auditor `session_id` (`audit`) | Auditor loop ends (`audit_incomplete` if no verdict yet) |

Note: An attempt's **first** `AUDIT` session checks `caps.audit_usd` (per `session_id`) and the run cap, not a tiny local-estimation overshoot from the builder's final turn against `caps.task_usd`, so a 2-cent builder estimation drift never starves audit #1; any subsequent `audit_incomplete` retry re-checks `caps.task_usd + task.added_usd` (4.6) so flakey retries cannot bypass task caps.

**Truncated responses:** Whenever `stop_reason` indicates output-limit truncation, drop all tool calls from that response (complete or partial), keep the assistant message text (or a fixed placeholder line if empty), append a plain user message telling the worker its output was cut off and to split the change into smaller steps, append `WARNING(output_truncated)`, and count the turn. Handle truncation before any "no tool call" exit rule (including Architect test phase).

### 4.8 Providers

```python
class Provider(Protocol):
    def complete(self, req: ChatRequest) -> ChatResponse: ...
    def capabilities(self) -> Capabilities: ...  # caching, extended_cache_ttl, prefill, strict_tools, forced_tool_choice
```

Adapters normalize reported usage to four disjoint non-negative counts: `input` (non-cached, non-write), `cached_input`, `cache_write`, and `output`; `total_input = input + cached_input + cache_write`. If usage is unavailable, return the valid response without usage (4.7). Within reported usage, missing cache fields default to `0`; for OpenAI-compatible responses where `prompt_tokens` already includes cached tokens, clamp `input = max(0, prompt_tokens - cached_input - cache_write)`. Two real adapters (`anthropic` Messages API, `openai_compat` chat completions—both using **SSE streaming** with per-chunk read timeout and generous total timeout so long outputs never trigger proxy idle timeouts and phantom `pending` spend, with backoff on definitively unbilled retryable status codes 429/502/503/529 before stream start only, never retrying read timeouts or mid-stream drops) plus `fake` for tests. Effective role capabilities merge adapter defaults (`openai_compat` defaults conservatively to `caching=False, extended_cache_ttl=False, prefill=False, strict_tools=False, forced_tool_choice=False` unless overridden) with any per-role boolean overrides in `relay.toml`. Every emitted conversation must be provider-valid (no orphan tool results, no empty assistant messages, alternating user nudges after non-truncated no-tool-call responses). Verify adapter schemas and cache-TTL controls against current official docs at M7 and log URLs/dates in `docs/provider-notes.md`.

### 4.9 CLI

| Command | Lock | Effect |
|---|---|---|
| `relay init` | no | Create `relay.toml`, `.relay/BRIEF.md`, `.relay/.gitignore` |
| `relay doctor [--fix]` | **no (yes with `--fix`)** | Default is read-only and works even before `relay init`: check git/valid `HEAD`/branch-not-checked-out, keys, prices, model reachability, executable resolution, `.relay/.gitignore`, scratch-worktree bootstrap/sync/gates (skipped on greenfield or missing config with notice), report pending `promote.json`/`RUN_RESET`/leaks, print 3.6 warnings. `--fix` acquires lock, runs startup roll-forward hooks, and sweeps `_trash/` + unowned attempt branches |
| `relay plan` | yes | Map + architect into `.relay/plan/staging/`, validate, copy-promote; refuses while an unfinished run exists |
| `relay approve` | yes | Validate live plan, show cost estimate + first-call cap warnings, write `approval.json`; refuses while an unfinished run exists |
| `relay run [--allow-diverged-integration]` | yes | Preflight `HEAD`/branch, start new run (refusing diverged existing `integration_branch` unless flagged), continue unfinished run, or report `DONE` no-op (4.1 step 5) with Rich live dashboard |
| `relay status` | **no (read-only)** | Task table (status, `park_reason`, spend vs cap), run spend vs effective cap, run state/stop reason; notes pending promotion/reset or torn trailing JSONL without mutating disk |
| `relay resume [--add-usd N]` | yes | Validate `--add-usd` (finite, `> 0` when set), preflight `HEAD`/branch + matching `current_run.json.integration_branch`, reconcile git + event log (4.12), record `added_usd` and `reset_audit_streak` in `RUN_RESUMED`, continue unfinished run; refuses if no unfinished run or `plan_hash` mismatch |
| `relay reset [--yes]` | yes | Abandon active run (keeps merged commits on integration branch) |
| `relay unpark <task> [--lesson "..."] [--add-task-usd N] [--escalated]` | yes | Refuse unless task status is `parked`; validate `--add-task-usd` (finite, `> 0` when set); refuse `--escalated` if `retries.escalated_attempts == 0`; reset cycle counters, set `initial_tier`, record `TASK_UNPARKED`, recompute `blocked` (warns if unparking `task_cap` without `--add-task-usd`) |
| `relay amend-test <task> [--force]` | yes | Accept human edits to `.relay/acceptance/<task>/` without re-approving the plan |
| `relay report` | **no (read-only)** | Markdown summary: merged/parked tasks, advisories & disqualified findings, warnings, cost by role; notes pending promotion/reset or torn trailing JSONL without mutating disk |

**`relay reset` crash-safe order:** confirm unless `--yes` -> **append `RUN_RESET` first** -> tear down run worktrees -> delete audit-test files under `.relay/acceptance/` -> reset `tasks.json` -> delete `current_run.json` last. Prints merged tasks and points user to `relay plan` from a checkout containing the merged commits.

**`relay amend-test <task_id> [--force]`:** refuses if `approval.json` is missing or `plan_hash` mismatches, or while task is `running` or `auditing` (if an unfinished run has an unreconciled interrupted attempt or orphan audit-test file from a crash, instruct the user to run `relay resume` or clean the orphan).
- Reject if the file set under `.relay/acceptance/<task_id>/` differs from `task.acceptance.test_files + task.audit_tests` (case-folded).
- If task is `merged`: require `.relay/current_run.json` to exist (provides `Relay-Run` trailer; refuse if deleted by `relay reset`), run `HEAD`/branch-not-checked-out preflight, reset integration worktree to detached `HEAD` at `integration_branch` tip (4.11), copy the task's test files into it, run due `worktree.sync`, and run full `gates.commands` plus cumulative merged + prior-run acceptance/audit tests (`tests.batch` if configured, else `tests.single`). If any fails and `--force` is not set, reset the integration worktree again, refuse, and print scrubbed output.
- If task is `merged`: commit the files on detached `HEAD` with orchestrator message + trailers `Relay-Run`, `Relay-Task`, `Relay-Amend: true` and advance `integration_branch` via `git update-ref` (no-op if tree already matches from an interrupted earlier invocation).
- Append `TEST_AMENDED` with per-file `{path, old_hash, new_hash}` for every changed file only during an unfinished run. Always update `approval.json`’s acceptance `test_hashes[task_id][path]` atomically. After `DONE`, the amended audit test’s bytes on `integration_branch` are authoritative for future cumulative gates.

Dashboard displays task table, current attempt (turn, tail tokens vs limit, last tool), spend vs run/task/attempt caps, and last 5 events. `Ctrl+C` stops cleanly after the current tool call, emitting `ATTEMPT_DISCARDED(reason="interrupted")` (if an attempt is active) and `RUN_STOPPED(state="STOPPED_INTERRUPTED", reason=null)` and tearing down the attempt worktree.

### 4.10 Parallel Readiness
`Scheduler.next_tasks(state, max_n)` returns 1 task in v1. Isolated worktrees, serialized detached-HEAD squash-merge with tree-hash gating + atomic `git update-ref`, and `merge_conflict` handling allow switching on parallel non-overlapping `target_files` tasks later without redesigning the task loop.

### 4.11 Worktrees and Command Execution
**Location and inert `.relay/`.** Worktrees live at `<worktree.root>/<run_id>/<name>` (e.g., `T-007-a4` for an attempt, `T-007-a4-verify` for its detached blocker verification, or `integration`); attempt branches are `relay/<run_id>/T-007-a4`. Default `worktree.root` is `<repo>.relay-wt`. Every git call passes `-c core.longpaths=true`. Live Relay state exists only in the main checkout; the committed `.relay/` snapshot inside worktrees stays inert because: (1) all worker tools treat `.relay/` as hidden; (2) `.relay/**` is in default `worktree.exclude`; (3) repo lint/typecheck/test configs exclude `.relay` and `tests/acceptance`.

**Worktree reset (integration & audit session retries).** Reset is `git reset --hard <target_ref>`, followed by:
1. Listing all untracked files and nested untracked directories/git repos **without** `--exclude-standard`: `git ls-files --others -z -- . :(exclude,glob,icase)<entry>...` (for each normalized `worktree.exclude` entry), double-filtered through the shared normalized case-folded path policy matcher.
2. Deleting every remaining entry: unlink regular files/symlinks, remove Windows junctions via `os.rmdir` (never traversing into targets), and recursively delete nested untracked directories/repos (e.g., fixture `git init` directories) using Windows `\\?\` extended-length handling, read-only clearing, and retries.
3. Walking the worktree bottom-up to prune **all** remaining empty directories outside `.git/` and `worktree.exclude` (stopping at the worktree root) so empty directories created by tests are cleared on reset.
Using `worktree.exclude` as the sole preservation list protects `.venv`, `node_modules`, and configured build caches even before `.gitignore` exists, while removing other untracked artifacts on reset. Blocker verification uses a fresh worktree per finding (4.6). The integration worktree is created on demand with `worktree.bootstrap`, synced before any gate/test run, and torn down on `DONE` or `relay reset`.

**Bootstrap and sync:**
- `worktree.bootstrap` runs once at worktree creation on inherited host `PATH` (no `path_prepend`, host venv vars stripped). Any failure -> `ATTEMPT_DISCARDED(reason="infra")` (if in a task attempt) + `STOPPED_INFRA`.
- `worktree.sync` runs with `path_prepend` before the first gate/test run and again whenever the content hash of `worktree.resync_on` files (matched via the 3.5 glob compiler) changes; the in-memory per-worktree hash updates only after all sync commands exit 0. In the builder attempt worktree, unresolvable sync executable -> `STOPPED_INFRA(command_not_found)` before builder call 1. Non-zero sync exit -> `STOPPED_INFRA(setup_failed)` before builder call 1, or `gate_failed` (gate `setup`) after builder call 1.
- `scaffold` tasks run bootstrap at creation and defer sync to their first gate run or `SYNC2`. In the scaffold builder worktree after builder call 1, an unresolvable `worktree.sync`, `gates.commands`, or `tests.single`/`tests.batch` executable is treated as `gate_failed` (gate `setup` for sync) so the scaffold builder can add the missing dev tool or wrapper script rather than triggering `STOPPED_INFRA`.

**Execution (`proc.py`):**
- `argv` list, `shell=False`. Search path = existing worktree-relative `worktree.path_prepend` dirs + inherited `PATH`.
- Resolution: if `argv[0]` contains a path separator, resolve relative paths against the worktree root and resolve via `shutil.which(target.name, path=str(target.parent))` so Windows `PATHEXT` finds `./gradlew.bat` for `./gradlew`. Bare names resolve via `shutil.which(argv[0], path=search_path)`.
- Child env: first deduplicate inherited keys case-insensitively on Windows (preserving last/canonical value), strip all configured provider `api_key_env` vars (case-insensitively on Windows) **plus** `VIRTUAL_ENV`, `CONDA_PREFIX`, `PYTHONPATH`, and `PYTEST_ADDOPTS`, and set `PYTHONUTF8=1`, `PYTHONIOENCODING=utf-8`.
- **Stream modes:** Support `merge_stderr: bool = True` and `binary: bool = False`.
  - Default (`merge_stderr=True`, used for bootstrap, sync, gates, tests): merge `stderr` into `stdout` on a single pipe (`hStdError = hStdOutput` on Windows, `stderr=subprocess.STDOUT` on POSIX) so raw logs capture interleaved output in chronological order without two-pipe deadlocks; decode as UTF-8 with `errors="replace"`.
  - Split (`merge_stderr=False`, used for machine-parsed `git_ops.py` calls like `git ls-files -z`, `rev-parse`, `diff`, `log`): capture `stdout` and `stderr` on separate pipes drained concurrently via reader threads so git stderr warnings never corrupt NUL-delimited or structured stdout; support `binary=True` to return raw `bytes`.
- **Process-tree kill & pipe-EOF deadlock prevention:**
  - **Windows:** Create process suspended via `ctypes` `CreateProcessW` (`CREATE_SUSPENDED | CREATE_UNICODE_ENVIRONMENT | EXTENDED_STARTUPINFO_PRESENT`) with `STARTUPINFOEXW` and `PROC_THREAD_ATTRIBUTE_HANDLE_LIST` explicitly whitelisting **only** `[hStdInput, hStdOutput, hStdError]` (preventing leakage of `.relay/relay.lock` or unrelated handles), a case-insensitively deduplicated and sorted (`key.upper()`) UTF-16LE environment block, `STARTF_USESTDHANDLES` binding `hStdInput` to an inheritable `NUL` handle (`os.devnull`), parent read-side pipe handles marked non-inheritable (`SetHandleInformation(..., HANDLE_FLAG_INHERIT, 0)`), and parent write-side pipe handles closed immediately after spawn:
    - For executables (`.exe`, etc.): `lpApplicationName=None` with properly quoted `lpCommandLine`.
    - For `.bat`/`.cmd` shims: pass the resolved `%COMSPEC%` (`System32\cmd.exe`) as `lpApplicationName`, hard-reject any argument containing raw newlines (`\r`, `\n`) or cmd metacharacters (`&`, `|`, `<`, `>`, `^`, `%`, `!`, `"`), and build explicit double-wrapped outer quotes `/d /s /c ""C:\path\tool.cmd" "arg1""` (never `subprocess.list2cmdline`, since `/s` strips the outermost quote pair).
    - Assign the suspended process handle to a Job Object (`JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE`, without `CREATE_BREAKAWAY_FROM_JOB`) before calling `ResumeThread`—eliminating fast-child/grandchild escape races. If `AssignProcessToJobObject` fails, call `TerminateProcess` and close all handles before raising so no suspended orphan leaks.
    - Drain pipe read handles on background reader threads while waiting on `hProcess` up to `timeout_seconds`. **Close the Job handle immediately when `hProcess` exits OR times out** (atomically killing any lingering daemons/grandchildren still holding inherited pipe write ends so EOF arrives immediately), and only then join the reader threads.
  - **POSIX:** `stdin=subprocess.DEVNULL`, `start_new_session=True`, drain pipes on reader threads while waiting on `proc.wait(timeout=...)`, send `os.killpg` on timeout **and** after normal exit to terminate any lingering process-group children holding pipes, then join reader threads.
- Placeholders in `tests.single`: `{path}` (worktree-relative forward slashes), `{dir}`, `{stem}`, restricted to `[A-Za-z0-9_./-]`. Placeholder in `tests.batch`: `{paths}` expands to the list of validated worktree-relative forward-slash paths, automatically chunked so each assembled command line stays within safe OS limits (6,000 chars for Windows `.bat`/`.cmd` shims, 24,000 chars for Windows `.exe`, 65,536 chars on POSIX; falling back to `tests.single` if a single path exceeds the chunk limit).

**Builder staging:** `git add -A -- . :(exclude,glob,icase)<entry>...` for each normalized `worktree.exclude` entry, preserving `.gitignore` and global excludes; verify staged paths against the shared normalized case-folded path policy before commit. `STAGE` uses the explicit verified-test add in 4.2.

**Teardown & branch sweep:** Never raises. On Windows, convert absolute paths to `\\?\` extended-length form before recursive deletion so paths > 260 chars never fail `shutil.rmtree`. Sequence: `git worktree remove --force` -> 5 exponential retries from 200 ms -> `shutil.rmtree` with read-only-clearing `onexc` + `git worktree prune` -> move to `<worktree.root>/_trash/` -> else `WARNING(worktree_leak)`. Attempt branch deleted after worktree removal. Start of `run`, `resume`, and `doctor --fix` sweeps `_trash/`, runs `git worktree prune`, and deletes unowned attempt branches matching strictly `^relay/[0-9a-f]{6}/[^/]+-a[0-9]+$` while explicitly excluding `config.project.integration_branch` and `current_run.json.integration_branch`.

### 4.12 Resume and Reconciliation
Before scheduling on `relay resume` (or `relay run` continuing an unfinished run):
1. **Replay `events.jsonl`:** rebuild `plan_hash` (`RUN_STARTED`), `run_state` (`RUNNING` on `RUN_STARTED`/`RUN_RESUMED`; updated by `RUN_STOPPED`, recording `last_stop_reason`), `run_added_usd` (sum of `RUN_RESUMED.added_usd`), `audit_incomplete_streak` (count of `AUDIT_DONE(outcome="incomplete")` events since the last `AUDIT_DONE(outcome="accept" | "reject")` or `RUN_RESUMED(reset_audit_streak=true)`), and per task: `attempt_seq`, `cycle_standard`, `cycle_escalated`, `audit_rejections`, `tier` (purely from `RUN_STARTED.initial_tier`, `ATTEMPT_FAILED.next_tier`, `TASK_UNPARKED.initial_tier`), `audit_tests`, per-path audit test reference hashes (`AUDIT_DONE` / `TEST_AMENDED`), `lessons` (`ATTEMPT_FAILED` + `TASK_UNPARKED`), `added_usd` (`TASK_UNPARKED`), `status` (strictly per the 3.5 event-to-`status` transition table), `park_reason`. Replay `ledger.jsonl` keeping unsettled `pending` reservations charged against caps. Verify `approval.json` matches `plan_hash` and `config.project.integration_branch == current_run.json.integration_branch`. Defer test-file hash checks to step 5.
2. **Query git `integration_branch`** from `base_commit` via `git log --format=%(trailers:...)` for task merge commits with `Relay-Run == run_id` and `Relay-Task` (ignoring commits with `Relay-Amend: true`). Each matching task merge with `Relay-Attempt` was gated before `git update-ref`. A test amendment, including a forced one, cannot recover a task merge.
3. **Recover merges & decisions:** for each task merged in git without `MERGED`, append `MERGE_RECOVERED` and set `status = "merged"`. For every merged attempt (`MERGED` or `MERGE_RECOVERED`), backfill any `DECISION_NOTED` lines missing from `DECISIONS.md` (UTC-dated whole-line deduplication).
4. **Reconcile audit tests & pending rejections (before discarding interrupted attempts):** delete orphan files under `.relay/acceptance/<task_id>/` absent from `acceptance.test_files` and `AUDIT_DONE`; for any `AUDIT_DONE(outcome="reject")` lacking a following `ATTEMPT_FAILED` for that attempt, append `ATTEMPT_FAILED(reason="audit_rejected", ...)` with the deterministic lesson rebuilt from `standing_findings` and deterministic `next_tier`, update counters identically to 4.2, and tear down its worktree. If the replayed streak reached `auditor.max_consecutive_incomplete` and the run is still `RUNNING`, finish the provider stop. In that case, append `ATTEMPT_DISCARDED(reason="infra")` for that attempt if missing, append `RUN_STOPPED(state="STOPPED_INFRA", reason="audit_provider_broken")`, update `tasks.json`, tear down the attempt and exit before `RUN_RESUMED`. The next resume from that recorded stop resets the streak.
5. **Complete parking and discard interrupted attempts.** If a task’s latest transition is `ATTEMPT_FAILED(next_tier=null)`, append its missing `TASK_PARKED(attempts_exhausted)`. Any task still `running` or `auditing` (excluding tasks resolved in steps 3–4) without a surviving git merge commit appends `ATTEMPT_DISCARDED(task, attempt_seq, reason="interrupted")`, returns to `pending` uncounted, and has its worktree torn down. Recompute `blocked` and persist the reconciled task statuses. Now verify the current plan’s acceptance hashes and this run’s recorded audit hashes. On mismatch, exit naming `relay amend-test <task_id>` before `RUN_RESUMED` or scheduling.
6. **Prefix check:** if `relay.toml`'s excerpt hash differs from `prefix.json.config_hash`, re-render `prefix.json` with updated `config_hash` and `decisions_count`.
7. **Finalize:** reset integration worktree, sweep leaked worktrees/branches, recompute `blocked`, rewrite `tasks.json`, append `RUN_RESUMED(added_usd=..., reset_audit_streak=(prior_run_state == "STOPPED_INFRA" and last_stop_reason == "audit_provider_broken"))`.

---

## 5. Build Plan

Ten milestones, one fresh session each, ending with green tests and a commit. M0–M6 use `fake` provider (no API keys).

| # | Milestone | Deliverables | Done when |
|---|---|---|---|
| **M0** | Skeleton | Package layout, `pyproject.toml`, `typer` CLI stub, `ruff` + `mypy --strict` + `pytest`, `check.ps1` and `check.sh`, `PROGRESS.md` | `relay --help` runs; full check script passes on Windows |
| **M1** | State, config, lock, path policy | Pydantic models for all 3.6 keys (including `max_tool_calls_per_turn`, `turn_output_max_bytes`, per-role optional capability overrides) with hard validation (string commands, reserved gates, `tests.batch` `{paths}`, `integration_branch` validation rejecting `"relay"` / `^relay/[0-9a-f]{6}/` / invalid branch names, `worktree.root` overlap check, glob validation across all glob lists, regex compilation, finite/numeric bounds, missing prices); task model (`cycle_standard`, `cycle_escalated`, `audit_rejections`, `tier`, `added_usd`); all reason codes and event schemas with `ts` (`RUN_RESUMED.reset_audit_streak`, `ATTEMPT_DISCARDED`, `STOPPED_INTERRUPTED`, `initial_tier`, `next_tier`, `GATES_PASSED.tree_sha`, no `REVERTED`); `approval.json` with per-file `test_hashes[task_id][path]`; `plan_hash`; 3.5 clause grammar extractor; custom recursive glob-to-regex compiler (`*`, `?`, `**`, `[...]`) + normalized case-folded path policy (both-side `resolve()` symlink/junction/8.3 confinement, dual lexical+resolved policy checks, `:`/control-char/Windows reserved device-name/trailing-dot-space rejection, hidden/protected/runner-config/uniqueness); non-blocking non-inheritable OS repo lock (`.relay/relay.lock` with `os.set_inheritable(fd, False)`, `seek(0)`, and no `unlink()`); event-log replay implementing the exact 3.5 status table (including `run_state`, `run_added_usd`, event-driven `tier`, `cycle_escalated`, `ATTEMPT_DISCARDED`, `audit_incomplete_streak` preserving across `reset_audit_streak=false` and resetting on `reset_audit_streak=true`, `TEST_AMENDED`, `RUN_RESET`, torn trailing JSONL repair before append); derived `blocked`; atomic writes with Windows `os.replace()` retry + fsynced JSONL; `relay init` (including `.relay/.gitignore` with `relay.lock`, `--ignore=tests/acceptance` on test gate, and stack-specific `disqualify_patterns`); plan validation (portable Git-ref-safe, unique IDs, valid `depends_on`, acyclicity, exact clause matching, full path checks on `target_files`/`context_files`/`acceptance.test_files`, collision rejection against existing tracked files on `HEAD`, greenfield rule, non-scaffold runner-config rejection) | Unit tests pass for round-trips, crash-between-writes, repair of torn event and ledger tails followed by append and replay, rejection of interior corruption, all config/bound/glob/regex/`worktree.root` rejections, root & nested `**` + `[...]` glob matching (`conftest.py`, `a/b/conftest.py`, `.venv/Scripts/python.exe`, `pkg/.venv/lib/x.py`), in-repo symlink to `.git/config` or `tests/acceptance/`, mixed-case NTFS, `C:foo.py` / `foo.py:ads`, control chars, reserved Windows device-name (`nul.py`, `CON.txt`, `foo.`), & Windows 8.3 short-path confinements, exact `S-1` vs `S-12` clause resolution, hash stability, full replay of every field & status transition (including `GATES_PASSED -> auditing`, tier stability after `relay.toml` retry edits, `ATTEMPT_DISCARDED`, and `audit_incomplete_streak` behavior for both `reset_audit_streak=false` and `true`), `blocked` with two parked deps, tracked-file acceptance collision rejection, nonexistent `depends_on` / duplicate or invalid task ID rejection (including `Task 1`), and two-process lock contention |
| **M2** | Processes, git, gates | `proc.py` (`shutil.which` with `PATHEXT` for bare names and `./gradlew`-style relative paths, case-insensitively deduplicated + key-stripped + venv-stripped `VIRTUAL_ENV`/`CONDA_PREFIX`/`PYTHONPATH`/`PYTEST_ADDOPTS` UTF-8 env, `merge_stderr=True` single pipe and `merge_stderr=False` concurrently drained pipes + `binary=True`, `hStdInput=NUL` / `stdin=DEVNULL`, Windows suspended `CreateProcessW` via `STARTUPINFOEXW` + `PROC_THREAD_ATTRIBUTE_HANDLE_LIST` whitelisting only stdio handles, `lpApplicationName=None` for exes and resolved `%COMSPEC%` + explicit `/d /s /c ""tool" "arg""` quoting & hard metacharacter/newline rejection for `.bat`/`.cmd` shims, sorted `CREATE_UNICODE_ENVIRONMENT`, non-inheritable read pipe ends, Job Object tree kill without `CREATE_BREAKAWAY_FROM_JOB` + `TerminateProcess` on assignment failure, closing Job handle immediately on exit AND timeout before joining reader threads, POSIX `killpg` on exit AND timeout, timeouts, raw logs); worktree create/bootstrap/sync/reset/teardown with `core.longpaths`, `\\?\` extended-length teardown, `resync_on` matched via 3.5 glob compiler and hash updated only on exit 0, read-only `rmtree`, `_trash/` and strict-regex unowned attempt branch sweep (never deleting `integration_branch`); worktree reset (`git reset --hard` + untracked file & nested-`.git`-repo removal without `--exclude-standard` + junction-safe deletion + bottom-up pruning of ALL empty non-excluded dirs); builder staging with `.` + `:(exclude,glob,icase)` pathspecs; detached-HEAD squash-merge with orchestrator-only commit message with per-path `Relay-Test` trailers, empty-merge detection, tree-hash check, conflict abort, atomic `git update-ref`, `%(trailers:...)` queries; gate runner (stop-at-first-failure) and single/chunked-batch acceptance runner | Temp-repo tests pass: spaces in paths, CRLF, Windows `.cmd` shim with spaces, `./gradlew.bat`, and hard rejection of `&`/`|`/`%`/`"`/newline args, lingering background grandchild holding stdout pipe does NOT hang after parent exits (Job handle closed immediately), `.relay/relay.lock` handle not inherited by child process, case-insensitive env deduplication (`Path` vs `PATH`), git stderr warnings not corrupting `git ls-files -z` stdout, timeout killing fast-spawned orphaned grandchild, host `VIRTUAL_ENV` stripped, resync without re-bootstrapping, failed sync retrying next run, nested `tests/acceptance/__pycache__/x.pyc` and `.relay/` unstaged while `.gitignore` works, worktree reset deleting stray files, `.gitignore`d files, empty directories, AND nested untracked `.git` fixture repos outside `worktree.exclude` while keeping `.venv/Scripts/python.exe`, branch sweep deleting `relay/<run_id>/T-001-a1` while preserving `relay/integration`, `tests.batch` chunking on long path lists, non-UTF-8 output, read-only & >260-char path & locked-dir teardown, detached-HEAD merge + empty-squash handling + `update-ref` concurrency failure |
| **M3** | Providers, ledger, scrubbing | `Provider` protocol, `Capabilities` (with per-role config override merging), 4-count disjoint non-negative usage (`total_input`, clamped subtraction); `fake` provider; append-only `ledger.jsonl` with `session_id`, pre-dispatch `pending` reservations (warm-prefix + delta `cache_write` pricing on `N > 1`) and post-response `settled` entries (zero-cost settlement only on definitively unbilled errors; reservation stays charged on timeout or missing usage), scopes (`plan`, `build`, `audit`), provider/model price lookup, and all 6 caps (session-scoped `attempt`/`escalated`/`audit`); `scrub.py` deterministic pipeline + extractors (pytest, mypy, tsc, jest, Gradle) returning failing-test identifiers and bounded output | Scripted tests stop at exact cap-crossing call for each cap; crashed process or read-timeout with unsettled `pending` reservation stays charged across reload and prevents cap overshoot; valid response without usage is processed with the reservation still charged and call-1 pricing on the next call; two `audit` sessions on same `(task, attempt)` get distinct `session_id` budgets; `cache_write` breakpoint pricing on call 1 vs warm-prefix pricing on call `N > 1` verified; cached tokens billed once and negative-input clamping verified; extractors tested on real logs from all 5 runners and yield distinct test IDs |
| **M4** | Builder loop | Builder tools (4.3) with case-folded/dual-path/colon/device-name-safe/runner-config path guards, `search` using 3.5 glob compiler, read/search/list byte & entry caps (`tool_output_max_bytes`, `list_max_entries`), per-turn call-count and byte caps (`max_tool_calls_per_turn`, `turn_output_max_bytes`), binary/non-UTF-8 rejection, empty-`old` rejection, raw-byte BOM detection and LF-normalized (including bare `\r`) BOM/CRLF-preserving edits in both `edit_file` and `write_file` (plus validated parent-dir creation in `write_file`), `run_gates`, UTC canonical one-line `note_decision` with sanitized `files`; prompt assembly (`prefix.json`, task block, outline downgrade + head/tail fallback, repo delta, strictly append-only tail); parallel tool-call handling (rejecting batched `finish`), truncation handling (4.7), and non-truncated first `no_tool_call` user nudge; guillotine with all 8 kill reasons, post-tool `tail_tokens` check, per-gate clearing on partial `run_gates` pass vs global reset on full pass; deterministic `failure_record.json` and code-built lessons | Fake-provider tests: 2-call simple task; all 8 kill reasons (`attempt_cap` on both tiers, oscillation, `no_edit_spin`); partial `run_gates(["lint"])` clears only `lint` failures and does NOT wipe `same_failure` history on `test`; post-tool `tail_tokens` kills before next call; `read_file` byte cap, `list_dir` entry cap, and per-turn `max_tool_calls_per_turn` / `turn_output_max_bytes` caps enforced after exact byte exhaustion with a fixed rejection reply for every remaining call; truncated response drops tool calls with no orphan tool result; first non-truncated `no_tool_call` appends user nudge and stays provider-valid; batched `edit_file` + `finish` rejects `finish` in-session; mixed-case `.RELAY/`, `TESTS/ACCEPTANCE/`, and `CONFTEST.PY` (on standard task) refused; `edit_file` and `write_file` preserve CRLF/BOM without `\r\r\n` corruption, handle bare `\r`, reject `old=""`, and reject binary files without corruption; `note_decision` rejects newline injection in `files`; prefix and prior tail bytes identical across turns |
| **M5** | Task machine, approve, resume | Task loop `BUDGET` (task cap + exact Call-1 run-budget precheck reading blobs from `integration_branch` via `git show` with 4.7 pricing) through `RECORD` + `DONE` emission (audit stubbed `accept`); in-memory hash-verified `STAGE` (explicit add of ignored tests, uncounted discard on mismatch, clean-index handling); pre-gate `TAMPER_DIFF` + post-gate `TAMPER_TREE` (checking staged and unstaged tracked paths without `worktree.exclude` + untracked files without `--exclude-standard`) before `GATES_PASSED`; cumulative post-commit `GATES` (current + merged + prior-run committed acceptance tests via chunked `tests.batch` or `tests.single`); detached-HEAD `MERGE` (orchestrator-only commit message, empty-squash handling) + post-merge cumulative `GATES` + `git update-ref`; `relay approve` (per-file `test_hashes`, first-call cap warnings for builder and auditor, refusal mid-run); `relay run [--allow-diverged-integration]` (unborn-`HEAD`, checked-out-branch, & diverged-integration preflights, acceptance-path collision check on the selected base, all 5 paths in 4.1 step 5, new-run audit-test cleanup, `current_run.json`-last write order); `relay resume [--add-usd N]` with `--add-usd` validation, `integration_branch` match check, and 4.12 steps 1–3, 5–7 (completing a missing final park, reconciling attempts before test-hash checks, emitting `ATTEMPT_DISCARDED`, skipping `Relay-Amend: true` during merge recovery, setting `reset_audit_streak`, including UTC `DECISIONS.md` backfill after `MERGED`); `relay reset` (append `RUN_RESET` first + crash roll-forward); `relay status` (strictly read-only, unlocked); `relay unpark` (refuses non-parked tasks, validates `--add-task-usd`, refuses `--escalated` when `escalated_attempts == 0`); scaffold missing-tool `gate_failed` (including `worktree.sync`); pre-`COMMIT` `SYNC2`; `TAMPER_TREE` catching tracked `.relay/` edits and `.gitignore`d untracked `conftest.py` while ignoring untracked `**/__pycache__/**`; `merge_conflict` and post-merge retry/fail without polluting `integration_branch` | End-to-end fixture tests: merge + `RUN_STOPPED(DONE)`, cumulative regression caught when T2 breaks T1's acceptance test AND when Run 2 uses another test directory and breaks a Run 1 test identified by its `Relay-Test` trailer, `STAGE` mismatch leaves the task amendable (including after crash/recovery), ignored approved test committed, clean `STAGE` index accepted when authorized bytes are already tracked, `attempts_exhausted` + `blocked` even after a crash between final failure and park, builder stream loss leaves its reservation charged and records an uncounted infra discard and `STOPPED_INFRA`, `acceptance_already_passes` (0 calls + worktree deleted), `task_cap` + `unpark --add-task-usd` + `unpark --escalated` + refusal when `escalated_attempts == 0` + refusal on non-parked task, `BUDGET` exact Call-1 `STOPPED_CAP` check reading from `integration_branch` before worktree creation + `resume --add-usd` surviving a second crash/resume, `DONE -> approve -> run` clean new run, `DONE -> run` no-op with zero event-log mutation, unfinished run refusing `approve`, changed `plan_hash`, and changed `integration_branch`, unborn `HEAD`, checked-out `integration_branch`, & diverged `integration_branch` rejected cleanly, acceptance-path collision on an explicitly allowed diverged base refused before new-run cleanup, `SYNC2` committing lockfile update before `GATES`, staged and unstaged tracked `.relay/` edits AND `.gitignore`d runtime `conftest.py` caught by `TAMPER_TREE`, scaffold missing `./gradlew` in `worktree.sync` failing as `gate_failed(setup)`, model `finish(summary)` containing fake `Relay-Task:` trailer ignored by orchestrator commit message, crash during post-merge gates never leaving a broken commit on `integration_branch`, `MERGE_RECOVERED` (ignoring `Relay-Amend: true`) + UTC `DECISIONS.md` backfill, interrupted attempt emitting `ATTEMPT_DISCARDED`, `RUN_RESET` crash before and after deletions rolling forward cleanly, `relay status` succeeding read-only with no disk writes |
| **M6** | Auditor and amendments | Auditor loop (4.6) with diff bounding (`audit_diff_max_tokens`, lockfile/binary collapse, `WARNING(audit_diff_truncated)`), pre-seeded `read_log` allowlist from initial gate logs, per-turn tool-call/byte caps, `write_audit_test` (exact parent dir + case-folded protected/runner-config/uniqueness checks), batched `submit_verdict` rejection, non-truncated no-tool-call user nudge, per-blocker verification in a fresh detached worktree and environment at `GATES_PASSED.commit_sha`, disqualification codes, `POLICY-RUNNER-CONFIG` ref support, deduplicated `added_audit_tests` across duplicate `evidence.path`, `audit_findings.json`, rejection write order + `standing_findings` code-built lessons, `AUDIT_DONE` outcomes + `audit_incomplete` retry-never-merge with fresh `session_id` + task-cap check on audit retries + `audit_incomplete_streak` surviving mid-attempt crash/resume (`reset_audit_streak=false`) to trigger `audit_provider_broken` and resetting ONLY on resume from `audit_provider_broken` (`reset_audit_streak=true`), `retries.audit_rounds` standard-tier early escalation with `cycle_escalated` + `next_tier`, 4.12 audit reconciliation before interrupted discard (complete pending rejection or provider stop); `relay amend-test` (approval/`plan_hash` check, `current_run.json` check for merged tasks, merged-task `gates.commands` + cumulative merged + prior-run acceptance/audit tests, detached-HEAD commit + `update-ref`, `--force`, per-file `TEST_AMENDED` on unfinished run only + `test_hashes` update); `relay report` (strictly read-only, unlocked) | Fake-provider tests: auditor reads pre-seeded gate log via `read_log`, fixes broken test, and blocker stands; oversized lockfile diff collapsed cleanly without blowing `caps.audit_usd`; manifest-weakening blocker citing `POLICY-RUNNER-CONFIG` stands; test helpers, empty directories, and mutations in ignored files or excluded caches do not survive into another blocker’s verification worktree; duplicate `evidence.path` across two standing blockers deduplicated cleanly; `conftest.py`, subdirectory paths outside exact parent dir, and case-colliding paths refused; `audit_incomplete` retries audit with fresh `session_id` (and parks on `task_cap` if task budget exhausted on retry), streak survives mid-attempt crash/resume (`reset_audit_streak=false`) to trigger `audit_provider_broken`, and resuming from `audit_provider_broken` emits `reset_audit_streak=true` to reset streak; `audit_rounds = 1` escalates once and parks on `escalated_attempts = 1` without overshooting; crash windows (orphan test before `AUDIT_DONE`, crash right after `AUDIT_DONE(reject)` on final retry emitting both `ATTEMPT_FAILED(next_tier=None)` and `TASK_PARKED(attempts_exhausted)` on resume instead of discarding uncounted, crash before or after the threshold-triggered infra discard completes the missing provider stop exactly once); `amend-test` refuses missing/mismatched `approval.json` and missing `current_run.json` on merged tasks, rejects lint-breaking or regression-causing edit on merged task and cleans integration worktree, succeeds with `--force`, completes interrupted rerun, uses per-file `old_hash`/`new_hash` during the run, and accepts a post-`DONE` audit-test amendment without an event or a stale-hash failure on the next `run` |
| **M7** | Real providers & doctor | `anthropic` and `openai_compat` SSE-streaming adapters (breakpoints, `cache_ttl`, forced tool choice, per-role capability overrides, 4-count non-negative clamped usage normalization, per-chunk read timeout, backoff on definitively unbilled retryable status codes before stream start only—never retrying read timeouts or mid-stream drops); `docs/provider-notes.md`; `relay doctor` (read-only and unlocked by default, works even before `relay init`; `--fix` acquires lock, runs roll-forward hooks, and sweeps `_trash/` + unowned branches; all 3.6 warnings including all-zero prices, `.relay/.gitignore` with `relay.lock`, relative-only bootstrap path warning, greenfield skip) | Recorded SSE-stream fixture tests for both providers (tool calls, retries before stream start, read-timeout and mid-stream drop non-retry, valid response with missing usage, missing cache fields, clamped non-negative `input`, per-role capability overrides, truncation, identical 4-count normalization); doctor fixture tests covering every check/warning, pre-`init` read-only execution without creating `.relay/relay.lock`, and `--fix` sweep/roll-forward; opt-in live reachability check |
| **M8** | Planning | `mapper.py`, `architect.py` (plan + per-task test phase with shared cached prefix and compact all-task index), prompts (enforcing 3.5 clause grammar), planning tools with per-turn tool-call/byte caps, monotonic overwrite rule for `write_spec`/`write_invariants`, conditional last-turn terminal forcing, batched terminal-tool rejection, non-truncated no-tool-call nudges (including Architect test phase when required test files are still missing), truncation-before-exit handling in test phase, unborn-`HEAD`-safe dirty-checkout check + `greenfield` untracked-file refusal, `caps.plan_usd` in `.relay/plan/ledger.jsonl`, `.relay/plan/staging/` + copy-based idempotent `promote.json` roll-forward, stale `REPO_MAP.md` cleanup on greenfield, validation rerun routing (max 2; test-phase reruns scoped strictly to failed tasks), `relay plan` refusal mid-run and dirty-checkout warning | Fake-provider tests: greenfield (including unborn `HEAD`) + existing-repo planning, untracked-files greenfield guard, tool-order + valid overwrite rules, schema-invalid `write_tasks` in-session, test-phase shared cached prefix identical across tasks + direct dependency context included, prose-only test-phase turn with missing files nudged instead of exiting early, missing test file rerunning only that task's test session, truncated test-phase response continuing instead of exiting, `caps.plan_usd` abort leaving live files untouched, crash injected at every step of `promote.json` rolling forward cleanly without losing `.relay/acceptance/`, `DONE -> plan -> approve -> run` full cycle (rejecting acceptance-path collisions with Run 1's committed tests) |
| **M9** | Live smoke, dashboard, polish | Opt-in live 3-task run under $2 cap (done first); Rich live dashboard + clean `Ctrl+C` (`ATTEMPT_DISCARDED(interrupted)` + `STOPPED_INTERRUPTED` + worktree cleanup); Windows README; verified sample `relay.toml` files for Python, Node (`**/node_modules/**` in `worktree.exclude`, Node/Jest/Vitest `disqualify_patterns` for syntax/import/TS compile errors), and Gradle (omitting `tests.batch`, using `tests.single` with `*{stem}` or dedicated acceptance task, Gradle/Java `disqualify_patterns` for compilation/symbol errors, `policy.protected_paths` covering the Java acceptance test dir, `./gradlew` in `worktree.sync`, `.gradle/**`/`build/**` in `worktree.exclude`, `.relay` and `tests/acceptance` excluded from lint/typecheck/test gates, note on `policy.runner_config_paths`) | Live 3-task run plans, builds, audits, and merges on Windows; `Ctrl+C` leaves clean `STOPPED_INTERRUPTED` event log and resumable state; manual checklist in `docs/acceptance.md` passes 