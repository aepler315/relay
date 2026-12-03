"""Render run progress in an interactive terminal using durable event and cost data."""

from dataclasses import dataclass
from decimal import Decimal
from pathlib import Path
from re import fullmatch
from types import TracebackType
from typing import Self

from rich.console import Console, Group
from rich.live import Live
from rich.table import Table
from rich.text import Text

from relay.config import RelayConfig
from relay.ledger import LedgerSnapshot, read_ledger
from relay.state.events import (
    AttemptDiscarded,
    AttemptEvent,
    AttemptFailed,
    AuditDone,
    Event,
    RunStopped,
    TaskEvent,
    WarningEvent,
    read_events,
)
from relay.state.models import Task
from relay.state.replay import ReplayState


@dataclass(frozen=True, slots=True)
class _Progress:
    turn: int = 0
    tail_tokens: int | None = None
    last_tool: str | None = None


@dataclass(frozen=True, slots=True)
class _View:
    config: RelayConfig
    state: ReplayState
    run_dir: Path
    task: Task | None


def _money(spend: Decimal, cap: Decimal | float) -> str:
    return f"${spend:.4f} / ${cap:.4f}"


def _task_cap(config: RelayConfig, task: Task) -> Decimal:
    return Decimal(str(config.caps.task_usd)) + Decimal(str(task.added_usd))


def _session_spend(ledger: LedgerSnapshot, task: Task, *, audit: bool) -> Decimal:
    scope = "audit" if audit else "build"
    for call in reversed(ledger.calls):
        if (
            call.task == task.id
            and call.attempt == task.attempt_seq
            and call.scope == scope
        ):
            return ledger.spend(session_id=call.session_id)
    return Decimal(0)


def _event_line(event: Event) -> str:
    items = [event.ts.strftime("%H:%M:%S"), event.type]
    if isinstance(event, TaskEvent):
        items.append(event.task)
    if isinstance(event, AttemptEvent):
        items.append(f"a{event.attempt_seq}")
    if isinstance(event, AttemptFailed | AttemptDiscarded):
        items.append(event.reason)
    elif isinstance(event, RunStopped):
        items.append(event.state)
        if event.reason is not None:
            items.append(event.reason)
    elif isinstance(event, WarningEvent):
        items.append(event.code)
    elif isinstance(event, AuditDone):
        items.append(event.outcome)
    return "  ".join(items)


def _render(view: _View, progress: _Progress) -> Group:
    config, state, task = view.config, view.state, view.task
    ledger = read_ledger(view.run_dir / "ledger.jsonl")
    events = read_events(view.run_dir / "events.jsonl").records[-5:]
    costs: dict[str, Decimal] = {}
    for call in ledger.calls:
        if call.task is not None:
            costs[call.task] = costs.get(call.task, Decimal(0)) + call.charged_usd

    title = Text(f"Relay  {state.run_state}", style="bold")
    if state.run_state.startswith("STOPPED_") and state.last_stop_reason is not None:
        title.append(f"  {state.last_stop_reason}")

    summary = Table.grid(padding=(0, 2))
    run_cap = Decimal(str(config.caps.run_usd)) + Decimal(str(state.run_added_usd))
    summary.add_row("Run spend", _money(ledger.spend(), run_cap))
    if task is not None:
        summary.add_row(
            "Task spend",
            _money(costs.get(task.id, Decimal(0)), _task_cap(config, task)),
        )
        attempt_cap = (
            config.caps.escalated_attempt_usd
            if task.tier == "escalated"
            else config.caps.attempt_usd
        )
        summary.add_row(
            "Attempt spend",
            _money(_session_spend(ledger, task, audit=False), attempt_cap),
        )
        auditing = task.status == "auditing"
        if auditing:
            summary.add_row(
                "Audit spend",
                _money(_session_spend(ledger, task, audit=True), config.caps.audit_usd),
            )
        phase = "Audit" if auditing else "Build"
        turn_limit = (
            config.auditor.max_turns if auditing else config.guillotine.max_turns
        )
        summary.add_row(
            "Current attempt", Text(f"{task.id} a{task.attempt_seq} ({task.tier})")
        )
        summary.add_row(phase, f"Turn {progress.turn} / {turn_limit}")
        if progress.tail_tokens is not None:
            summary.add_row(
                "Tail tokens",
                f"{max(0, progress.tail_tokens):,} / {config.guillotine.tail_tokens:,}",
            )
        name = progress.last_tool
        if name is not None and fullmatch(r"[A-Za-z0-9_.-]{1,64}", name) is None:
            name = "(invalid tool name)"
        summary.add_row("Last tool", name or "-")

    event_lines = [
        Text(_event_line(event), no_wrap=True, overflow="ellipsis") for event in events
    ]
    table = Table(box=None, padding=(0, 1), collapse_padding=True)
    table.add_column("Task", no_wrap=True, overflow="ellipsis")
    table.add_column("Status", no_wrap=True)
    table.add_column("Park reason", no_wrap=True)
    table.add_column("Spend / cap", no_wrap=True, justify="right")
    for item in state.tasks.tasks:
        table.add_row(
            Text(item.id),
            item.status,
            item.park_reason or "-",
            _money(costs.get(item.id, Decimal(0)), _task_cap(config, item)),
        )
    return Group(
        title, summary, Text("Recent events (UTC)", style="bold"), *event_lines, table
    )


class RunDashboard:
    """Show progress at task and tool boundaries and leave the final frame visible."""

    def __init__(self, console: Console | None = None) -> None:
        self._console = console if console is not None else Console()
        self._live: Live | None = None
        self._view: _View | None = None
        self._attempt_key: tuple[str, int, str] | None = None
        self._progress = _Progress()

    def __enter__(self) -> Self:
        return self

    def __exit__(
        self,
        exc_type: type[BaseException] | None,
        exc_value: BaseException | None,
        traceback: TracebackType | None,
    ) -> None:
        if self._live is not None:
            self._live.stop()

    def update(
        self,
        config: RelayConfig,
        state: ReplayState,
        run_dir: Path,
        active_task: Task | None,
    ) -> None:
        if not self._console.is_terminal:
            return
        task = active_task
        if task is not None and task.status not in {"running", "auditing"}:
            task = None
        key = None if task is None else (task.id, task.attempt_seq, task.status)
        if key != self._attempt_key:
            self._attempt_key = key
            self._progress = _Progress(
                tail_tokens=0 if task is not None and task.status == "running" else None
            )
        self._view = _View(config, state, run_dir, task)
        self._refresh()

    def builder_progress(
        self, turn: int, tail_tokens: int, last_tool: str | None
    ) -> None:
        self._show_progress("running", _Progress(turn, tail_tokens, last_tool))

    def audit_progress(
        self, turn: int, tail_tokens: int | None, last_tool: str | None
    ) -> None:
        self._show_progress("auditing", _Progress(turn, tail_tokens, last_tool))

    def _show_progress(self, status: str, progress: _Progress) -> None:
        if self._attempt_key is not None and self._attempt_key[2] == status:
            self._progress = progress
            self._refresh()

    def _refresh(self) -> None:
        if self._view is None:
            return
        try:
            frame = _render(self._view, self._progress)
        except (OSError, ValueError):
            # The run machine independently validates its journals and handles I/O.
            frame = Group(Text("Relay dashboard data unavailable", style="yellow"))
        if self._live is None:
            self._live = Live(frame, console=self._console, auto_refresh=False)
            self._live.start(refresh=True)
        else:
            self._live.update(frame, refresh=True)
