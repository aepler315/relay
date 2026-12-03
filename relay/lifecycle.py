"""Approve, start, continue, and reset Relay runs."""

from __future__ import annotations

from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import UTC, datetime
from math import isfinite
from os import fsdecode
from os import name as os_name
from pathlib import Path
from secrets import token_hex
from typing import TYPE_CHECKING

from relay.budget import estimate_approval_budget
from relay.config import RelayConfig, load_config
from relay.git_ops import (
    git,
    git_checked,
    registered_worktrees,
    tracked_head_paths,
    tracked_tree_paths,
)
from relay.ledger import Ledger
from relay.machine import ProviderFactory, run_task_loop
from relay.plan import make_approval, plan_hash, validate_plan
from relay.promotion import finish_plan_promotion
from relay.prompts.builder import load_builder_prefix
from relay.recovery import (
    clean_worktrees,
    integration_ref,
    merged_task_ids,
    provider_key_names,
    reconcile_attempts,
    reconcile_audit,
    recover_merges,
    restore_integration,
    sweep,
)
from relay.run_state import (
    RunJournal,
    clear_audit_test_files,
    read_run,
    read_tasks,
    read_verified_tests,
    write_task_projection,
)
from relay.state.events import (
    RunReset,
    RunResumed,
    RunStarted,
    RunStopped,
    TaskUnparked,
)
from relay.state.io import JournalRead, atomic_write_json
from relay.state.lock import repo_lock
from relay.state.models import Approval, CurrentRun, TaskList, Tier
from relay.state.replay import ReplayState, replay_events
from relay.tools.paths import PathPolicy

if TYPE_CHECKING:
    from relay.tui import RunDashboard


@dataclass(frozen=True)
class _Plan:
    tasks: TaskList
    spec: bytes
    invariants: bytes

    @classmethod
    def read(cls, root: Path) -> _Plan:
        return cls(
            read_tasks(root),
            (root / ".relay/SPEC.md").read_bytes(),
            (root / ".relay/INVARIANTS.md").read_bytes(),
        )

    @property
    def digest(self) -> str:
        return plan_hash(self.spec, self.invariants, self.tasks.tasks)


def _initial_tier(config: RelayConfig) -> Tier:
    return "standard" if config.retries.fresh_attempts else "escalated"


def _head_for_run(root: Path, config: RelayConfig) -> str:
    keys = provider_key_names(config)
    result = git(root, "rev-parse", "--verify", "HEAD^{commit}", api_key_envs=keys)
    if result.returncode:
        raise ValueError(
            "HEAD does not resolve to a commit. Create an initial commit before running Relay."
        )
    require_available_integration_branch(root, config.project.integration_branch, keys)
    return result.stdout.decode("ascii").strip()


def require_available_integration_branch(
    root: Path, integration: str, api_key_envs: tuple[str, ...]
) -> None:
    """Reject a branch checked out in any worktree of the repository."""
    if any(
        branch is not None
        and (
            branch.casefold() == integration.casefold()
            if os_name == "nt"
            else branch == integration
        )
        for branch in registered_worktrees(root, api_key_envs=api_key_envs).values()
    ):
        raise ValueError(
            f"Integration branch {integration} is checked out. Switch that checkout to another branch."
        )


def _integration_tip(root: Path, config: RelayConfig) -> str | None:
    ref = integration_ref(config)
    result = git_checked(
        root,
        "for-each-ref",
        "--format=%(refname)%00%(objectname)%00%(symref)",
        ref,
        api_key_envs=provider_key_names(config),
    )
    for line in result.splitlines():
        name, sha, symbolic = line.split(b"\0")
        if fsdecode(name) == ref:
            if symbolic:
                raise ValueError(f"Integration branch must be a literal branch: {ref}")
            return sha.decode("ascii")
    return None


def _read_approval(root: Path, digest: str) -> Approval:
    try:
        approval = Approval.model_validate_json(
            (root / ".relay/approval.json").read_bytes()
        )
    except FileNotFoundError as exc:
        raise ValueError(
            "The plan has no approval. Run `relay approve` first."
        ) from exc
    if approval.plan_hash != digest:
        raise ValueError(
            "The current plan differs from its approval. Run `relay approve` first."
        )
    return approval


def _verify_tests(
    root: Path, tasks: TaskList, approval: Approval, replay: ReplayState | None = None
) -> None:
    for task in tasks.tasks:
        if replay is None and task.audit_tests:
            task = task.model_copy(update={"audit_tests": []})
        hashes = {} if replay is None else replay.audit_test_hashes.get(task.id, {})
        read_verified_tests(root, task, approval, hashes)


def _finish_reset(root: Path, config: RelayConfig, run: RunJournal) -> None:
    for warning in clean_worktrees(root, config, run_id=run.current.run_id) + sweep(
        root, config, run
    ):
        run.emit(warning)
    tasks = read_tasks(root)
    clear_audit_test_files(root, tasks.tasks)
    tasks = replay_events(tasks, ()).tasks
    for task in tasks.tasks:
        task.tier = _initial_tier(config)
    write_task_projection(root, tasks)
    (root / ".relay/current_run.json").unlink(missing_ok=True)


def roll_forward_reset(
    root: Path, config: RelayConfig | None, run: RunJournal | None
) -> bool:
    """Finish a pending run reset while holding the repository lock."""
    if run is None or not run.reset:
        return False
    if config is None:
        raise ValueError("RUN_RESET recovery requires a valid relay.toml.")
    _finish_reset(root, config, run)
    return True


@contextmanager
def _mutating(root: Path) -> Iterator[tuple[RelayConfig, RunJournal | None]]:
    with repo_lock(root):
        finish_plan_promotion(root)
        config = load_config(root)
        run = read_run(root)
        if roll_forward_reset(root, config, run):
            run = None
        yield config, run


def _validate_plan_against(
    root: Path,
    plan: _Plan,
    config: RelayConfig,
    *,
    base: str | None = None,
) -> None:
    policy = PathPolicy(
        root,
        protected_paths=config.policy.protected_paths,
        runner_config_paths=config.policy.runner_config_paths,
    )
    keys = provider_key_names(config)
    validate_plan(
        plan.tasks,
        plan.spec.decode("utf-8-sig"),
        plan.invariants.decode("utf-8-sig"),
        policy,
        tracked_paths=tracked_head_paths(root, api_key_envs=keys)
        if base is None
        else tracked_tree_paths(root, base, api_key_envs=keys),
        acceptance_root=root / ".relay/acceptance" if base is None else None,
    )


def approve(root: Path) -> list[str]:
    """Validate the live plan, display estimates, and authorize each test file."""
    with _mutating(root) as (config, run):
        if run is not None and run.unfinished:
            raise ValueError(
                "An unfinished run exists. Complete it or run `relay reset` before approving another plan."
            )
        plan = _Plan.read(root)
        _validate_plan_against(root, plan, config)
        approval = make_approval(
            plan.spec, plan.invariants, plan.tasks.tasks, root / ".relay/acceptance"
        )
        result = git(
            root,
            "rev-parse",
            "--verify",
            "HEAD^{commit}",
            api_key_envs=provider_key_names(config),
        )
        head = result.stdout.decode("ascii").strip() if result.returncode == 0 else None
        estimate = estimate_approval_budget(
            config,
            repo=root,
            relay_dir=root / ".relay",
            head=head,
            tasks=plan.tasks.tasks,
        )
        messages = [*(f"{task.id}  {task.title}" for task in plan.tasks.tasks)]
        messages.extend(
            f"{name}  {role.provider}/{role.model}" for name, role in config.roles
        )
        messages.append(
            f"Worst-case uncached cost range ${estimate.uncached_min_usd:.2f} to ${estimate.uncached_max_usd:.2f}"
        )
        messages.extend(f"caps.{name}  ${cap:.2f}" for name, cap in config.caps)
        messages.extend(f"Warning: {warning}" for warning in estimate.warnings)
        atomic_write_json(root / ".relay/approval.json", approval)
        messages.append("Approved the live plan.")
        return messages


def _new_run(
    root: Path,
    config: RelayConfig,
    plan: _Plan,
    approval: Approval,
    head: str,
    previous: RunJournal | None,
    *,
    allow_diverged_integration: bool,
    provider_factory: ProviderFactory | None,
    dashboard: RunDashboard | None,
) -> RunStopped:
    tip = _integration_tip(root, config)
    if tip is not None and tip != head and not allow_diverged_integration:
        raise ValueError(
            "The integration branch points somewhere other than HEAD used by the plan. Use `--allow-diverged-integration` to start from its tip."
        )
    base = tip or head
    _validate_plan_against(root, plan, config, base=base)
    if tip is None:
        git_checked(
            root,
            "update-ref",
            "--no-deref",
            integration_ref(config),
            base,
            "0" * len(base),
            api_key_envs=provider_key_names(config),
        )
    warnings = clean_worktrees(root, config) + sweep(root, config, previous)
    clear_audit_test_files(root, plan.tasks.tasks)
    relay_dir = root / ".relay"
    while True:
        run_id = token_hex(3)
        directory = relay_dir / "runs" / run_id
        if (
            not directory.exists()
            and not (config.worktree.resolved_root(root) / run_id).exists()
        ):
            break
    current = CurrentRun(
        run_id=run_id,
        base_commit=base,
        integration_branch=config.project.integration_branch,
        plan_hash=approval.plan_hash,
    )
    run = RunJournal(current, directory, JournalRead([]))
    started = RunStarted(
        ts=datetime.now(UTC),
        run_id=run_id,
        base_commit=base,
        plan_hash=approval.plan_hash,
        initial_tier=_initial_tier(config),
    )
    write_task_projection(root, replay_events(plan.tasks, [started]).tasks)
    directory.mkdir(parents=True)
    run.emit(started)
    for warning in warnings:
        run.emit(warning)
    prefix = load_builder_prefix(relay_dir, directory, config)
    atomic_write_json(relay_dir / "current_run.json", current)
    return run_task_loop(
        root,
        config,
        current,
        approval,
        run.replay(plan.tasks),
        prefix,
        provider_factory=provider_factory,
        dashboard=dashboard,
    )


def run(
    root: Path,
    *,
    allow_diverged_integration: bool = False,
    provider_factory: ProviderFactory | None = None,
    dashboard: RunDashboard | None = None,
) -> RunStopped:
    """Start the approved plan, continue its unfinished run, or report completion."""
    with _mutating(root) as (config, active):
        head = _head_for_run(root, config)
        plan = _Plan.read(root)
        digest = plan.digest
        if active is not None and active.unfinished:
            return _resume_run(
                root,
                config,
                plan,
                active,
                added_usd=0.0,
                provider_factory=provider_factory,
                dashboard=dashboard,
            )
        approval = _read_approval(root, digest)
        _verify_tests(root, plan.tasks, approval)
        if (
            active is not None
            and active.current.plan_hash == digest
            and (done := active.done) is not None
        ):
            return done
        return _new_run(
            root,
            config,
            plan,
            approval,
            head,
            active,
            allow_diverged_integration=allow_diverged_integration,
            provider_factory=provider_factory,
            dashboard=dashboard,
        )


def _addition(amount: float | None, flag: str) -> float:
    if amount is None:
        return 0.0
    if not isfinite(amount) or amount <= 0:
        raise ValueError(f"{flag} must be finite and greater than zero.")
    return amount


def _require_unfinished(run: RunJournal | None) -> RunJournal:
    if run is None or not run.unfinished:
        raise ValueError("There is no unfinished Relay run.")
    return run


def _verify_run_plan(config: RelayConfig, plan: _Plan, run: RunJournal) -> None:
    if plan.digest != run.current.plan_hash:
        raise ValueError(
            "The plan changed during an unfinished run. Restore the approved plan or run `relay reset`."
        )
    if config.project.integration_branch != run.current.integration_branch:
        raise ValueError(
            "project.integration_branch changed during the run. Restore it or run `relay reset`."
        )


def _resume_run(
    root: Path,
    config: RelayConfig,
    plan: _Plan,
    run: RunJournal,
    *,
    added_usd: float,
    provider_factory: ProviderFactory | None,
    dashboard: RunDashboard | None,
) -> RunStopped:
    _verify_run_plan(config, plan, run)
    replay = run.replay(plan.tasks)
    approval = _read_approval(root, run.current.plan_hash)
    Ledger(run.directory / "ledger.jsonl", config).snapshot()
    reset_streak = (
        replay.run_state == "STOPPED_INFRA"
        and replay.last_stop_reason == "audit_provider_broken"
    )
    recover_merges(root, config, run, replay)
    audit_stop = reconcile_audit(root, config, run, run.replay(plan.tasks))
    if audit_stop is None:
        reconcile_attempts(run, run.replay(plan.tasks))
    replay = run.replay(plan.tasks)
    write_task_projection(root, replay.tasks)
    for warning in clean_worktrees(
        root, config, run_id=run.current.run_id, keep_integration=True
    ):
        run.emit(warning)
    if audit_stop is not None:
        return audit_stop
    _verify_tests(root, replay.tasks, approval, replay)
    prefix = load_builder_prefix(root / ".relay", run.directory, config)
    integration = restore_integration(root, config, run)
    for warning in sweep(root, config, run):
        run.emit(warning)
    run.emit(
        RunResumed(
            ts=datetime.now(UTC), added_usd=added_usd, reset_audit_streak=reset_streak
        )
    )
    return run_task_loop(
        root,
        config,
        run.current,
        approval,
        run.replay(plan.tasks),
        prefix,
        provider_factory=provider_factory,
        integration=integration,
        dashboard=dashboard,
    )


def resume(
    root: Path,
    *,
    add_usd: float | None = None,
    provider_factory: ProviderFactory | None = None,
    dashboard: RunDashboard | None = None,
) -> RunStopped:
    """Reconcile an unfinished run and continue within its effective run budget."""
    added = _addition(add_usd, "--add-usd")
    with _mutating(root) as (config, active):
        run = _require_unfinished(active)
        _head_for_run(root, config)
        return _resume_run(
            root,
            config,
            _Plan.read(root),
            run,
            added_usd=added,
            provider_factory=provider_factory,
            dashboard=dashboard,
        )


def reset(root: Path, *, confirm: Callable[[], bool]) -> tuple[str, ...] | None:
    """Durably abandon the current run while keeping its integration commits."""
    with _mutating(root) as (config, run):
        if run is None or not confirm():
            return None
        run.emit(RunReset(ts=datetime.now(UTC)))
        merged = merged_task_ids(root, config, run)
        _finish_reset(root, config, run)
        return merged


def unpark(
    root: Path,
    task_id: str,
    *,
    lesson: str = "",
    add_task_usd: float | None = None,
    escalated: bool = False,
) -> list[str]:
    """Start a new retry cycle for a parked task and optionally raise its cap."""
    added = _addition(add_task_usd, "--add-task-usd")
    with _mutating(root) as (config, active):
        run = _require_unfinished(active)
        plan = _Plan.read(root)
        _verify_run_plan(config, plan, run)
        replay = run.replay(plan.tasks)
        task = next((task for task in replay.tasks.tasks if task.id == task_id), None)
        if task is None or task.status != "parked":
            raise ValueError(
                f"Task {task_id} must be parked before it can be unparked."
            )
        if escalated and config.retries.escalated_attempts == 0:
            raise ValueError(
                "--escalated requires retries.escalated_attempts greater than zero."
            )
        warnings = (
            [
                f"Warning: {task.id} is parked at its task cap. Use `--add-task-usd` to raise its budget."
            ]
            if task.park_reason == "task_cap" and add_task_usd is None
            else []
        )
        run.emit(
            TaskUnparked(
                ts=datetime.now(UTC),
                task=task.id,
                lesson=lesson,
                added_usd=added,
                initial_tier="escalated" if escalated else _initial_tier(config),
            )
        )
        write_task_projection(root, run.replay(plan.tasks).tasks)
        return [*warnings, f"Unparked {task.id}."]
