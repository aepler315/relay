from collections.abc import Callable
from datetime import UTC, datetime
from hashlib import sha256
from pathlib import Path
from shutil import rmtree
from subprocess import run as subprocess_run
from sys import executable

import pytest
import tomli_w
from typer.testing import CliRunner, Result

from relay.cli import app
from relay.state.events import (
    AttemptDiscarded,
    AttemptFailed,
    AttemptStarted,
    DecisionNoted,
    Event,
    MergeRecovered,
    RunReset,
    RunResumed,
    RunStarted,
    RunStopped,
    TaskParked,
    append_event,
    read_events,
)
from relay.state.io import atomic_write_json
from relay.state.models import Acceptance, Approval, CurrentRun, Task, TaskList

_TEST = "tests/acceptance/test_feature.py"
_NOW = datetime(2026, 1, 2, 0, 1, tzinfo=UTC)


@pytest.fixture
def repo(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    root = tmp_path / "project"
    root.mkdir()
    monkeypatch.chdir(root)
    _git(root, "init", "--quiet", "--initial-branch=main")
    _git(root, "config", "user.name", "Relay")
    _git(root, "config", "user.email", "relay@example.test")
    (root / "feature.py").write_text("value = 1\n", encoding="utf-8")
    _git(root, "add", "feature.py")
    _git(root, "commit", "-qm", "Initial commit")
    role = {"provider": "fake", "model": "offline", "max_output_tokens": 100}
    config = {
        "gates": {"commands": {"check": [executable, "-c", "pass"]}},
        "tests": {"single": [executable, "-c", "pass", "{path}"]},
        "providers": {"fake": {"kind": "fake", "api_key_env": "FAKE_KEY"}},
        "roles": dict.fromkeys(
            ["mapper", "architect", "builder", "builder_escalated", "auditor"], role
        ),
        "prices": {
            "offline": {
                "input": 1.0,
                "cached_input": 0.0,
                "cache_write": 2.0,
                "output": 50_000.0,
            }
        },
        "retries": {"fresh_attempts": 1, "escalated_attempts": 0},
    }
    (root / "relay.toml").write_text(tomli_w.dumps(config), encoding="utf-8")
    _write_plan(root)
    return root


def _cli(*arguments: str) -> Result:
    return CliRunner().invoke(app, list(arguments), color=False)


def _git(root: Path, *arguments: str) -> str:
    return subprocess_run(
        ["git", *arguments], cwd=root, check=True, capture_output=True, text=True
    ).stdout.strip()


def _tasks(root: Path) -> TaskList:
    return TaskList.model_validate_json((root / ".relay/tasks.json").read_bytes())


def _write_plan(root: Path, *, test: str = _TEST, dependent: bool = False) -> None:
    relay = root / ".relay"
    tasks = [
        Task(
            id="T-1",
            kind="standard",
            title="Feature",
            description="Implement the feature.",
            spec_refs=["S-1"],
            target_files=["feature.py"],
            acceptance=Acceptance(test_files=[test]),
        )
    ]
    if dependent:
        tasks.append(
            Task(
                id="T-2",
                kind="standard",
                title="Dependent feature",
                description="Extend the feature.",
                spec_refs=["S-1"],
                target_files=["feature.py"],
                acceptance=Acceptance(
                    test_files=["tests/acceptance/test_dependent.py"]
                ),
                depends_on=["T-1"],
            )
        )
    for task in tasks:
        staged = relay / "acceptance" / task.id / task.acceptance.test_files[0]
        staged.parent.mkdir(parents=True, exist_ok=True)
        staged.write_bytes(b"assert True\n")
    (relay / "SPEC.md").write_bytes(b"S-1 Feature\n")
    (relay / "INVARIANTS.md").write_bytes(b"I-1 Preserve existing behavior\n")
    atomic_write_json(relay / "tasks.json", TaskList(greenfield=False, tasks=tasks))


def _seed_run(root: Path, *event_records: Event) -> Path:
    result = _cli("approve")
    assert result.exit_code == 0, result.output
    relay = root / ".relay"
    approval = Approval.model_validate_json((relay / "approval.json").read_bytes())
    head = _git(root, "rev-parse", "HEAD")
    _git(root, "branch", "relay/integration", head)
    current = CurrentRun(
        run_id="123abc",
        base_commit=head,
        integration_branch="relay/integration",
        plan_hash=approval.plan_hash,
    )
    events = relay / "runs" / current.run_id / "events.jsonl"
    append_event(
        events,
        RunStarted(
            ts=_NOW,
            run_id=current.run_id,
            base_commit=head,
            plan_hash=approval.plan_hash,
            initial_tier="standard",
        ),
    )
    for event in event_records:
        append_event(events, event)
    atomic_write_json(relay / "current_run.json", current)
    return events


def test_approve_records_exact_bytes_and_warns_for_both_builder_tiers_and_audit(
    repo: Path,
) -> None:
    result = _cli("approve")

    assert result.exit_code == 0, result.output
    assert "T-1" in result.output
    warnings = [
        line for line in result.output.splitlines() if line.startswith("Warning")
    ]
    for cap in ("attempt_usd", "escalated_attempt_usd", "audit_usd"):
        assert any(f"caps.{cap}" in line for line in warnings)
    assert "uncached" in result.output.lower()
    approval = Approval.model_validate_json(
        (repo / ".relay/approval.json").read_bytes()
    )
    assert approval.test_hashes == {
        "T-1": {_TEST: sha256(b"assert True\n").hexdigest()}
    }


def test_done_run_is_noop_then_changed_approval_starts_a_clean_run(repo: Path) -> None:
    events = _seed_run(repo, RunStopped(ts=_NOW, state="DONE", reason=None))
    before = events.read_bytes()
    assert _cli("run").exit_code == 0
    assert events.read_bytes() == before
    assert not repo.with_name("project.relay-wt").exists()

    _write_plan(repo, test="tests/acceptance/test_next.py")
    assert _cli("approve").exit_code == 0
    _cli("run")

    current = CurrentRun.model_validate_json(
        (repo / ".relay/current_run.json").read_bytes()
    )
    assert current.run_id != "123abc"
    assert not (repo / ".relay/acceptance/T-1" / _TEST).exists()
    assert _tasks(repo).tasks[0].park_reason == "acceptance_already_passes"
    assert events.read_bytes() == before


def test_unfinished_run_declines_approve_and_plan_or_branch_change(repo: Path) -> None:
    events = _seed_run(repo)
    before = events.read_bytes()
    approval = _cli("approve")
    assert approval.exit_code != 0
    assert "relay reset" in approval.output

    spec = repo / ".relay/SPEC.md"
    original = spec.read_bytes()
    spec.write_bytes(original + b"S-2 New behavior\n")
    result = _cli("run")
    assert result.exit_code != 0
    assert "relay reset" in result.output
    spec.write_bytes(original)
    config = repo / "relay.toml"
    config.write_bytes(
        config.read_bytes() + b'\n[project]\nintegration_branch = "relay/changed"\n'
    )
    result = _cli("resume")
    assert result.exit_code != 0
    assert "integration_branch" in result.output
    assert events.read_bytes() == before


def test_run_requires_initial_commit_and_unchecked_integration_branch(
    repo: Path,
) -> None:
    assert _cli("approve").exit_code == 0
    _git(repo, "checkout", "--orphan", "unborn")
    missing = _cli("run")
    assert missing.exit_code != 0
    assert "initial commit" in missing.output
    _git(repo, "checkout", "main")
    _git(repo, "branch", "relay/integration")
    checkout = repo.with_name("integration-checkout")
    _git(repo, "worktree", "add", str(checkout), "relay/integration")
    checked_out = _cli("run")
    assert checked_out.exit_code != 0
    assert "checked out" in checked_out.output
    assert not (repo / ".relay/current_run.json").exists()


def test_diverged_base_collision_preserves_live_acceptance_files(repo: Path) -> None:
    assert _cli("approve").exit_code == 0
    _git(repo, "checkout", "-b", "relay/integration")
    collision = repo / _TEST.upper()
    collision.parent.mkdir(parents=True)
    collision.write_bytes(b"committed test\n")
    _git(repo, "add", _TEST.upper())
    _git(repo, "commit", "-qm", "Test previously landed on integration")
    _git(repo, "checkout", "main")
    orphan = repo / ".relay/acceptance/T-1/audit.py"
    orphan.write_bytes(b"prior audit test\n")
    refused = _cli("run")
    assert refused.exit_code != 0
    assert "--allow-diverged-integration" in refused.output
    explicitly_allowed = _cli("run", "--allow-diverged-integration")
    assert explicitly_allowed.exit_code != 0
    assert "already tracked" in explicitly_allowed.output
    assert orphan.read_bytes() == b"prior audit test\n"
    assert not (repo / ".relay/current_run.json").exists()


def test_resume_parks_final_failure_and_records_interrupted_attempt_before_hash_check(
    repo: Path,
) -> None:
    _write_plan(repo, dependent=True)
    events = _seed_run(
        repo,
        AttemptStarted(ts=_NOW, task="T-1", attempt_seq=1, tier="standard"),
        AttemptFailed(
            ts=_NOW,
            task="T-1",
            attempt_seq=1,
            tier="standard",
            next_tier=None,
            reason="empty_diff",
            lesson="empty_diff",
        ),
        AttemptStarted(ts=_NOW, task="T-2", attempt_seq=1, tier="standard"),
    )
    staged = repo / ".relay/acceptance/T-1" / _TEST
    staged.write_bytes(b"staged bytes changed\n")

    result = _cli("resume")

    assert result.exit_code != 0
    assert "relay amend-test T-1" in result.output
    records = read_events(events).records
    assert isinstance(records[-2], TaskParked)
    assert isinstance(records[-1], AttemptDiscarded)
    assert [task.status for task in _tasks(repo).tasks] == ["parked", "blocked"]


def test_resume_ignores_amendment_trailer_and_backfills_merged_decision_once(
    repo: Path,
) -> None:
    events = _seed_run(
        repo,
        AttemptStarted(ts=_NOW, task="T-1", attempt_seq=1, tier="standard"),
        DecisionNoted(
            ts=_NOW,
            task="T-1",
            attempt_seq=1,
            text="Keep the old API",
            files=["feature.py"],
        ),
    )
    _git(repo, "checkout", "relay/integration")
    trailers = "Relay-Run: 123abc\nRelay-Task: T-1\nRelay-Attempt: 1"
    _git(repo, "commit", "--allow-empty", "-qm", f"Actual task merge\n\n{trailers}")
    merged_commit = _git(repo, "rev-parse", "HEAD")
    _git(
        repo,
        "commit",
        "--allow-empty",
        "-qm",
        f"A later amendment\n\n{trailers}\nRelay-Amend: true",
    )
    _git(repo, "checkout", "main")

    result = _cli("resume")

    assert result.exit_code == 0, result.output
    record = next(
        event
        for event in read_events(events).records
        if isinstance(event, MergeRecovered)
    )
    assert record.merge_commit_sha == merged_commit
    assert (repo / ".relay/DECISIONS.md").read_text(
        encoding="utf-8"
    ) == "- [2026-01-02][T-1] Keep the old API (feature.py)\n"
    assert _cli("run").exit_code == 0
    assert (repo / ".relay/DECISIONS.md").read_text(encoding="utf-8").count(
        "Keep the old API"
    ) == 1


@pytest.mark.parametrize("amount", ["0", "-1", "nan", "inf"])
def test_resume_rejects_invalid_budget(repo: Path, amount: str) -> None:
    events = _seed_run(repo)
    before = events.read_bytes()
    result = _cli("resume", f"--add-usd={amount}")
    assert result.exit_code != 0
    assert "--add-usd" in result.output
    assert events.read_bytes() == before


def test_resume_records_addition_and_audit_reset_for_later_replays(repo: Path) -> None:
    events = _seed_run(
        repo,
        TaskParked(ts=_NOW, task="T-1", park_reason="task_cap"),
        RunStopped(ts=_NOW, state="STOPPED_INFRA", reason="audit_provider_broken"),
    )
    _cli("resume", "--add-usd", "5")
    _cli("resume")

    records = [
        record
        for record in read_events(events).records
        if isinstance(record, RunResumed)
    ]
    assert [(record.added_usd, record.reset_audit_streak) for record in records] == [
        (5.0, True),
        (0.0, False),
    ]
    assert "$40.00" in _cli("status").output


def test_resume_prunes_missing_integration_worktree(repo: Path) -> None:
    events = _seed_run(repo, TaskParked(ts=_NOW, task="T-1", park_reason="task_cap"))
    integration = repo.with_name("project.relay-wt") / "123abc" / "integration"
    _git(repo, "worktree", "add", "--detach", str(integration), "relay/integration")
    assert integration.resolve().is_relative_to(repo.parent.resolve())
    rmtree(integration)

    _cli("resume")

    assert any(isinstance(event, RunResumed) for event in read_events(events).records)
    assert "integration" not in _git(repo, "worktree", "list", "--porcelain")


def test_reset_reports_git_merge_that_precedes_event_append(repo: Path) -> None:
    _seed_run(repo, AttemptStarted(ts=_NOW, task="T-1", attempt_seq=1, tier="standard"))
    _git(repo, "checkout", "relay/integration")
    trailers = "Relay-Run: 123abc\nRelay-Task: T-1\nRelay-Attempt: 1"
    _git(repo, "commit", "--allow-empty", "-qm", f"Actual task merge\n\n{trailers}")
    merged_commit = _git(repo, "rev-parse", "HEAD")
    _git(repo, "checkout", "main")

    result = _cli("reset", "--yes")

    assert result.exit_code == 0, result.output
    assert "T-1" in result.output
    assert _git(repo, "rev-parse", "relay/integration") == merged_commit


def test_unpark_requires_parked_status_and_enabled_escalation(repo: Path) -> None:
    events = _seed_run(repo)
    assert "parked" in _cli("unpark", "T-1").output
    append_event(events, TaskParked(ts=_NOW, task="T-1", park_reason="task_cap"))
    assert "escalated_attempts" in _cli("unpark", "T-1", "--escalated").output
    assert "--add-task-usd" in _cli("unpark", "T-1", "--add-task-usd=nan").output
    config = repo / "relay.toml"
    config.write_bytes(
        config.read_bytes().replace(
            b"escalated_attempts = 0", b"escalated_attempts = 1"
        )
    )
    result = _cli(
        "unpark", "T-1", "--escalated", "--add-task-usd", "2.5", "--lesson", "Try again"
    )
    assert result.exit_code == 0, result.output
    task = _tasks(repo).tasks[0]
    assert (task.status, task.tier, task.added_usd, task.lessons) == (
        "pending",
        "escalated",
        2.5,
        ["Try again"],
    )


@pytest.mark.parametrize("before_removal", [True, False])
def test_reset_rolls_forward_after_process_loss(
    repo: Path, monkeypatch: pytest.MonkeyPatch, before_removal: bool
) -> None:
    from relay import lifecycle

    events = _seed_run(repo, TaskParked(ts=_NOW, task="T-1", park_reason="task_cap"))
    current = repo / ".relay/current_run.json"
    audit_test = repo / ".relay/acceptance/T-1/audit.py"
    audit_test.write_bytes(b"remove this audit test\n")
    callback = "_finish_reset" if before_removal else "write_task_projection"
    original: Callable[..., object] = getattr(lifecycle, callback)

    def crash(*args: object, **kwargs: object) -> object:
        raise RuntimeError("process lost")

    monkeypatch.setattr(lifecycle, callback, crash)
    assert _cli("reset", "--yes").exit_code != 0
    assert current.exists()
    assert isinstance(read_events(events).records[-1], RunReset)
    assert audit_test.exists() is before_removal
    assert "RUN_RESET" in _cli("status").output
    assert current.exists()

    monkeypatch.setattr(lifecycle, callback, original)
    assert _cli("approve").exit_code == 0
    assert not current.exists()
    assert not audit_test.exists()
    assert (repo / ".relay/acceptance/T-1" / _TEST).exists()
    assert _tasks(repo).tasks[0].status == "pending"
    assert (
        sum(isinstance(event, RunReset) for event in read_events(events).records) == 1
    )


def test_status_reads_torn_journal_under_writer_lock_without_mutation(
    repo: Path,
) -> None:
    from relay.state.lock import repo_lock

    events = _seed_run(repo, TaskParked(ts=_NOW, task="T-1", park_reason="task_cap"))
    with events.open("ab") as stream:
        stream.write(b'{"type":"ATTEMPT')
    relay = repo / ".relay"
    with repo_lock(repo):
        lock = relay / "relay.lock"
        lock_mtime = lock.stat().st_mtime_ns
        paths = [p for p in relay.rglob("*") if p.is_file() and p != lock]
        before = {p: (p.read_bytes(), p.stat().st_mtime_ns) for p in paths}
        result = _cli("status")
        after = {
            p: (p.read_bytes(), p.stat().st_mtime_ns)
            for p in relay.rglob("*")
            if p.is_file() and p != lock
        }
        assert lock.stat().st_mtime_ns == lock_mtime
    assert result.exit_code == 0, result.output
    assert "task_cap" in result.output
    assert "incomplete JSONL" in result.output
    assert before == after


def test_status_with_unconfigured_starter_is_read_only(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.chdir(tmp_path)
    assert _cli("init").exit_code == 0
    result = _cli("status")
    assert result.exit_code == 0, result.output
    assert "AWAITING_APPROVAL" in result.output
    assert not (tmp_path / ".relay/relay.lock").exists()
