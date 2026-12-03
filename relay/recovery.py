"""Reconcile incomplete attempts and Git updates from an interrupted run."""

from collections.abc import Iterable, Iterator
from datetime import UTC, datetime
from pathlib import Path
from re import fullmatch

from relay._git_fs import extended_path, is_link
from relay.config import ProjectConfig, RelayConfig, WorktreeConfig
from relay.git_merge import task_merges
from relay.git_ops import (
    Worktree,
    git,
    registered_worktrees,
    reset_worktree,
    sweep_worktrees,
    teardown_worktree,
)
from relay.guillotine import audit_rejection_lesson, build_failure_record
from relay.run_state import RunJournal, clear_audit_test_files, record_decisions
from relay.scheduler import next_tier
from relay.state.events import (
    AttemptDiscarded,
    AttemptFailed,
    AttemptStarted,
    AuditDone,
    GatesPassed,
    Merged,
    MergeRecovered,
    RunStopped,
    TaskParked,
    TaskUnparked,
    WarningEvent,
)
from relay.state.io import atomic_write_json
from relay.state.replay import ReplayState


def provider_key_names(config: RelayConfig) -> tuple[str, ...]:
    return tuple(provider.api_key_env for provider in config.providers.values())


def integration_ref(config: RelayConfig) -> str:
    return f"refs/heads/{config.project.integration_branch}"


def restore_integration(
    root: Path, config: RelayConfig, run: RunJournal
) -> Worktree | None:
    external = config.worktree.resolved_root(root)
    path = external / run.current.run_id / "integration"
    keys = provider_key_names(config)
    worktrees = registered_worktrees(root, api_key_envs=keys)
    entry = extended_path(path)
    if path not in worktrees or not entry.exists(follow_symlinks=False):
        return None
    if path.parent.resolve() != path.parent or is_link(entry):
        raise ValueError(f"Relay's integration worktree crosses a link: {path}")
    if worktrees[path] is not None:
        raise ValueError(f"Relay's integration worktree must be detached: {path}")
    reset_worktree(
        path,
        integration_ref(config),
        config.worktree.exclude,
        detach=True,
        api_key_envs=keys,
    )
    return Worktree(root, external, path, None, config.worktree, keys)


def merged_task_ids(
    root: Path, config: RelayConfig, run: RunJournal
) -> tuple[str, ...]:
    """Include task merges whose ref update survived a crash before the event append."""
    tasks = dict.fromkeys(
        event.task
        for event in run.journal.records
        if isinstance(event, Merged | MergeRecovered)
    )
    ref = f"refs/heads/{run.current.integration_branch}"
    keys = provider_key_names(config)
    if (
        git(root, "show-ref", "--verify", "--quiet", ref, api_key_envs=keys).returncode
        == 0
    ):
        for merge in reversed(
            task_merges(
                root,
                ref,
                base_commit=run.current.base_commit,
                run_id=run.current.run_id,
                api_key_envs=keys,
            )
        ):
            tasks[merge.task_id] = None
    return tuple(tasks)


def _attempt_worktree(name: str) -> str | None:
    match = fullmatch(r"([^/]+-a[0-9]+)(?:-verify(?:-[1-9][0-9]*)?)?", name)
    return None if match is None else match[1]


def owned_worktrees(
    root: Path,
    config: RelayConfig | None,
    *,
    run_id: str | None = None,
) -> Iterator[tuple[Path, str | None]]:
    worktree = WorktreeConfig() if config is None else config.worktree
    external = worktree.resolved_root(root)
    keys = () if config is None else provider_key_names(config)
    for path, branch in registered_worktrees(root, api_key_envs=keys).items():
        owner = path.parent.name
        if path.parent.parent != external or not fullmatch(r"[0-9a-f]{6}", owner):
            continue
        if run_id is not None and owner != run_id:
            continue
        attempt = _attempt_worktree(path.name)
        if branch is None and (
            path.name == "integration" or attempt is not None and attempt != path.name
        ):
            yield path, branch
        elif attempt == path.name and branch == f"relay/{owner}/{attempt}":
            yield path, branch


def clean_worktrees(
    root: Path,
    config: RelayConfig,
    *,
    run_id: str | None = None,
    keep_integration: bool = False,
) -> list[WarningEvent]:
    external = config.worktree.resolved_root(root)
    keys = provider_key_names(config)
    return [
        WarningEvent(ts=datetime.now(UTC), code=warning.code, detail=warning.detail)
        for path, branch in owned_worktrees(root, config, run_id=run_id)
        if not (keep_integration and path.name == "integration")
        for warning in teardown_worktree(
            root, external, path, branch=branch, api_key_envs=keys
        )
    ]


def sweep(
    root: Path,
    config: RelayConfig | None,
    run: RunJournal | None,
    *,
    owned_branches: Iterable[str] = (),
) -> list[WarningEvent]:
    worktree = WorktreeConfig() if config is None else config.worktree
    project = ProjectConfig() if config is None else config.project
    return [
        WarningEvent(ts=datetime.now(UTC), code=warning.code, detail=warning.detail)
        for warning in sweep_worktrees(
            root,
            worktree.resolved_root(root),
            integration_branch=project.integration_branch,
            current_integration_branch=None
            if run is None
            else run.current.integration_branch,
            api_key_envs=() if config is None else provider_key_names(config),
            owned_branches=owned_branches,
        )
    ]


def recover_merges(
    root: Path, config: RelayConfig, run: RunJournal, replay: ReplayState
) -> None:
    merged = {
        (event.task, event.attempt_seq)
        for event in run.journal.records
        if isinstance(event, Merged | MergeRecovered)
    }
    known = {task.id for task in replay.tasks.tasks}
    for merge in reversed(
        task_merges(
            root,
            integration_ref(config),
            base_commit=run.current.base_commit,
            run_id=run.current.run_id,
            api_key_envs=provider_key_names(config),
        )
    ):
        key = (merge.task_id, merge.attempt_seq)
        if merge.task_id in known and key not in merged:
            run.emit(
                MergeRecovered(
                    ts=datetime.now(UTC),
                    task=merge.task_id,
                    attempt_seq=merge.attempt_seq,
                    merge_commit_sha=merge.commit_sha,
                )
            )
            merged.add(key)
    record_decisions(root, run.journal.records, merged)


def reconcile_audit(
    root: Path, config: RelayConfig, run: RunJournal, replay: ReplayState
) -> RunStopped | None:
    """Roll forward a durable audit outcome before discarding interrupted work."""
    clear_audit_test_files(root, replay.tasks.tasks, keep_recorded=True)
    rejected = {
        (event.task, event.attempt_seq): event
        for event in run.journal.records
        if isinstance(event, AuditDone) and event.outcome == "reject"
    }
    finished = {
        (event.task, event.attempt_seq)
        for event in run.journal.records
        if isinstance(event, AttemptFailed | Merged | MergeRecovered)
    }
    for task in replay.tasks.tasks:
        key = task.id, task.attempt_seq
        if key not in finished and (audit := rejected.get(key)) is not None:
            failure = (
                run.directory
                / "attempts"
                / task.id
                / str(task.attempt_seq)
                / "failure_record.json"
            )
            if not failure.is_file():
                atomic_write_json(failure, build_failure_record("audit_rejected"))
            failed = AttemptFailed(
                ts=datetime.now(UTC),
                task=task.id,
                attempt_seq=task.attempt_seq,
                tier=task.tier,
                next_tier=next_tier(task, config.retries, "audit_rejected"),
                reason="audit_rejected",
                lesson=audit_rejection_lesson(audit.standing_findings),
            )
            run.emit(failed)
            replay.apply_event(failed)

    if (
        replay.run_state != "RUNNING"
        or replay.audit_incomplete_streak < config.auditor.max_consecutive_incomplete
    ):
        return None
    last_incomplete = next(
        event
        for event in reversed(run.journal.records)
        if isinstance(event, AuditDone) and event.outcome == "incomplete"
    )
    if not any(
        isinstance(event, AttemptDiscarded)
        and (event.task, event.attempt_seq)
        == (last_incomplete.task, last_incomplete.attempt_seq)
        for event in run.journal.records
    ):
        run.emit(
            AttemptDiscarded(
                ts=datetime.now(UTC),
                task=last_incomplete.task,
                attempt_seq=last_incomplete.attempt_seq,
                reason="infra",
            )
        )
    stopped = RunStopped(
        ts=datetime.now(UTC), state="STOPPED_INFRA", reason="audit_provider_broken"
    )
    run.emit(stopped)
    return stopped


def reconcile_attempts(run: RunJournal, replay: ReplayState) -> None:
    transitions = {
        event.task: event
        for event in run.journal.records
        if isinstance(
            event,
            AttemptStarted
            | AttemptFailed
            | AttemptDiscarded
            | GatesPassed
            | Merged
            | MergeRecovered
            | TaskParked
            | TaskUnparked,
        )
    }
    for task in replay.tasks.tasks:
        event = transitions.get(task.id)
        if isinstance(event, AttemptFailed) and event.next_tier is None:
            run.emit(
                TaskParked(
                    ts=datetime.now(UTC), task=task.id, park_reason="attempts_exhausted"
                )
            )
        elif task.status in {"running", "auditing"}:
            run.emit(
                AttemptDiscarded(
                    ts=datetime.now(UTC),
                    task=task.id,
                    attempt_seq=task.attempt_seq,
                    reason="interrupted",
                )
            )
