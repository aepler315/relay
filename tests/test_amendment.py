from collections.abc import Sequence
from datetime import UTC, datetime
from hashlib import sha256
from pathlib import Path
from subprocess import run as subprocess_run
from sys import executable

import pytest
import tomli_w
from typer.testing import CliRunner, Result

from relay.cli import app
from relay.state.events import (
    AddedAuditTest,
    AttemptStarted,
    AuditDone,
    Event,
    GatesPassed,
    Merged,
    RunStarted,
    RunStopped,
    append_event,
    read_events,
)
from relay.state.events import (
    TestAmended as AmendedEvent,
)
from relay.state.io import atomic_write_json
from relay.state.models import Acceptance, Approval, CurrentRun, Task, TaskList

_TASK = "T-1"
_RUN = "123abc"
_BRANCH = "relay/integration"
_ACCEPTANCE = "checks/acceptance.py"
_AUDIT = "checks/audit.py"
_SECOND = "checks/second.py"
_HISTORICAL = "previous/check.py"
_NOW = datetime(2026, 1, 2, tzinfo=UTC)
_ORIGINAL = b"VALUE = 'original'\n"
_AMENDED = b"VALUE = 'amended'\n"


def _invoke(*args: str) -> Result:
    return CliRunner().invoke(app, list(args), color=False)


def _git(root: Path, *args: str) -> str:
    return subprocess_run(
        ["git", *args], cwd=root, capture_output=True, check=True, text=True
    ).stdout.strip()


def _write(path: Path, data: bytes) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(data)


def _live(root: Path, path: str = _ACCEPTANCE, task_id: str = _TASK) -> Path:
    return root / ".relay/acceptance" / task_id / path


def _approval(root: Path) -> Approval:
    return Approval.model_validate_json((root / ".relay/approval.json").read_bytes())


def _edit_config(root: Path, **commands: Sequence[str]) -> None:
    role = {"provider": "fake", "model": "offline", "max_output_tokens": 100}
    config = {
        "gates": {"commands": commands or {"check": [executable, "-c", "pass"]}},
        "tests": {"single": [executable, "{path}"]},
        "policy": {"protected_paths": ["checks/**"]},
        "providers": {"fake": {"kind": "fake", "api_key_env": "FAKE_KEY"}},
        "roles": dict.fromkeys(
            ["mapper", "architect", "builder", "builder_escalated", "auditor"], role
        ),
        "prices": {
            "offline": {
                "input": 0.0,
                "cached_input": 0.0,
                "cache_write": 0.0,
                "output": 0.0,
            }
        },
    }
    (root / "relay.toml").write_text(tomli_w.dumps(config), encoding="utf-8")


@pytest.fixture
def repo(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    root = tmp_path / "project"
    root.mkdir()
    monkeypatch.chdir(root)
    _git(root, "init", "--quiet", "--initial-branch=main")
    _git(root, "config", "user.name", "Relay")
    _git(root, "config", "user.email", "relay@example.test")
    _git(root, "config", "core.autocrlf", "false")
    _write(root / "feature.py", b"value = 1\n")
    _git(root, "add", "feature.py")
    _git(root, "commit", "-qm", "Initial commit")
    _edit_config(root)
    _write(root / ".relay/SPEC.md", b"S-1 Feature\n")
    _write(root / ".relay/INVARIANTS.md", b"I-1 Behavior\n")
    tasks = [
        Task(
            id=task_id,
            kind="standard",
            title=task_id,
            description="Implement the feature.",
            spec_refs=["S-1"],
            target_files=["feature.py"],
            acceptance=Acceptance(test_files=[path]),
        )
        for task_id, path in [(_TASK, _ACCEPTANCE), ("T-2", _SECOND)]
    ]
    atomic_write_json(
        root / ".relay/tasks.json", TaskList(greenfield=False, tasks=tasks)
    )
    _write(_live(root), _ORIGINAL)
    _write(_live(root, _SECOND, "T-2"), b"assert True\n")
    result = _invoke("approve")
    assert result.exit_code == 0, result.output
    return root


def _seed_run(
    root: Path,
    *,
    merged: bool = False,
    done: bool = False,
    audit: bool = False,
    regression: str | None = None,
) -> Path:
    base = _git(root, "rev-parse", "HEAD")
    _git(root, "switch", "--quiet", "-c", _BRANCH)
    events: list[Event] = [
        RunStarted(
            ts=_NOW,
            run_id=_RUN,
            base_commit=base,
            plan_hash=_approval(root).plan_hash,
            initial_tier="standard",
        )
    ]
    if regression == _HISTORICAL:
        _add_regression(root, _HISTORICAL)
        _git(
            root,
            "commit",
            "-qm",
            "Past run",
            "-m",
            f"Relay-Run: 000001\nRelay-Task: T-9\nRelay-Attempt: 1\nRelay-Test: {_HISTORICAL}",
        )
        base = _git(root, "rev-parse", "HEAD")
        assert isinstance(events[0], RunStarted)
        events[0].base_commit = base
    if audit:
        _write(_live(root, _AUDIT), _ORIGINAL)
        events.append(
            AuditDone(
                ts=_NOW,
                task=_TASK,
                attempt_seq=1,
                outcome="reject",
                added_audit_tests=[
                    AddedAuditTest(path=_AUDIT, sha256=sha256(_ORIGINAL).hexdigest())
                ],
                standing_findings=[],
            )
        )
    if merged:
        _write(root / _ACCEPTANCE, _ORIGINAL)
        _git(root, "add", _ACCEPTANCE)
        trailers = f"Relay-Run: {_RUN}\nRelay-Task: {_TASK}\nRelay-Attempt: 2\nRelay-Test: {_ACCEPTANCE}"
        if audit:
            _write(root / _AUDIT, _ORIGINAL)
            _git(root, "add", _AUDIT)
            trailers += f"\nRelay-Test: {_AUDIT}"
        _git(root, "commit", "-qm", "Feature", "-m", trailers)
        events.append(
            Merged(
                ts=_NOW,
                task=_TASK,
                attempt_seq=2,
                merge_commit_sha=_git(root, "rev-parse", "HEAD"),
            )
        )
    if regression == _SECOND:
        _add_regression(root, _SECOND)
        _git(
            root,
            "commit",
            "-qm",
            "Second task",
            "-m",
            f"Relay-Run: {_RUN}\nRelay-Task: T-2\nRelay-Attempt: 1\nRelay-Test: {_SECOND}",
        )
        events.append(
            Merged(
                ts=_NOW,
                task="T-2",
                attempt_seq=1,
                merge_commit_sha=_git(root, "rev-parse", "HEAD"),
            )
        )
    if done:
        events.append(RunStopped(ts=_NOW, state="DONE", reason=None))
    _git(root, "switch", "--quiet", "main")
    current = CurrentRun(
        run_id=_RUN,
        base_commit=base,
        integration_branch=_BRANCH,
        plan_hash=_approval(root).plan_hash,
    )
    atomic_write_json(root / ".relay/current_run.json", current)
    journal = root / ".relay/runs" / _RUN / "events.jsonl"
    for event in events:
        append_event(journal, event)
    return journal


def _add_regression(root: Path, path: str) -> None:
    _write(
        root / path,
        (
            "from pathlib import Path\n"
            f"assert 'original' in Path({_ACCEPTANCE!r}).read_text(), 'regression'\n"
        ).encode(),
    )
    _git(root, "add", path)


@pytest.mark.parametrize("approval", ["missing", "mismatched"])
def test_requires_approval_for_current_plan(repo: Path, approval: str) -> None:
    if approval == "missing":
        (repo / ".relay/approval.json").unlink()
    else:
        _write(repo / ".relay/SPEC.md", b"S-1 Edited clause\n")
    result = _invoke("amend-test", _TASK)
    assert result.exit_code == 1
    assert "relay approve" in result.output


def test_merged_task_requires_current_run_even_with_approval(repo: Path) -> None:
    path = repo / ".relay/tasks.json"
    tasks = TaskList.model_validate_json(path.read_bytes())
    tasks.tasks[0].status = "merged"
    atomic_write_json(path, tasks)
    result = _invoke("amend-test", _TASK)
    assert result.exit_code == 1
    assert "current_run.json" in result.output


def test_unfinished_amendment_records_each_acceptance_and_audit_hash(
    repo: Path,
) -> None:
    journal = _seed_run(repo, audit=True)
    _write(_live(repo), _AMENDED)
    _write(_live(repo, _AUDIT), b"assert True\n")
    result = _invoke("amend-test", _TASK)
    assert result.exit_code == 0, result.output
    amended = read_events(journal).records[-1]
    assert isinstance(amended, AmendedEvent)
    assert [
        (change.path, change.old_hash, change.new_hash) for change in amended.changes
    ] == [
        (_ACCEPTANCE, sha256(_ORIGINAL).hexdigest(), sha256(_AMENDED).hexdigest()),
        (_AUDIT, sha256(_ORIGINAL).hexdigest(), sha256(b"assert True\n").hexdigest()),
    ]
    assert _approval(repo).test_hashes[_TASK] == {
        _ACCEPTANCE: sha256(_AMENDED).hexdigest()
    }


@pytest.mark.parametrize("active", ["running", "auditing", "orphan"])
def test_amend_declines_unreconciled_run(repo: Path, active: str) -> None:
    journal = _seed_run(repo)
    if active == "orphan":
        _write(_live(repo, _AUDIT), _AMENDED)
    else:
        append_event(
            journal, AttemptStarted(ts=_NOW, task=_TASK, attempt_seq=1, tier="standard")
        )
        if active == "auditing":
            append_event(
                journal,
                GatesPassed(
                    ts=_NOW,
                    task=_TASK,
                    attempt_seq=1,
                    commit_sha="commit",
                    tree_sha="tree",
                ),
            )
    existing = journal.read_bytes()
    result = _invoke("amend-test", _TASK)
    assert result.exit_code == 1
    assert "relay resume" in result.output
    assert journal.read_bytes() == existing


@pytest.mark.parametrize("regression", ["lint", _SECOND, _HISTORICAL])
def test_merged_amendment_verifies_and_cleans_before_force(
    repo: Path, regression: str
) -> None:
    journal = _seed_run(repo, merged=True, regression=regression)
    _write(_live(repo), _AMENDED)
    if regression == "lint":
        _edit_config(
            repo,
            lint=[
                executable,
                "-c",
                f"from pathlib import Path; assert 'original' in Path({_ACCEPTANCE!r}).read_text(), 'lint regression'",
            ],
        )
    before = _git(repo, "rev-parse", _BRANCH)
    result = _invoke("amend-test", _TASK)
    assert result.exit_code == 1
    assert "regression" in result.output
    assert _git(repo, "rev-parse", _BRANCH) == before
    worktree = repo.with_suffix(".relay-wt") / _RUN / "integration"
    if worktree.exists():
        assert _git(worktree, "status", "--porcelain") == ""
        assert (worktree / _ACCEPTANCE).read_bytes() == _ORIGINAL
    result = _invoke("amend-test", _TASK, "--force")
    assert result.exit_code == 0, result.output
    assert _git(repo, "show", f"{_BRANCH}:{_ACCEPTANCE}") == _AMENDED.decode().strip()
    assert (
        _git(
            repo, "log", "-1", "--format=%(trailers:key=Relay-Amend,valueonly)", _BRANCH
        )
        == "true"
    )
    amend = read_events(journal).records[-1]
    assert isinstance(amend, AmendedEvent)
    assert [change.path for change in amend.changes] == [_ACCEPTANCE]


def test_interrupted_amendment_finishes_without_duplicate_git_commit(
    repo: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from relay.run_state import RunJournal

    journal = _seed_run(repo, merged=True)
    _write(_live(repo), _AMENDED)
    resume_emit = RunJournal.emit

    def lose_process(self: RunJournal, event: Event) -> None:
        if isinstance(event, AmendedEvent):
            raise OSError("simulated outage")
        resume_emit(self, event)

    with monkeypatch.context() as failure:
        failure.setattr(RunJournal, "emit", lose_process)
        result = _invoke("amend-test", _TASK)
    assert result.exit_code == 1
    assert "simulated outage" in result.output
    tip = _git(repo, "rev-parse", _BRANCH)
    assert _git(repo, "show", f"{tip}:{_ACCEPTANCE}") == _AMENDED.decode().strip()
    result = _invoke("amend-test", _TASK)
    assert result.exit_code == 0, result.output
    assert _git(repo, "rev-parse", _BRANCH) == tip
    assert (
        len(
            [
                event
                for event in read_events(journal).records
                if isinstance(event, AmendedEvent)
            ]
        )
        == 1
    )


def test_merged_amendment_only_runs_selected_and_historical_tests(repo: Path) -> None:
    unrelated = "checks/unrelated.py"
    _write(repo / unrelated, b"raise AssertionError('unrelated file')\n")
    _git(repo, "add", unrelated)
    _git(repo, "commit", "-qm", "Track an unrelated helper")
    _seed_run(repo, merged=True)
    _write(_live(repo), _AMENDED)
    result = _invoke("amend-test", _TASK)
    assert result.exit_code == 0, result.output


def test_merged_amendment_requires_gates_to_run_against_staged_bytes(
    repo: Path,
) -> None:
    _seed_run(repo, merged=True)
    _write(_live(repo), b"raise AssertionError('test fails')\n")
    _edit_config(
        repo,
        lint=[
            executable,
            "-c",
            f"from pathlib import Path; Path({_ACCEPTANCE!r}).write_bytes(b'pass\\n')",
        ],
    )
    tip = _git(repo, "rev-parse", _BRANCH)
    result = _invoke("amend-test", _TASK)
    assert result.exit_code == 1
    assert "changed during verification" in result.output
    assert _git(repo, "rev-parse", _BRANCH) == tip


def test_done_audit_amendment_creates_commit_without_event(repo: Path) -> None:
    journal = _seed_run(repo, merged=True, done=True, audit=True)
    previous = journal.read_bytes()
    _write(_live(repo, _AUDIT), _AMENDED)
    result = _invoke("amend-test", _TASK)
    assert result.exit_code == 0, result.output
    assert journal.read_bytes() == previous
    assert _git(repo, "show", f"{_BRANCH}:{_AUDIT}") == _AMENDED.decode().strip()
    rerun = _invoke("run")
    assert rerun.exit_code == 0, rerun.output
    assert journal.read_bytes() == previous


def test_amended_test_keeps_working_after_case_only_staged_rename(repo: Path) -> None:
    _seed_run(repo, merged=True, done=True)
    original = _live(repo)
    temporary = original.with_name("temporary.py")
    original.rename(temporary)
    renamed = original.with_name("ACCEPTANCE.py")
    temporary.rename(renamed)
    renamed.write_bytes(_AMENDED)
    amended = _invoke("amend-test", _TASK)
    assert amended.exit_code == 0, amended.output
    rerun = _invoke("run")
    assert rerun.exit_code == 0, rerun.output


def test_merged_amendment_retains_the_integration_tree_path_spelling(
    repo: Path,
) -> None:
    _seed_run(repo, merged=True)
    _git(repo, "switch", "--quiet", _BRANCH)
    renamed = "checks/ACCEPTANCE.py"
    _git(repo, "mv", "-f", _ACCEPTANCE, renamed)
    _git(repo, "commit", "-qm", "Rename test with different case")
    _git(repo, "switch", "--quiet", "main")
    _write(_live(repo), _AMENDED)
    amended = _invoke("amend-test", _TASK)
    assert amended.exit_code == 0, amended.output
    assert renamed in _git(repo, "ls-tree", "--name-only", "-r", _BRANCH).splitlines()
    assert (
        _ACCEPTANCE
        not in _git(repo, "ls-tree", "--name-only", "-r", _BRANCH).splitlines()
    )
    assert _git(repo, "show", f"{_BRANCH}:{renamed}") == _AMENDED.decode().strip()


def test_refuses_case_colliding_staged_directories(repo: Path) -> None:
    original = _live(repo)
    duplicate = original.parent.with_name("CHECKS")
    if duplicate.exists():
        pytest.skip("Requires a case-sensitive filesystem")
    duplicate.mkdir()
    result = _invoke("amend-test", _TASK)
    assert result.exit_code == 1
    assert "case-colliding staged test" in result.output


def test_interrupted_approval_replacement_does_not_duplicate_event(
    repo: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from relay import amendment

    journal = _seed_run(repo)
    _write(_live(repo), _AMENDED)

    def lose_process(path: Path, value: object) -> None:
        raise OSError("simulated approval write outage")

    with monkeypatch.context() as failure:
        failure.setattr(amendment, "atomic_write_json", lose_process)
        result = _invoke("amend-test", _TASK)
    assert result.exit_code == 1
    assert "simulated approval write outage" in result.output
    recorded = journal.read_bytes()
    result = _invoke("amend-test", _TASK)
    assert result.exit_code == 0, result.output
    assert journal.read_bytes() == recorded
    assert (
        _approval(repo).test_hashes[_TASK][_ACCEPTANCE] == sha256(_AMENDED).hexdigest()
    )
