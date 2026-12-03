"""Reconstruct run state from the plan and durable events."""

from collections import defaultdict, deque
from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field

from relay.state.events import (
    AttemptDiscarded,
    AttemptFailed,
    AttemptStarted,
    AuditDone,
    Event,
    GatesPassed,
    Merged,
    MergeRecovered,
    RunReset,
    RunResumed,
    RunStarted,
    RunStopped,
    TaskEvent,
    TaskParked,
    TaskUnparked,
    TestAmended,
)
from relay.state.models import InfraStopReason, RunState, Task, TaskList, TaskPlan


@dataclass
class ReplayState:
    tasks: TaskList
    run_id: str | None = None
    base_commit: str | None = None
    plan_hash: str | None = None
    run_state: RunState = "AWAITING_APPROVAL"
    last_stop_reason: InfraStopReason | None = None
    run_added_usd: float = 0.0
    audit_incomplete_streak: int = 0
    audit_test_hashes: dict[str, dict[str, str]] = field(default_factory=dict)
    run_reset: bool = False
    _run_done: bool = field(default=False, init=False, repr=False)

    def is_unfinished(self, *, current_run_exists: bool) -> bool:
        return current_run_exists and not (self._run_done or self.run_reset)

    def apply_event(self, event: Event) -> None:
        """Project one newly persisted event using the same rules as replay."""
        _apply_event(self, {task.id: task for task in self.tasks.tasks}, event)


def recompute_blocked(tasks: Iterable[Task]) -> None:
    """Refresh pending and blocked statuses after changes anywhere in the graph."""
    tasks = list(tasks)
    dependents: dict[str, list[str]] = defaultdict(list)
    parked: set[str] = set()
    for task in tasks:
        for dependency in task.depends_on:
            dependents[dependency].append(task.id)
        if task.status == "parked":
            parked.add(task.id)

    blocked = parked.copy()
    queue = deque(parked)
    while queue:
        for dependent in dependents[queue.popleft()]:
            if dependent not in blocked:
                blocked.add(dependent)
                queue.append(dependent)

    for task in tasks:
        if task.status in {"pending", "blocked"}:
            task.status = "blocked" if task.id in blocked else "pending"


def _apply_task_event(state: ReplayState, task: Task, event: TaskEvent) -> None:
    if isinstance(event, AttemptStarted):
        task.attempt_seq = event.attempt_seq
        task.status = "running"
    elif isinstance(event, GatesPassed):
        task.status = "auditing"
    elif isinstance(event, AttemptFailed):
        if event.tier == "standard":
            task.cycle_standard += 1
        else:
            task.cycle_escalated += 1
        if event.reason == "audit_rejected":
            task.audit_rejections += 1
        if event.next_tier is not None:
            task.tier = event.next_tier
        task.lessons.append(event.lesson)
        task.status = "pending"
    elif isinstance(event, AttemptDiscarded):
        task.status = "pending"
    elif isinstance(event, AuditDone):
        if event.outcome == "incomplete":
            state.audit_incomplete_streak += 1
        else:
            state.audit_incomplete_streak = 0
        if event.added_audit_tests:
            hashes = state.audit_test_hashes.setdefault(task.id, {})
            known_paths = {path.casefold(): path for path in task.audit_tests}
            for added in event.added_audit_tests:
                path = known_paths.setdefault(added.path.casefold(), added.path)
                if path not in hashes:
                    task.audit_tests.append(path)
                hashes[path] = added.sha256
    elif isinstance(event, Merged | MergeRecovered):
        task.status = "merged"
        task.park_reason = None
    elif isinstance(event, TaskParked):
        task.status = "parked"
        task.park_reason = event.park_reason
    elif isinstance(event, TaskUnparked):
        task.status = "pending"
        task.park_reason = None
        task.cycle_standard = 0
        task.cycle_escalated = 0
        task.audit_rejections = 0
        task.tier = event.initial_tier
        task.added_usd += event.added_usd
        if event.lesson:
            task.lessons.append(event.lesson)
    elif isinstance(event, TestAmended):
        known_paths = {path.casefold(): path for path in task.audit_tests}
        for change in event.changes:
            amended_path = known_paths.get(change.path.casefold())
            if amended_path is not None:
                state.audit_test_hashes[task.id][amended_path] = change.new_hash


def _apply_event(state: ReplayState, by_id: Mapping[str, Task], event: Event) -> None:
    if isinstance(event, RunStarted):
        state.run_id = event.run_id
        state.base_commit = event.base_commit
        state.plan_hash = event.plan_hash
        state.run_state = "RUNNING"
        for task in by_id.values():
            task.tier = event.initial_tier
    elif isinstance(event, RunResumed):
        state.run_state = "RUNNING"
        state.run_added_usd += event.added_usd
        if event.reset_audit_streak:
            state.audit_incomplete_streak = 0
    elif isinstance(event, RunStopped):
        state.run_state = event.state
        state.last_stop_reason = event.reason
        if event.state == "DONE":
            state._run_done = True
    elif isinstance(event, RunReset):
        state.run_reset = True
    elif isinstance(event, TaskEvent):
        event_task = by_id.get(event.task)
        if event_task is None:
            raise ValueError(
                f"Event {event.type} refers to unknown task {event.task!r}"
            )
        _apply_task_event(state, event_task, event)


def replay_events(plan: TaskList, events: Iterable[Event]) -> ReplayState:
    """Start from immutable plan fields and rebuild the mutable state in journal order."""
    plan_fields = set(TaskPlan.model_fields)
    tasks = [
        Task.model_validate(task.model_dump(include=plan_fields)) for task in plan.tasks
    ]
    state = ReplayState(TaskList(greenfield=plan.greenfield, tasks=tasks))
    by_id = {task.id: task for task in tasks}
    for event in events:
        _apply_event(state, by_id, event)

    recompute_blocked(tasks)
    return state
