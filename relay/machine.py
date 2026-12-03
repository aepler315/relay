"""Drive a run from the durable task projection and gated Git commits."""

from __future__ import annotations

import logging
import signal
from collections.abc import Callable, Iterable, Iterator
from contextlib import contextmanager
from datetime import UTC, datetime
from decimal import Decimal
from pathlib import Path
from threading import current_thread, main_thread
from typing import TYPE_CHECKING

from relay.audit import AuditFindings, verify_audit
from relay.budget import (
    builder_first_call_reservation,
    default_capabilities,
    prepare_builder_start,
)
from relay.config import RelayConfig
from relay.gates import GateRun, preflight_commands, run_acceptance, run_gates
from relay.git_merge import (
    IntegrationCommit,
    MergeRejected,
    cumulative_test_paths,
    squash_merge,
)
from relay.git_ops import (
    CleanupWarning,
    GitError,
    SetupError,
    Worktree,
    changed_paths,
    commit_staged_changes,
    git_checked,
    stage_verified_tests,
    tracked_tree_paths,
    worktree_changes,
)
from relay.guillotine import FailureRecord, audit_rejection_lesson, build_failure_record
from relay.ledger import CapExceeded, Ledger, RoleName
from relay.prompts.builder import BuilderStart
from relay.providers.base import (
    Capabilities,
    ChatRequest,
    ChatResponse,
    DefinitivelyUnbilledError,
    Provider,
)
from relay.providers.registry import create_provider as create_configured_provider
from relay.recovery import reconcile_attempts, reconcile_audit, recover_merges
from relay.roles.auditor import run_auditor
from relay.roles.builder import run_builder
from relay.run_state import (
    RunJournal,
    TestHashMismatch,
    read_verified_tests,
    record_decisions,
    write_audit_tests,
)
from relay.scheduler import Scheduler, next_tier
from relay.state.events import (
    AttemptDiscarded,
    AttemptDiscardReason,
    AttemptFailed,
    AttemptFailureReason,
    AttemptStarted,
    AuditDone,
    Event,
    GatesPassed,
    Merged,
    RunStopped,
    RunStopState,
    TaskParked,
    WarningEvent,
    append_event,
    read_events,
)
from relay.state.io import atomic_write_bytes, atomic_write_json
from relay.state.models import (
    Approval,
    CurrentRun,
    FrozenPrefix,
    InfraStopReason,
    Task,
)
from relay.state.replay import ReplayState, recompute_blocked
from relay.tools.paths import PathPolicy, normalize_path

if TYPE_CHECKING:
    from relay.tui import RunDashboard

type ProviderFactory = Callable[[RelayConfig, RoleName], Provider]

_LOG = logging.getLogger(__name__)


def _now() -> datetime:
    return datetime.now(UTC)


@contextmanager
def _defer_interrupt() -> Iterator[Callable[[], None]]:
    requested = False

    def request_stop(signum: int, frame: object) -> None:
        nonlocal requested
        requested = True

    def checkpoint() -> None:
        if requested:
            raise KeyboardInterrupt

    # Python only installs signal handlers on the main thread. Preserve SIG_IGN.
    previous = signal.getsignal(signal.SIGINT)
    if current_thread() is not main_thread() or previous in (None, signal.SIG_IGN):
        yield checkpoint
        return
    signal.signal(signal.SIGINT, request_stop)
    try:
        yield checkpoint
    finally:
        signal.signal(signal.SIGINT, previous)


class _ProviderFailure(Exception):
    pass


class _WorkerProvider:
    def __init__(self, provider: Provider) -> None:
        self.provider = provider

    def capabilities(self) -> Capabilities:
        return self.provider.capabilities()

    def complete(self, req: ChatRequest) -> ChatResponse:
        try:
            return self.provider.complete(req)
        except (AssertionError, DefinitivelyUnbilledError):
            raise
        except Exception as exc:
            # Distinguish provider/stream loss from failures writing Relay state.
            raise _ProviderFailure(str(exc)) from exc


def create_provider(config: RelayConfig, role: RoleName) -> Provider:
    configured = config.providers[getattr(config.roles, role).provider]
    if configured.kind == "fake":
        raise _ProviderFailure(f"Supply a scripted fake provider for {role}")
    try:
        return create_configured_provider(configured)
    except ValueError as exc:
        raise _ProviderFailure(str(exc)) from exc


def _tampered(
    worktree: Worktree,
    config: RelayConfig,
    task: Task,
    paths: Iterable[str],
    protected: Iterable[str],
) -> list[str]:
    policy = PathPolicy(
        worktree.path,
        protected_paths=config.policy.protected_paths,
        runner_config_paths=config.policy.runner_config_paths,
        historical_tests=protected,
    )
    violations: list[str] = []
    for path in paths:
        try:
            inspected = policy.inspect(path, deleted=True)
        except ValueError:
            violations.append(path)
        else:
            if (
                inspected.lexical != path
                or inspected.hidden
                or inspected.protected
                or (task.kind != "scaffold" and inspected.runner_config)
            ):
                violations.append(path)
    return violations


def _portable_paths(paths: Iterable[str]) -> Iterable[str]:
    for path in paths:
        try:
            if normalize_path(path) == path:
                path.encode("utf-8")
                yield path
        except ValueError:
            continue


class _Run:
    def __init__(
        self,
        root: Path,
        config: RelayConfig,
        current: CurrentRun,
        approval: Approval,
        state: ReplayState,
        prefix: FrozenPrefix,
        provider_factory: ProviderFactory | None,
        integration: Worktree | None,
        checkpoint: Callable[[], None],
        dashboard: RunDashboard | None,
    ) -> None:
        self.root = root
        self.config = config
        self.current = current
        self.approval = approval
        self.state = state
        self.prefix = prefix
        self.provider_factory = provider_factory
        self.integration = integration
        self.checkpoint = checkpoint
        self.dashboard = dashboard
        self.relay_dir = root / ".relay"
        self.run_dir = self.relay_dir / "runs" / current.run_id
        self.events_path = self.run_dir / "events.jsonl"
        self.log_dir = self.run_dir / "logs"
        self.ledger = Ledger(
            self.run_dir / "ledger.jsonl", config, events_path=self.events_path
        )
        self.keys = tuple(
            provider.api_key_env for provider in config.providers.values()
        )
        self.active_task: Task | None = None
        self.worktree: Worktree | None = None

    def _emit(self, event: Event) -> None:
        append_event(self.events_path, event)
        self.state.apply_event(event)

    def _persist(self) -> None:
        recompute_blocked(self.state.tasks.tasks)
        atomic_write_json(self.relay_dir / "tasks.json", self.state.tasks)
        self._refresh_dashboard()

    def _refresh_dashboard(self) -> None:
        if self.dashboard is not None:
            self.dashboard.update(
                self.config, self.state, self.run_dir, self.active_task
            )

    def _teardown(self, worktree: Worktree) -> None:
        for warning in worktree.teardown():
            self._warn_cleanup(warning)

    def _warn_cleanup(self, warning: CleanupWarning) -> None:
        self._emit(WarningEvent(ts=_now(), code=warning.code, detail=warning.detail))

    def _release_attempt(self) -> None:
        if self.worktree is not None:
            self._teardown(self.worktree)
            self.worktree = None
        self.active_task = None
        self._refresh_dashboard()

    def _discard(self, reason: AttemptDiscardReason) -> None:
        task = self.active_task
        if task is not None and task.status in {"running", "auditing"}:
            self._emit(
                AttemptDiscarded(
                    ts=_now(), task=task.id, attempt_seq=task.attempt_seq, reason=reason
                )
            )

    def _stop(
        self,
        state: RunStopState,
        reason: InfraStopReason | None = None,
        *,
        discard: AttemptDiscardReason | None = None,
    ) -> RunStopped:
        if discard is not None:
            self._discard(discard)
        event = RunStopped(ts=_now(), state=state, reason=reason)
        self._emit(event)
        return self._finish_stop(event)

    def _finish_stop(self, event: RunStopped) -> RunStopped:
        self._persist()
        self._release_attempt()
        if event.state == "DONE" and self.integration is not None:
            self._teardown(self.integration)
            self.integration = None
            self._refresh_dashboard()
        return event

    def _park(self, event: TaskParked) -> None:
        self._emit(event)
        self._persist()
        self._release_attempt()

    def _fail(self, task: Task, attempt_dir: Path, failure: FailureRecord) -> None:
        self.checkpoint()
        atomic_write_json(attempt_dir / "failure_record.json", failure)
        self._record_failure(task, failure.reason, failure.lesson)

    def _record_failure(
        self, task: Task, reason: AttemptFailureReason, lesson: str
    ) -> None:
        tier = next_tier(task, self.config.retries, reason)
        self._emit(
            AttemptFailed(
                ts=_now(),
                task=task.id,
                attempt_seq=task.attempt_seq,
                tier=task.tier,
                next_tier=tier,
                reason=reason,
                lesson=lesson,
            )
        )
        if tier is None:
            self._park(
                TaskParked(ts=_now(), task=task.id, park_reason="attempts_exhausted")
            )
        else:
            self._persist()
            self._release_attempt()

    def _tip(self) -> str:
        return (
            git_checked(
                self.root,
                "rev-parse",
                "--verify",
                f"refs/heads/{self.current.integration_branch}^{{commit}}",
                api_key_envs=self.keys,
            )
            .decode("ascii")
            .strip()
        )

    def _prepare(
        self, task: Task, tip: str, verified_tests: dict[str, bytes] | None = None
    ) -> BuilderStart:
        return prepare_builder_start(
            self.config,
            repo=self.root,
            integration_tip=tip,
            base_commit=self.current.base_commit,
            relay_dir=self.relay_dir,
            prefix=self.prefix,
            task=task,
            verified_tests=verified_tests,
        )

    def run(self) -> RunStopped:
        scheduler = Scheduler()
        try:
            self._refresh_dashboard()
            while True:
                self.checkpoint()
                tasks = scheduler.next_tasks(self.state, 1)
                if not tasks:
                    break
                if stopped := self._attempt(tasks[0]):
                    return stopped
            if all(task.status == "merged" for task in self.state.tasks.tasks):
                return self._stop("DONE")
            return self._stop("STOPPED_ALL_PARKED")
        except KeyboardInterrupt:
            # The interrupt can arrive after an append but before its projection.
            journal = RunJournal(
                self.current, self.run_dir, read_events(self.events_path)
            )
            self.state = journal.replay(self.state.tasks)
            if isinstance(last := journal.journal.records[-1], RunStopped):
                return self._finish_stop(last)
            recover_merges(self.root, self.config, journal, self.state)
            self.state = journal.replay(self.state.tasks)
            if stopped := reconcile_audit(self.root, self.config, journal, self.state):
                self.state = journal.replay(self.state.tasks)
                return self._finish_stop(stopped)
            reconcile_attempts(journal, self.state)
            self.state = journal.replay(self.state.tasks)
            return self._stop("STOPPED_INTERRUPTED")

    def _remaining(self, task: Task) -> tuple[Decimal, Decimal]:
        caps = self.config.caps
        spend = self.ledger.snapshot()
        task_remaining = (
            Decimal(str(caps.task_usd))
            + Decimal(str(task.added_usd))
            - spend.spend(task=task.id)
        )
        run_remaining = (
            Decimal(str(caps.run_usd))
            + Decimal(str(self.state.run_added_usd))
            - spend.spend()
        )
        return task_remaining, run_remaining

    def _attempt(self, task: Task) -> RunStopped | None:
        caps = self.config.caps
        build_cap = (
            caps.escalated_attempt_usd if task.tier == "escalated" else caps.attempt_usd
        )
        task_remaining, run_remaining = self._remaining(task)
        if task_remaining < Decimal(str(build_cap)) + Decimal(str(caps.audit_usd)):
            self._park(TaskParked(ts=_now(), task=task.id, park_reason="task_cap"))
            return None

        if run_remaining <= 0:
            return self._stop("STOPPED_CAP")
        tip = self._tip()
        start = self._prepare(task, tip)
        role: RoleName = "builder_escalated" if task.tier == "escalated" else "builder"
        provider = (
            self.provider_factory(self.config, role)
            if self.provider_factory is not None
            else None
        )
        capabilities = (
            provider.capabilities()
            if provider is not None
            else default_capabilities(self.config, role)
        )
        reservation = builder_first_call_reservation(
            self.config, task.tier, start, capabilities
        )
        if run_remaining < reservation:
            return self._stop("STOPPED_CAP")

        self.checkpoint()
        seq = task.attempt_seq + 1
        name = f"{task.id}-a{seq}"
        self.active_task = task
        self._emit(
            AttemptStarted(ts=_now(), task=task.id, attempt_seq=seq, tier=task.tier)
        )
        self._persist()
        attempt_dir = self.run_dir / "attempts" / task.id / str(seq)
        try:
            self.checkpoint()
            self.worktree = worktree = Worktree.create(
                self.root,
                self.config.worktree,
                self.current.run_id,
                name,
                tip,
                attempt=True,
                api_key_envs=self.keys,
                log_path=self.log_dir / f"{name}-bootstrap.log",
            )
            self.checkpoint()
            verified = read_verified_tests(
                self.root,
                task,
                self.approval,
                self.state.audit_test_hashes.get(task.id, {}),
            )
            stage_sha = stage_verified_tests(worktree, verified)
            self.checkpoint()
            if task.kind == "standard":
                if stopped := self._precheck(task, worktree, verified):
                    return stopped
                if task.status == "parked":
                    return None

            # The approved snapshot is also the source for the initial builder prompt.
            if start.test_hashes != self._test_hashes(task):
                start = self._prepare(task, tip, verified)
            protected = self._test_paths(self.root, task, tip, tip)
            if provider is None:
                provider = create_provider(self.config, role)
            result = run_builder(
                self.config,
                _WorkerProvider(provider),
                task=task,
                cwd=worktree.path,
                relay_dir=self.relay_dir,
                run_dir=self.run_dir,
                base_commit=self.current.base_commit,
                sync=worktree.sync,
                protected=protected,
                run_added_usd=self.state.run_added_usd,
                start=start,
                progress=self.dashboard.builder_progress if self.dashboard else None,
                checkpoint=self.checkpoint,
            )
            self.checkpoint()
            if result.failure is not None:
                self._fail(task, attempt_dir, result.failure)
                return None
            return self._verify_and_merge(
                task, worktree, tip, stage_sha, attempt_dir, protected
            )
        except TestHashMismatch:
            self._stop("STOPPED_INTERRUPTED", discard="interrupted")
            raise
        except CapExceeded as exc:
            self.checkpoint()
            if exc.cap == "task_usd":
                self._discard("cap")
                self._park(TaskParked(ts=_now(), task=task.id, park_reason="task_cap"))
                return None
            if exc.cap != "run_usd":
                raise
            return self._stop("STOPPED_CAP", discard="cap")
        except (_ProviderFailure, DefinitivelyUnbilledError) as exc:
            self.checkpoint()
            _LOG.warning("Worker provider failed for %s: %s", task.id, exc)
            return self._stop("STOPPED_INFRA", discard="infra")
        except (SetupError, GitError) as exc:
            self.checkpoint()
            _LOG.warning("Relay could not prepare or verify %s: %s", task.id, exc)
            reason = exc.reason if isinstance(exc, SetupError) else "setup_failed"
            return self._stop("STOPPED_INFRA", reason, discard="infra")

    def _test_hashes(self, task: Task) -> dict[str, str]:
        approvals = self.approval.test_hashes.get(task.id, {})
        audit = self.state.audit_test_hashes.get(task.id, {})
        hashes = {
            path.casefold(): value
            for path, value in (*approvals.items(), *audit.items())
        }
        return {
            path: hashes[path.casefold()]
            for path in (*task.acceptance.test_files, *task.audit_tests)
        }

    def _precheck(
        self, task: Task, worktree: Worktree, tests: Iterable[str]
    ) -> RunStopped | None:
        worktree.sync(self.log_dir / f"{worktree.path.name}-sync.log")
        self.checkpoint()
        try:
            preflight_commands(self.config, cwd=worktree.path)
        except FileNotFoundError as exc:
            _LOG.warning("Gate command unavailable for %s: %s", task.id, exc)
            return self._stop("STOPPED_INFRA", "command_not_found", discard="infra")
        report = run_acceptance(
            self.config,
            cwd=worktree.path,
            log_dir=self.log_dir,
            test_paths=tests,
            stop_on_failure=True,
        )
        self.checkpoint()
        if report.passed:
            self._park(
                TaskParked(
                    ts=_now(), task=task.id, park_reason="acceptance_already_passes"
                )
            )
        elif (
            report.first_failure is not None
            and report.first_failure.error == "command_not_found"
        ):
            return self._stop("STOPPED_INFRA", "command_not_found", discard="infra")
        return None

    def _test_paths(
        self, cwd: Path, task: Task, tip: str, candidate: str
    ) -> tuple[str, ...]:
        return cumulative_test_paths(
            cwd,
            integration_tip=tip,
            candidate=candidate,
            current=task,
            tasks=self.state.tasks.tasks,
            runner_config_paths=self.config.policy.runner_config_paths,
            api_key_envs=self.keys,
        )

    def _gates(
        self, worktree: Worktree, paths: tuple[str, ...], candidate: str
    ) -> GateRun:
        return run_gates(
            self.config,
            cwd=worktree.path,
            log_dir=self.log_dir,
            test_paths=paths,
            batch=True,
            sync=worktree.sync,
            tracked_test_paths=tracked_tree_paths(
                worktree.path, candidate, api_key_envs=self.keys
            ),
        )

    def _tree_tamper(
        self, worktree: Worktree, task: Task, protected: Iterable[str]
    ) -> list[str]:
        return _tampered(
            worktree,
            self.config,
            task,
            worktree_changes(
                worktree.path, self.config.worktree.exclude, api_key_envs=self.keys
            ),
            protected,
        )

    def _verify_and_merge(
        self,
        task: Task,
        worktree: Worktree,
        tip: str,
        stage_sha: str,
        attempt_dir: Path,
        protected: tuple[str, ...],
    ) -> RunStopped | None:
        setup = run_gates(
            self.config,
            cwd=worktree.path,
            log_dir=self.log_dir,
            selected=(),
            sync=worktree.sync,
        )
        self.checkpoint()
        if not setup.passed:
            self._fail(
                task, attempt_dir, build_failure_record("gate_failed", gates=setup)
            )
            return None
        try:
            staged = worktree.stage()
        except GitError:
            violations = self._tree_tamper(worktree, task, protected)
            if not violations:
                raise
            self._fail(
                task,
                attempt_dir,
                build_failure_record(
                    "tamper", touched_files=_portable_paths(violations)
                ),
            )
            return None
        if not staged:
            self._fail(task, attempt_dir, build_failure_record("empty_diff"))
            return None
        commit_sha = commit_staged_changes(
            worktree.path, f"Relay build: {task.id}", api_key_envs=self.keys
        )
        tree_sha = (
            git_checked(
                worktree.path,
                "rev-parse",
                f"{commit_sha}^{{tree}}",
                api_key_envs=self.keys,
            )
            .decode("ascii")
            .strip()
        )
        touched = changed_paths(
            worktree.path, stage_sha, commit_sha, api_key_envs=self.keys
        )
        diff = git_checked(
            worktree.path,
            "diff",
            "--binary",
            "--no-ext-diff",
            "--no-textconv",
            stage_sha,
            commit_sha,
            "--",
            api_key_envs=self.keys,
        )
        atomic_write_bytes(attempt_dir / "diff.patch", diff)
        if _tampered(worktree, self.config, task, touched, protected):
            self._fail(
                task,
                attempt_dir,
                build_failure_record("tamper", touched_files=_portable_paths(touched)),
            )
            return None
        tests = self._test_paths(worktree.path, task, tip, commit_sha)
        gates = self._gates(worktree, tests, commit_sha)
        self.checkpoint()
        if not gates.passed:
            missing = any(
                entry.error == "command_not_found" and entry.name != "setup"
                for entry in gates.entries
            )
            if missing and task.kind != "scaffold":
                return self._stop("STOPPED_INFRA", "command_not_found", discard="infra")
            self._fail(
                task,
                attempt_dir,
                build_failure_record("gate_failed", gates=gates, touched_files=touched),
            )
            return None
        verified_head = (
            git_checked(
                worktree.path, "rev-parse", "--verify", "HEAD", api_key_envs=self.keys
            )
            .decode("ascii")
            .strip()
        )
        violations = self._tree_tamper(worktree, task, tests)
        if violations or verified_head != commit_sha:
            self._fail(
                task,
                attempt_dir,
                build_failure_record(
                    "tamper", touched_files=_portable_paths((*touched, *violations))
                ),
            )
            return None

        gated = GatesPassed(
            ts=_now(),
            task=task.id,
            attempt_seq=task.attempt_seq,
            commit_sha=commit_sha,
            tree_sha=tree_sha,
        )
        self._emit(gated)
        self._persist()
        return self._audit_and_merge(
            task, worktree, gates, stage_sha, gated, attempt_dir, touched
        )

    def _audit_and_merge(
        self,
        task: Task,
        worktree: Worktree,
        gates: GateRun,
        stage_sha: str,
        gated: GatesPassed,
        attempt_dir: Path,
        touched: list[str],
    ) -> RunStopped | None:
        provider = _WorkerProvider(
            self.provider_factory(self.config, "auditor")
            if self.provider_factory is not None
            else create_provider(self.config, "auditor")
        )
        findings_file = attempt_dir / "audit_findings.json"
        retry = False
        while True:
            self.checkpoint()
            result = run_auditor(
                self.config,
                provider,
                task=task,
                tasks=self.state.tasks.tasks,
                cwd=worktree.path,
                relay_dir=self.relay_dir,
                run_dir=self.run_dir,
                stage_commit=stage_sha,
                gated_commit=gated.commit_sha,
                gates=gates,
                run_added_usd=self.state.run_added_usd,
                audit_retry=retry,
                progress=self.dashboard.audit_progress if self.dashboard else None,
                checkpoint=self.checkpoint,
            )
            self.checkpoint()
            if result.incomplete is None:
                break
            atomic_write_json(
                findings_file,
                AuditFindings(verdict=None, outcome="incomplete", findings=[]),
            )
            self._emit(
                WarningEvent(
                    ts=_now(), code="audit_incomplete", detail=result.incomplete
                )
            )
            self._emit(
                AuditDone(
                    ts=_now(),
                    task=task.id,
                    attempt_seq=task.attempt_seq,
                    outcome="incomplete",
                    added_audit_tests=[],
                    standing_findings=[],
                )
            )
            self._refresh_dashboard()
            if (
                self.state.audit_incomplete_streak
                >= self.config.auditor.max_consecutive_incomplete
            ):
                return self._stop(
                    "STOPPED_INFRA", "audit_provider_broken", discard="infra"
                )
            task_remaining, run_remaining = self._remaining(task)
            if task_remaining < Decimal(str(self.config.caps.audit_usd)):
                self._discard("cap")
                self._park(TaskParked(ts=_now(), task=task.id, park_reason="task_cap"))
                return None
            if run_remaining <= 0:
                return self._stop("STOPPED_CAP", discard="cap")
            worktree.reset(gated.commit_sha)
            retry = True

        verified = verify_audit(
            self.config,
            worktree,
            self.current.run_id,
            gated.commit_sha,
            task,
            self.state.tasks.tasks,
            result,
            self.log_dir,
            self._warn_cleanup,
        )
        self.checkpoint()
        atomic_write_json(findings_file, verified.record)
        added = []
        if verified.standing:
            failure = build_failure_record("audit_rejected", touched_files=touched)
            atomic_write_json(attempt_dir / "failure_record.json", failure)
            added = write_audit_tests(self.root, task, verified.test_bytes)
        self._emit(
            AuditDone(
                ts=_now(),
                task=task.id,
                attempt_seq=task.attempt_seq,
                outcome=verified.record.outcome,
                added_audit_tests=added,
                standing_findings=verified.standing,
            )
        )
        if verified.standing:
            self._record_failure(
                task, "audit_rejected", audit_rejection_lesson(verified.standing)
            )
        else:
            self.checkpoint()
            self._merge(task, gated.commit_sha, gated.tree_sha, attempt_dir, touched)
        return None

    def _merge(
        self,
        task: Task,
        commit_sha: str,
        tree_sha: str,
        attempt_dir: Path,
        touched: list[str],
    ) -> None:
        if self.integration is None:
            self.integration = Worktree.create(
                self.root,
                self.config.worktree,
                self.current.run_id,
                "integration",
                self._tip(),
                api_key_envs=self.keys,
                log_path=self.log_dir / "integration-bootstrap.log",
            )
        self.checkpoint()
        worktree = self.integration
        post_gates: GateRun | None = None
        violations: list[str] = []

        def verify(candidate: IntegrationCommit) -> bool:
            nonlocal post_gates, violations
            self.checkpoint()
            tests = self._test_paths(
                worktree.path, task, candidate.expected_old_tip, candidate.commit_sha
            )
            post_gates = self._gates(worktree, tests, candidate.commit_sha)
            self.checkpoint()
            violations = (
                self._tree_tamper(worktree, task, tests) if post_gates.passed else []
            )
            return post_gates.passed and not violations

        try:
            merged = squash_merge(
                worktree.path,
                integration_branch=self.current.integration_branch,
                gated_commit_sha=commit_sha,
                gated_tree_sha=tree_sha,
                run_id=self.current.run_id,
                task=task,
                verify=verify,
                exclude=self.config.worktree.exclude,
                api_key_envs=self.keys,
                on_retry=lambda: self._emit(
                    WarningEvent(ts=_now(), code="post_merge_retry", detail=task.id)
                ),
                before_publish=self.checkpoint,
            )
        except MergeRejected as exc:
            self._fail(
                task,
                attempt_dir,
                build_failure_record(
                    exc.reason,
                    gates=post_gates if exc.reason == "post_merge_gate" else None,
                    touched_files=_portable_paths((*touched, *violations)),
                ),
            )
            return
        self._emit(
            Merged(
                ts=_now(),
                task=task.id,
                attempt_seq=task.attempt_seq,
                merge_commit_sha=merged.commit_sha,
            )
        )
        self._persist()
        record_decisions(
            self.root,
            read_events(self.events_path).records,
            {(task.id, task.attempt_seq)},
        )
        self._release_attempt()


def run_task_loop(
    root: Path,
    config: RelayConfig,
    current: CurrentRun,
    approval: Approval,
    replay: ReplayState,
    prefix: FrozenPrefix,
    *,
    provider_factory: ProviderFactory | None = None,
    integration: Worktree | None = None,
    dashboard: RunDashboard | None = None,
) -> RunStopped:
    """Run the sequential machine after startup or reconciliation, under the repo lock."""
    with _defer_interrupt() as checkpoint:
        return _Run(
            root,
            config,
            current,
            approval,
            replay,
            prefix,
            provider_factory,
            integration,
            checkpoint,
            dashboard,
        ).run()
