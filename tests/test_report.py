from collections.abc import Iterator
from datetime import UTC, datetime
from pathlib import Path

import pytest
from test_lifecycle import _git, _seed_run
from test_lifecycle import repo as repo
from typer.testing import CliRunner

from relay.cli import app
from relay.ledger import LedgerRecord
from relay.state.events import (
    AttemptStarted,
    AuditDone,
    GatesPassed,
    Merged,
    RunReset,
    RunStarted,
    TaskParked,
    WarningEvent,
    append_event,
)
from relay.state.io import atomic_write_json
from relay.state.lock import repo_lock
from relay.state.models import Acceptance, CurrentRun, Task, TaskList

_NOW = datetime(2026, 1, 2, tzinfo=UTC)


@pytest.fixture
def run_dir(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    monkeypatch.chdir(tmp_path)
    relay = tmp_path / ".relay"
    tasks = [
        Task(
            id=f"T-{number}",
            kind="standard",
            title=title,
            spec_refs=["S-1"],
            description="Implement the feature.",
            target_files=["feature.py"],
            acceptance=Acceptance(test_files=[]),
        )
        for number, title in enumerate(("Merged feature", "Parked feature"), 1)
    ]
    atomic_write_json(relay / "tasks.json", TaskList(greenfield=False, tasks=tasks))
    current = CurrentRun(
        run_id="123abc",
        base_commit="initial",
        plan_hash="a" * 64,
        integration_branch="relay/integration",
    )
    directory = relay / "runs" / current.run_id
    events = directory / "events.jsonl"
    append_event(
        events,
        RunStarted(
            ts=_NOW,
            run_id=current.run_id,
            base_commit=current.base_commit,
            plan_hash=current.plan_hash,
            initial_tier="standard",
        ),
    )
    atomic_write_json(relay / "current_run.json", current)
    return directory


def test_report_uses_journal_task_status_and_shows_advisory_findings(
    run_dir: Path,
) -> None:
    events = run_dir / "events.jsonl"
    append_event(
        events,
        GatesPassed(
            ts=_NOW, task="T-1", attempt_seq=1, commit_sha="build", tree_sha="tree"
        ),
    )
    append_event(
        events,
        AuditDone(
            ts=_NOW,
            task="T-1",
            attempt_seq=1,
            outcome="accept",
            added_audit_tests=[],
            standing_findings=[],
        ),
    )
    append_event(
        events, Merged(ts=_NOW, task="T-1", attempt_seq=1, merge_commit_sha="merged")
    )
    append_event(events, TaskParked(ts=_NOW, task="T-2", park_reason="task_cap"))
    append_event(
        events,
        WarningEvent(ts=_NOW, code="audit_diff_truncated", detail="Diff bounded"),
    )
    atomic_write_json(
        run_dir / "attempts/T-1/1/audit_findings.json",
        {
            "schema_version": 1,
            "verdict": "reject",
            "outcome": "accept",
            "findings": [
                {
                    "severity": "advisory",
                    "refs": ["S-1"],
                    "claim": "Improve the example",
                    "evidence": {"kind": "test", "path": "test_example.py"},
                    "disqualification": None,
                    "log_path": None,
                },
                {
                    "severity": "advisory",
                    "refs": ["I-1"],
                    "claim": "Passing evidence",
                    "evidence": {"kind": "test", "path": "test_pass.py"},
                    "disqualification": "test_passed",
                    "log_path": None,
                },
            ],
        },
    )

    result = CliRunner().invoke(app, ["report"])

    assert result.exit_code == 0, result.output
    assert result.output.startswith("# Relay report")
    assert "## Merged tasks" in result.output
    assert "T-1" in result.output and "Merged feature" in result.output
    assert "## Parked tasks" in result.output
    assert "T-2" in result.output and "task_cap" in result.output
    assert "Improve the example" in result.output and "S-1" in result.output
    assert "Passing evidence" in result.output and "test_passed" in result.output
    assert "audit_diff_truncated" in result.output and "Diff bounded" in result.output


def test_report_reads_torn_journals_under_writer_lock_and_charges_once(
    tmp_path: Path,
    run_dir: Path,
) -> None:
    relay = tmp_path / ".relay"
    append_event(run_dir / "events.jsonl", RunReset(ts=_NOW))
    with (run_dir / "events.jsonl").open("ab") as stream:
        stream.write(b'{"type":"ATTEMPT')
    promotion = relay / "plan/promote.json"
    atomic_write_json(promotion, {"ignored": True})

    pending = LedgerRecord(
        call_id="builder-call",
        session_id="build",
        role="builder",
        scope="build",
        task="T-1",
        attempt=1,
        status="pending",
        reserved_usd=0.52,
        local_input_estimate=1,
    )
    settled = LedgerRecord.model_validate(
        dict(
            pending.model_dump(),
            status="settled",
            cost_usd=0.34,
            input=1,
            cached_input=0,
            cache_write=0,
            output=1,
        )
    )
    audit_pending = LedgerRecord(
        call_id="audit-call",
        session_id="audit",
        role="auditor",
        scope="audit",
        task="T-1",
        attempt=1,
        status="pending",
        reserved_usd=0.18,
        local_input_estimate=1,
    )
    ledger = run_dir / "ledger.jsonl"
    ledger.write_bytes(
        (
            "\n".join(
                record.model_dump_json() for record in (pending, settled, audit_pending)
            )
            + '\n{"role":'
        ).encode()
    )
    planning = LedgerRecord(
        call_id="plan-call",
        session_id="plan",
        role="mapper",
        scope="plan",
        status="pending",
        reserved_usd=0.01,
        local_input_estimate=1,
    )
    (relay / "plan/ledger.jsonl").write_text(
        planning.model_dump_json() + "\n", encoding="utf-8"
    )

    with repo_lock(tmp_path):
        lock = relay / "relay.lock"
        before = {
            path: path.read_bytes()
            for path in relay.rglob("*")
            if path != lock and path.is_file()
        }
        lock_mtime = lock.stat().st_mtime_ns
        result = CliRunner().invoke(app, ["report"])
        after = {
            path: path.read_bytes()
            for path in relay.rglob("*")
            if path != lock and path.is_file()
        }
        assert lock.stat().st_mtime_ns == lock_mtime

    assert result.exit_code == 0, result.output
    assert before == after
    assert "Plan promotion is pending" in result.output
    assert "RUN_RESET is pending" in result.output
    assert result.output.count("incomplete JSONL record") == 2
    assert any(
        "builder" in line and "$0.34" in line for line in result.output.splitlines()
    )
    assert any(
        "auditor" in line and "$0.18" in line for line in result.output.splitlines()
    )
    assert any(
        "mapper" in line and "$0.01" in line for line in result.output.splitlines()
    )
    assert "$0.52" not in result.output


def test_report_before_init_creates_no_state(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.chdir(tmp_path)

    result = CliRunner().invoke(app, ["report"])

    assert result.exit_code == 0, result.output
    assert "AWAITING_APPROVAL" in result.output
    assert not (tmp_path / ".relay").exists()


def test_report_identifies_leaks_while_a_verification_worktree_is_active(
    repo: Path,
) -> None:
    _seed_run(
        repo,
        AttemptStarted(ts=_NOW, task="T-1", attempt_seq=2, tier="standard"),
        GatesPassed(
            ts=_NOW, task="T-1", attempt_seq=2, commit_sha="build", tree_sha="tree"
        ),
    )
    worktrees = repo.with_name("project.relay-wt") / "123abc"
    active = worktrees / "T-1-a2-verify-3"
    leaked = worktrees / "T-1-a1-verify-2"
    for path in (active, leaked):
        _git(repo, "worktree", "add", "--detach", str(path), "relay/integration")
    _git(repo, "branch", "relay/123abc/T-1-a1", "relay/integration")

    result = CliRunner().invoke(app, ["report"])

    assert result.exit_code == 0, result.output
    assert "T-1-a2-verify-3" not in result.output
    assert "T-1-a1-verify-2" in result.output
    assert "Attempt branch cleanup pending for relay/123abc/T-1-a1" in result.output
    assert active.is_dir() and leaked.is_dir()
    assert "relay/123abc/T-1-a1" in _git(repo, "branch", "--list", "relay/*")


def test_report_tolerates_concurrent_removal_of_worktree_trash(
    repo: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    trash = repo.with_name("project.relay-wt") / "_trash"
    trash.mkdir(parents=True)
    iterdir = Path.iterdir

    def after_sweep(path: Path) -> Iterator[Path]:
        if path == trash:
            raise FileNotFoundError(path)
        return iterdir(path)

    monkeypatch.setattr(Path, "iterdir", after_sweep)

    result = CliRunner().invoke(app, ["report"])

    assert result.exit_code == 0, result.output
    assert "Worktree cleanup pending" not in result.output
