"""Read run state and recovery notices without taking the writer lock."""

from dataclasses import dataclass
from decimal import Decimal
from os import fsdecode
from os import name as os_name
from pathlib import Path
from re import fullmatch

from relay.config import ProjectConfig, RelayConfig, WorktreeConfig, load_config
from relay.git_ops import git_checked
from relay.ledger import LedgerSnapshot, read_ledger
from relay.plan import plan_hash
from relay.recovery import owned_worktrees, provider_key_names
from relay.run_state import RunJournal, read_run
from relay.state.events import Event, TaskEvent, read_events
from relay.state.io import JournalRead
from relay.state.models import TaskList
from relay.state.replay import ReplayState, replay_events


def _leak_notices(
    root: Path,
    config: RelayConfig | None,
    run: RunJournal | None,
    replay: ReplayState | None,
) -> list[str]:
    worktree = WorktreeConfig() if config is None else config.worktree
    project = ProjectConfig() if config is None else config.project
    external = worktree.resolved_root(root)
    trash = external / "_trash"
    try:
        has_trash = any(trash.iterdir())
    except (FileNotFoundError, NotADirectoryError):
        has_trash = False
    notices = [f"Worktree cleanup pending in {trash}"] if has_trash else []
    if not (root / ".git").exists():
        return notices
    active_branches = {project.integration_branch}
    active_names: set[str] = set()
    if run is not None:
        active_branches.add(run.current.integration_branch)
        if run.unfinished and replay is not None:
            active_names.add(f"{run.current.run_id}/integration")
            for task in replay.tasks.tasks:
                if task.status in {"running", "auditing"}:
                    attempt = f"{run.current.run_id}/{task.id}-a{task.attempt_seq}"
                    active_names.add(attempt)
                    active_branches.add(f"relay/{attempt}")
    for path, branch in owned_worktrees(root, config):
        name = path.relative_to(external).as_posix()
        # Owned detached worktrees are either integration or per-blocker verification.
        if branch is None and path.name != "integration":
            name = name.rsplit("-verify", 1)[0]
        if name not in active_names:
            notices.append(f"Worktree cleanup pending at {path}")
    branches = git_checked(
        root,
        "for-each-ref",
        "--format=%(refname:strip=2)",
        "refs/heads/relay/",
        api_key_envs=() if config is None else provider_key_names(config),
    )
    if os_name == "nt":
        active_branches = {branch.casefold() for branch in active_branches}
    for name in map(fsdecode, branches.splitlines()):
        comparison = name.casefold() if os_name == "nt" else name
        if (
            fullmatch(r"relay/[0-9a-f]{6}/[^/]+-a[0-9]+", name)
            and comparison not in active_branches
        ):
            notices.append(f"Attempt branch cleanup pending for {name}")
    return notices


@dataclass(frozen=True)
class StatusSnapshot:
    run: RunJournal | None
    config: RelayConfig | None
    tasks: TaskList | None
    replay: ReplayState | None
    ledger: LedgerSnapshot | None
    planning_ledger: LedgerSnapshot
    planning_events: JournalRead[Event]
    notices: list[str]
    leak_notices: list[str]

    @property
    def state_line(self) -> str:
        state = "AWAITING_APPROVAL" if self.replay is None else self.replay.run_state
        reason = self.replay.last_stop_reason if self.replay is not None else None
        return f"Run state {state} ({reason})" if reason else f"Run state {state}"


def read_status(root: Path) -> StatusSnapshot:
    """Read a snapshot for unlocked commands, tolerating missing pre-init state."""
    relay_dir = root / ".relay"
    run = read_run(root)
    notices: list[str] = []
    promotion_pending = (relay_dir / "plan/promote.json").exists()
    if promotion_pending:
        notices.append("Plan promotion is pending recovery.")
    config = None
    config_invalid = False
    try:
        config = load_config(root)
    except FileNotFoundError:
        pass
    except ValueError:
        config_invalid = True
        notices.append(
            "Configure relay.toml to see spending caps and worktree notices."
        )
    try:
        tasks = TaskList.model_validate_json((relay_dir / "tasks.json").read_bytes())
    except FileNotFoundError:
        tasks = None
    if run is not None:
        if run.journal.trailing_truncation is not None:
            notices.append(run.journal.trailing_truncation.detail)
        if run.reset:
            notices.append("RUN_RESET is pending recovery.")
        elif run.done is not None and tasks is not None and not promotion_pending:
            try:
                spec = (relay_dir / "SPEC.md").read_bytes()
                invariants = (relay_dir / "INVARIANTS.md").read_bytes()
            except FileNotFoundError:
                pass
            else:
                if plan_hash(spec, invariants, tasks.tasks) != run.current.plan_hash:
                    # Keep the historical run on disk and display the new pending plan.
                    run = None
    replay = None
    if run is not None:
        if tasks is not None:
            task_ids = {task.id for task in tasks.tasks}
            if all(
                not isinstance(event, TaskEvent) or event.task in task_ids
                for event in run.journal.records
            ):
                replay = run.replay(tasks)
                tasks = replay.tasks
        if replay is None:
            replay = replay_events(
                TaskList(greenfield=False, tasks=[]),
                (
                    event
                    for event in run.journal.records
                    if not isinstance(event, TaskEvent)
                ),
            )
    ledger = read_ledger(run.directory / "ledger.jsonl") if run is not None else None
    if ledger is not None and ledger.trailing_truncation is not None:
        notices.append(ledger.trailing_truncation.detail)
    planning_ledger = read_ledger(relay_dir / "plan/ledger.jsonl")
    planning_events = read_events(relay_dir / "plan/events.jsonl")
    for journal in (planning_ledger, planning_events):
        if journal.trailing_truncation is not None:
            notices.append(journal.trailing_truncation.detail)
    leaks = [] if config_invalid else _leak_notices(root, config, run, replay)
    return StatusSnapshot(
        run,
        config,
        tasks,
        replay,
        ledger,
        planning_ledger,
        planning_events,
        notices,
        leaks,
    )


def status(root: Path) -> list[str]:
    """Read the task table, costs, and recovery notices without taking the lock."""
    snapshot = read_status(root)
    config = snapshot.config
    tasks = snapshot.tasks
    ledger = snapshot.ledger
    messages = [snapshot.state_line, *snapshot.notices]
    if config is not None:
        added = 0.0 if snapshot.replay is None else snapshot.replay.run_added_usd
        spend = Decimal(0) if ledger is None else ledger.spend()
        cap = Decimal(str(config.caps.run_usd)) + Decimal(str(added))
        messages.append(f"Run spend ${spend:.2f} / ${cap:.2f}")
    if tasks is not None:
        messages.append("Task  Status  Park reason  Spend / cap")
        for task in tasks.tasks:
            spend = Decimal(0) if ledger is None else ledger.spend(task=task.id)
            cap_text = (
                "unknown"
                if config is None
                else f"${Decimal(str(config.caps.task_usd)) + Decimal(str(task.added_usd)):.2f}"
            )
            messages.append(
                f"{task.id}  {task.status}  {task.park_reason or '-'}  ${spend:.2f} / {cap_text}"
            )
    messages.extend(snapshot.leak_notices)
    return messages
