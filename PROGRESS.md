# Relay progress

## M0 — Skeleton

- `pyproject.toml` defines the Python 3.12+ package and CLI entry point. `tests/test_cli.py` checks CLI help. `check.ps1` and `check.sh` run Ruff, strict mypy, and pytest.
- `.gitignore` excludes local environments and build artifacts. `.gitattributes` keeps the shell script's line endings portable.
- Both check scripts passed on Windows with Python 3.12.13. `relay --help` and `python -m relay --help` also passed from a fresh wheel install. Ruff covers Python source and package configuration so it leaves the Markdown specification alone.
## M1 — State, config, lock, and path policy

- `relay/config.py` validates TOML, Git branch names, commands, prices, policy globs, and worktree roots. `relay init` preserves existing files and creates Python, Node, Gradle, or commented starter configuration.
- `relay/tools/paths.py` checks lexical and resolved paths using recursive globs. `relay/plan.py` validates plans against committed `HEAD` and hashes the documents, plan fields, and acceptance tests.
- `relay/state/` implements versioned documents, event replay, atomic writes, JSONL tail recovery, and the non-blocking repository lock.
- Both check scripts passed on Windows with 242 tests. The wheel passed an installed CLI and event journal smoke test on Pydantic 2.7.0, and the full test suite passed against that dependency version. Node and Gradle starter configurations passed validation.
## M2 — Processes, Git, and gates

- `relay/proc.py` and `relay/_winproc.py` resolve commands, filter the child environment, and capture raw logs. Windows uses suspended Job Object assignment and a stdio handle allowlist. POSIX uses a new process group for cleanup.
- `relay/git_ops.py` and `relay/_git_fs.py` manage worktree creation, bootstrap, resync, staging, reset, teardown, and abandoned branch cleanup. Worktree cleanup handles Windows junctions and long paths.
- `relay/git_merge.py` creates detached squash commits with generated trailers, reruns gates when the resulting tree differs, and advances integration with a compare-and-swap ref update.
- `relay/gates.py` runs gates in config order, stops on the first failed gate, and runs acceptance tests individually or in platform-sized batches.
- The full checks passed on Windows (332 tests, 1 platform skip) and Ubuntu under WSL (304 tests, 29 platform skips). A fresh wheel install passed the CLI and process runner smoke tests.
## M3 — Providers, ledger, and log scrubbing

- `relay/providers/` defines typed requests and responses, per-role capability overrides, disjoint token usage, and a scripted fake provider.
- `relay/ledger.py` applies all six caps, writes reservations before dispatch, and replays unsettled charges after an interruption. It prices cold and warm cache calls separately.
- `relay/scrub.py` extracts failure IDs and a bounded summary for gate reports. Tests use captured pytest, mypy, TypeScript, Jest, and Gradle output.
- Verified December 1, 2026. Windows passed 401 tests (1 skip), Ubuntu under WSL passed 373 (29 skips), and 99 tests passed against the installed wheel on Pydantic 2.7.0. The milestone commit is pending because this workspace has no Git metadata.
## M4 — Builder loop

- `relay/roles/builder.py` meters each call, applies turn limits, and records the append-only conversation. `relay/prompts/builder.py` freezes the run prefix and builds bounded task context.
- `relay/tools/` confines builder tools to the worktree, preserves text encodings and line endings, and limits log reads to paths returned in the session. `relay/state/decisions.py` renders canonical UTC decision lines.
- `relay/guillotine.py` tracks all eight stop conditions and builds deterministic failure records and lessons.
- Verified December 1, 2026. Full checks passed on Windows (470 tests, 3 skips) and Ubuntu under WSL with Pydantic 2.7.0 (443 tests, 30 skips). M4 remains uncommitted because this workspace has no Git metadata.
## M5 — Task machine and run lifecycle

- `relay/machine.py`, `relay/scheduler.py`, and `relay/budget.py` drive sequential attempts with exact first-call budgeting, verified test staging, cumulative gates, protected-path checks, and detached merges. The auditor returns `accept` in M5.
- `relay/cli.py`, `relay/lifecycle.py`, `relay/run_state.py`, `relay/recovery.py`, and `relay/status.py` implement approval, run, resume, reset, unpark, and read-only status. Resume reconciles Git with the event journal before scheduling. On December 1, 2026, Windows passed 519 tests (3 skips) and Ubuntu under WSL with Pydantic 2.7.0 passed 492 (30 skips).
## M6 — Auditor and test amendments

- `relay/roles/auditor.py`, `relay/prompts/auditor.py`, and `relay/tools/auditor.py` bound diff context and meter tool turns. `relay/audit.py` verifies each blocker in its own detached worktree. The task machine retries incomplete audits within budget, and resume reconciles pending audit outcomes before scheduling.
- `relay/amendment.py` authorizes edited tests and gates changes to merged tasks before advancing integration. `relay/report.py` reads task outcomes, findings, warnings, and role costs without locking.
- Verified December 2, 2026. Full checks passed on Windows (556 tests, 5 skips) and Ubuntu under WSL with Pydantic 2.7.0 (531 tests, 30 skips). The workspace has no Git metadata, so M6 is uncommitted.
## M7 — Real providers and doctor

- `relay/providers/` adds Anthropic and OpenAI-compatible SSE adapters. The task loop selects them from `relay.toml` and settles token usage through the existing ledger. The adapters retry explicit pre-stream rejections, preserve tool continuations, and leave ambiguous stream failures charged as pending. [Provider API notes](docs/provider-notes.md)
- `relay doctor` checks Git, configuration, prices, provider keys, executables, and scratch checkout setup. It reports recovery notices without acquiring the lock. `relay doctor --fix` locks and runs recovery and cleanup. `relay doctor --live` probes model metadata without requesting a generation.
- Verified December 2, 2026. Full checks passed on Windows (623 tests, 5 skips) and Ubuntu under WSL with Pydantic 2.7.0 and HTTPX 0.27.0 (598 tests, 30 skips). The installed wheel passed a pre-init doctor smoke test. Provider verification used SSE fixtures and a local HTTP server.
## M8 — Planning

- `relay/planning.py` implements `relay plan` for greenfield and existing repositories. It enforces `caps.plan_usd`, validates staged artifacts, and limits reruns to two. Missing acceptance files rerun only the affected tasks.
- `relay/roles/`, `relay/prompts/`, and `relay/tools/planning.py` add Mapper and Architect sessions with confined tools, a shared cached test prefix, and per-session transcripts. `relay/promotion.py` publishes by copy and can roll forward an interrupted promotion.
- Verified December 2, 2026. Full checks passed on Windows (671 tests, 5 skips) and Ubuntu under WSL (646 tests, 30 skips). Scripted-provider tests cover replanning after `DONE`, prior acceptance-path collisions, and interruption at each promotion step.
- The workspace has no Git metadata, so M8 is uncommitted.

## M9 — Live smoke, dashboard, and polish

- `relay/tui.py` adds a terminal dashboard to `run` and `resume`. Deferred Ctrl+C lets the current tool finish, records an uncounted discard and interrupted stop, and removes the attempt worktree. A native Windows Ctrl+C test resumed to `DONE`.
- The Windows [README](README.md) and [acceptance checklist](docs/acceptance.md) cover setup, interruption, and the $2 smoke fixture. Python, Vitest, Jest, and Gradle samples passed with their Windows runners.
- Full checks passed on Windows (694 tests, 5 skips) and Ubuntu under WSL (669 tests, 30 skips).
- The three-task smoke reached `DONE` with scripted providers. Live provider verification awaits opt-in. M9 changes are uncommitted because the workspace has no Git metadata.
