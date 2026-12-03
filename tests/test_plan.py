import subprocess
from collections.abc import Callable
from hashlib import sha256
from pathlib import Path

import pytest
from pydantic import ValidationError


def _task_data(**overrides: object) -> dict[str, object]:
    return {
        "id": "T-1",
        "kind": "standard",
        "title": "Feature",
        "description": "Add a feature.",
        "spec_refs": ["S-12"],
        "target_files": ["feature.py"],
        "acceptance": {
            "test_files": [f"tests/acceptance/test_{overrides.get('id', 'T-1')}.py"]
        },
        **overrides,
    }


@pytest.fixture
def git(tmp_path: Path) -> Callable[..., None]:
    def run(*args: str) -> None:
        subprocess.run(
            [
                "git",
                "-c",
                "user.name=Relay",
                "-c",
                "user.email=relay@example.test",
                *args,
            ],
            cwd=tmp_path,
            check=True,
            capture_output=True,
        )

    run("init", "--quiet")
    return run


def test_task_state_round_trips_separately_from_plan_fields() -> None:
    from relay.state.models import Task, TaskList, TaskPlan

    task = Task.model_validate(
        _task_data(
            acceptance={"test_files": [r".\tests\acceptance\test_feature.py"]},
            cycle_standard=1,
            cycle_escalated=2,
            audit_rejections=1,
            tier="escalated",
        )
    )
    document = TaskList(greenfield=False, tasks=[task])
    restored = TaskList.model_validate_json(document.model_dump_json())
    assert restored == document
    assert restored.tasks[0].acceptance.test_files == [
        "tests/acceptance/test_feature.py"
    ]
    with pytest.raises(ValidationError):
        TaskPlan.model_validate(task.model_dump())


@pytest.mark.parametrize(
    "task_id", ["Task 1", "T/1", "NUL.txt", "A..B", ".hidden", "T^1"]
)
def test_task_ids_are_portable_and_usable_in_attempt_branches(task_id: str) -> None:
    from relay.state.models import validate_task_id

    with pytest.raises(ValueError, match="task ID"):
        validate_task_id(task_id)


def test_clause_grammar_uses_exact_line_start_definitions() -> None:
    from relay.plan import extract_clause_ids

    text = "# S-12 Title\n- **I-3** rule\n* S-2. Definition\nS-4 text\nSee S-1\n# s-5\n"
    assert extract_clause_ids(text) == {"S-12", "I-3", "S-2", "S-4"}


def test_plan_hash_depends_only_on_spec_invariants_and_plan_fields() -> None:
    from relay.plan import plan_hash
    from relay.state.models import Task

    task = Task.model_validate(_task_data())
    original = plan_hash(b"S-12 Feature\n", b"I-1 Rule\n", [task])
    task.status = "parked"
    task.park_reason = "task_cap"
    task.attempt_seq = 2
    task.added_usd = 3.0
    task.tier = "escalated"
    task.audit_tests = ["tests/acceptance/test_audit.py"]
    task.lessons = ["Retry once."]
    assert plan_hash(b"S-12 Feature\n", b"I-1 Rule\n", [task]) == original
    assert plan_hash(b"S-12 Feature\n", b"I-1 New rule\n", [task]) != original
    task.description = "Add a different feature."
    assert plan_hash(b"S-12 Feature\n", b"I-1 Rule\n", [task]) != original


@pytest.mark.parametrize(
    ("tasks", "greenfield", "error"),
    [
        ([_task_data(), _task_data(id="t-1")], False, "duplicate task ID"),
        ([_task_data(depends_on=["T-2"])], False, "unknown dependency"),
        (
            [_task_data(depends_on=["T-2"]), _task_data(id="T-2", depends_on=["T-1"])],
            False,
            "cycle",
        ),
        ([_task_data(spec_refs=["S-1"])], False, "unknown clause"),
        ([_task_data(target_files=[])], False, "target_files"),
        ([_task_data(acceptance={"test_files": []})], False, "test_files"),
        ([_task_data(target_files=["pkg/CONFTEST.py"])], False, "runner config"),
        (
            [_task_data(target_files=["Tests/Acceptance/test_new.py"])],
            False,
            "protected",
        ),
        ([_task_data(context_files=[".GiT/config"])], False, "hidden"),
        (
            [_task_data(acceptance={"test_files": ["tests/acceptance/test one.py"]})],
            False,
            "safe",
        ),
        (
            [_task_data(acceptance={"test_files": ["tests/test_one.py"]})],
            False,
            "protected",
        ),
        (
            [
                _task_data(),
                _task_data(id="t-2", acceptance=_task_data(id="t-1")["acceptance"]),
            ],
            False,
            "duplicate acceptance",
        ),
        ([_task_data()], True, "exactly one scaffold"),
        ([_task_data(kind="scaffold")], False, "scaffold"),
        (
            [_task_data(kind="scaffold"), _task_data(id="T-2")],
            True,
            "depend on the scaffold",
        ),
    ],
)
def test_plan_rejects_invalid_graph_clause_or_path(
    tmp_path: Path, tasks: list[dict[str, object]], greenfield: bool, error: str
) -> None:
    from relay.plan import validate_plan
    from relay.state.models import TaskList
    from relay.tools.paths import PathPolicy

    plan = TaskList.model_validate({"greenfield": greenfield, "tasks": tasks})
    policy = PathPolicy(
        tmp_path,
        protected_paths=["tests/acceptance/"],
        runner_config_paths=["**/conftest.py"],
    )
    with pytest.raises(ValueError, match=error):
        validate_plan(plan, "S-12", "", policy, tracked_paths=[])


def test_plan_accepts_transitive_scaffold_dependency(tmp_path: Path) -> None:
    from relay.plan import validate_plan
    from relay.state.models import TaskList
    from relay.tools.paths import PathPolicy

    tasks = [
        _task_data(id="T-3", depends_on=["T-2"]),
        _task_data(id="T-2", depends_on=["T-1"]),
        _task_data(kind="scaffold", target_files=["conftest.py"]),
    ]
    policy = PathPolicy(
        tmp_path,
        protected_paths=["tests/acceptance/"],
        runner_config_paths=["**/conftest.py"],
    )
    plan = TaskList.model_validate({"greenfield": True, "tasks": tasks})
    validate_plan(plan, "S-12", "", policy, tracked_paths=[])


def test_repository_plan_checks_head_not_index(
    tmp_path: Path, git: Callable[..., None]
) -> None:
    from relay.git_ops import tracked_head_paths
    from relay.plan import validate_plan
    from relay.state.models import TaskList
    from relay.tools.paths import PathPolicy

    assert tracked_head_paths(tmp_path) == []
    tracked = tmp_path / "tests" / "acceptance" / "test_t-1.py"
    tracked.parent.mkdir(parents=True)
    tracked.write_text("# Previously landed\n", encoding="utf-8")
    git("add", "--", "tests/acceptance/test_t-1.py")
    assert tracked_head_paths(tmp_path) == []
    git("commit", "--quiet", "-m", "Existing tests")

    plan = TaskList.model_validate({"greenfield": False, "tasks": [_task_data()]})
    policy = PathPolicy(tmp_path, protected_paths=["tests/acceptance/"])
    with pytest.raises(ValueError, match="already tracked"):
        validate_plan(plan, "S-12", "", policy)


def test_historical_test_protection_does_not_designate_new_acceptance_paths(
    tmp_path: Path,
) -> None:
    from relay.plan import validate_plan
    from relay.state.models import TaskList
    from relay.tools.paths import PathPolicy

    path = "legacy/test_old.py"
    plan = TaskList.model_validate(
        {"greenfield": False, "tasks": [_task_data(acceptance={"test_files": [path]})]}
    )
    policy = PathPolicy(
        tmp_path, protected_paths=["tests/acceptance/"], historical_tests=[path]
    )
    with pytest.raises(ValueError, match="protected"):
        validate_plan(plan, "S-12", "", policy, tracked_paths=[])


def test_approval_records_hash_of_each_staged_file(tmp_path: Path) -> None:
    from relay.plan import MissingAcceptanceTests, make_approval, validate_plan
    from relay.state.models import Approval, TaskList
    from relay.tools.paths import PathPolicy

    path = "tests/acceptance/test_T-1.py"
    other = "tests/acceptance/test_second.py"
    task = _task_data(acceptance={"test_files": [path, other]})
    plan = TaskList.model_validate({"greenfield": False, "tasks": [task]})
    stage = tmp_path / ".relay" / "plan" / "staging" / "acceptance"
    staged = stage / "T-1" / path
    staged.parent.mkdir(parents=True)
    staged.write_bytes(b"first\r\n")
    policy = PathPolicy(tmp_path, protected_paths=["tests/acceptance/"])

    with pytest.raises(MissingAcceptanceTests) as error:
        validate_plan(plan, "S-12", "", policy, tracked_paths=[], acceptance_root=stage)
    assert error.value.missing == {"T-1": [other]}

    (stage / "T-1" / other).write_bytes(b"second\n")
    validate_plan(plan, "S-12", "", policy, tracked_paths=[], acceptance_root=stage)
    approval = make_approval(b"S-12", b"", plan.tasks, stage)
    assert Approval.model_validate_json(approval.model_dump_json()) == approval
    assert approval.test_hashes == {
        "T-1": {
            path: sha256(b"first\r\n").hexdigest(),
            other: sha256(b"second\n").hexdigest(),
        }
    }
