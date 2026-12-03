from datetime import UTC, datetime
from io import StringIO
from pathlib import Path

from rich.console import Console

from relay.config import RelayConfig
from relay.ledger import LedgerRecord
from relay.state.events import (
    AttemptStarted,
    RunResumed,
    RunStarted,
    RunStopped,
    WarningEvent,
    append_event,
    append_ledger_record,
)
from relay.state.models import Acceptance, Task, TaskList
from relay.state.replay import ReplayState
from relay.tui import RunDashboard


def _task(task_id: str) -> Task:
    return Task(
        id=task_id,
        kind="standard",
        title="Edit a file",
        description="Change a value",
        spec_refs=["S-1"],
        target_files=[f"{task_id}.txt"],
        acceptance=Acceptance(test_files=[]),
    )


def test_live_dashboard_shows_attempt_caps_and_recent_events(tmp_path: Path) -> None:
    config = RelayConfig.model_construct()
    task = _task("T-001")
    other = _task("T-002")
    state = ReplayState(TaskList(greenfield=False, tasks=[task, other]))
    now = datetime(2026, 12, 2, tzinfo=UTC)
    events_path = tmp_path / "events.jsonl"
    ledger_path = tmp_path / "ledger.jsonl"
    for event in (
        RunStarted(
            ts=now,
            run_id="abc123",
            base_commit="1" * 40,
            plan_hash="1" * 64,
            initial_tier="standard",
        ),
        RunStopped(ts=now, state="STOPPED_INFRA", reason="setup_failed"),
        RunResumed(ts=now, added_usd=2),
        AttemptStarted(ts=now, task=task.id, attempt_seq=2, tier="escalated"),
        WarningEvent(ts=now, code="output_truncated", detail="truncated"),
        WarningEvent(ts=now, code="preload_over_budget", detail="over budget"),
        WarningEvent(ts=now, code="audit_diff_truncated", detail="truncated diff"),
    ):
        append_event(events_path, event)
        state.apply_event(event)
    task.tier = "escalated"
    task.added_usd = 1
    for call_id, attempt, amount in (("old", 1, 0.25), ("new", 2, 0.375)):
        entry = LedgerRecord(
            session_id=call_id,
            role="builder_escalated",
            task=task.id,
            attempt=attempt,
            call_id=call_id,
            status="pending",
            scope="build",
            reserved_usd=amount,
            local_input_estimate=100,
        )
        append_ledger_record(ledger_path, entry.model_dump(mode="json"), events_path)

    output = StringIO()
    console = Console(file=output, force_terminal=True, color_system=None, width=90)
    with RunDashboard(console) as dashboard:
        dashboard.update(config, state, tmp_path, task)
        dashboard.builder_progress(3, 1_247, "edit_file")

    rendering = output.getvalue()
    for label in (
        "RUNNING",
        "T-001",
        "T-002",
        "running",
        "pending",
        "escalated",
        "Turn 3",
        "1,247 / 40,000",
        "edit_file",
        "$0.6250 / $37.0000",
        "$0.6250 / $13.0000",
        "$0.3750 / $4.0000",
        "RUN_RESUMED",
        "ATTEMPT_STARTED",
        "output_truncated",
        "preload_over_budget",
        "audit_diff_truncated",
    ):
        assert label in rendering
    assert "RUN_STARTED" not in rendering
    assert "setup_failed" not in rendering


def test_dashboard_is_quiet_when_redirected(tmp_path: Path) -> None:
    output = StringIO()
    console = Console(file=output, force_terminal=False)
    tasks = TaskList(greenfield=False, tasks=[])
    with RunDashboard(console) as dashboard:
        dashboard.update(
            RelayConfig.model_construct(), ReplayState(tasks), tmp_path, None
        )
        dashboard.builder_progress(1, 2, "get_tree")
    assert output.getvalue() == ""


def test_dashboard_replaces_builder_progress_when_audit_starts(tmp_path: Path) -> None:
    config = RelayConfig.model_construct()
    task = _task("T-001")
    task.status = "running"
    task.attempt_seq = 1
    state = ReplayState(TaskList(greenfield=False, tasks=[task]), run_state="RUNNING")
    output = StringIO()
    console = Console(file=output, force_terminal=True, color_system=None, width=90)
    with RunDashboard(console) as dashboard:
        dashboard.update(config, state, tmp_path, task)
        dashboard.builder_progress(3, 1_247, "edit_file")
        output.seek(0)
        output.truncate(0)

        task.status = "auditing"
        dashboard.update(config, state, tmp_path, task)
        dashboard.audit_progress(1, None, "submit_verdict")

    rendered_audit = output.getvalue()
    assert "Audit spend" in rendered_audit
    assert "Turn 1 / 6" in rendered_audit
    assert "submit_verdict" in rendered_audit
    assert "edit_file" not in rendered_audit
    assert "Tail tokens" not in rendered_audit
