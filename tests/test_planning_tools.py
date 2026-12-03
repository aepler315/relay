from pathlib import Path
from typing import Literal

import pytest
from pydantic import JsonValue

from relay.config import RelayConfig
from relay.providers.base import ToolCall
from relay.state.models import Task, TaskList
from relay.tools.planning import (
    ARCHITECT_PLAN_TOOLS,
    ARCHITECT_TEST_TOOLS,
    MAPPER_TOOLS,
    PlanningToolResult,
    PlanningTools,
)


def _config(**context: int) -> RelayConfig:
    role = {"provider": "fake", "model": "fake", "max_output_tokens": 100}
    return RelayConfig.model_validate(
        {
            "gates": {"commands": {"check": ["check"]}},
            "tests": {"single": ["test", "{path}"]},
            "worktree": {"exclude": ["**/.venv/"]},
            "context": context,
            "providers": {"fake": {"kind": "fake", "api_key_env": "TEST_KEY"}},
            "roles": dict.fromkeys(
                ("mapper", "architect", "builder", "builder_escalated", "auditor"), role
            ),
            "prices": {
                "fake": dict.fromkeys(
                    ("input", "cached_input", "cache_write", "output"), 0.0
                )
            },
        }
    )


def _task_data(**overrides: JsonValue) -> dict[str, JsonValue]:
    return {
        "id": "T-1",
        "kind": "scaffold",
        "title": "Feature",
        "description": "Add a feature.",
        "spec_refs": ["S-1"],
        "target_files": ["feature.py"],
        "acceptance": {"test_files": ["tests/acceptance/test_feature.py"]},
        **overrides,
    }


@pytest.fixture
def staging(tmp_path: Path) -> Path:
    directory = tmp_path / ".relay" / "plan" / "staging"
    directory.mkdir(parents=True)
    return directory


def _tools(
    root: Path,
    staging: Path,
    phase: Literal["mapper", "plan", "test"],
    *,
    task: Task | None = None,
    **context: int,
) -> PlanningTools:
    return PlanningTools(
        _config(**context),
        cwd=root,
        staging=staging,
        phase=phase,
        task=task,
        greenfield=phase == "plan",
    )


def _call(
    tools: PlanningTools,
    name: str,
    *,
    max_output_bytes: int | None = None,
    **arguments: JsonValue,
) -> PlanningToolResult:
    return tools.execute(
        ToolCall(id="call", name=name, arguments=arguments),
        max_output_bytes=max_output_bytes,
    )


def test_planning_phase_tool_exposure() -> None:
    reads = {"read_file", "search", "list_dir"}
    assert {tool.name for tool in MAPPER_TOOLS} == reads | {"write_repo_map"}
    assert {tool.name for tool in ARCHITECT_PLAN_TOOLS} == reads | {
        "write_spec",
        "write_invariants",
        "write_tasks",
    }
    assert {tool.name for tool in ARCHITECT_TEST_TOOLS} == reads | {
        "write_acceptance_test"
    }


def test_mapper_reads_checkout_without_exposing_metadata_or_commands(
    tmp_path: Path,
    staging: Path,
) -> None:
    (tmp_path / "src").mkdir()
    (tmp_path / "src" / "visible.txt").write_text(
        "café 🧪" + "x" * 50 + "\n", encoding="utf-8"
    )
    (staging / "private.txt").write_text("café private", encoding="utf-8")
    (tmp_path / ".venv").mkdir()
    (tmp_path / ".venv" / "excluded.txt").write_text("café excluded", encoding="utf-8")
    tools = _tools(tmp_path, staging, "mapper")
    assert "src/" in tools.top_level_listing()
    assert ".relay" not in tools.top_level_listing()
    output = _call(tools, "search", pattern="café").text
    assert "src/visible.txt:1: café" in output
    assert "private" not in output and "excluded" not in output
    assert _call(
        tools, "read_file", path=".RELAY/plan/staging/private.txt"
    ).text.startswith("Error:")
    result = _call(tools, "read_file", path="src/visible.txt", max_output_bytes=37).text
    assert result.startswith("1: café \n")
    assert len(result.encode("utf-8")) <= 37
    assert _call(
        tools, "write_file", path="src/visible.txt", content="replace"
    ).text.startswith("Error:")
    assert _call(tools, "write_repo_map", content="# Layout\n").terminal
    assert (staging / "REPO_MAP.md").read_bytes() == b"# Layout\n"
    assert not (tmp_path / ".relay" / "REPO_MAP.md").exists()


def test_no_matches_reply_obeys_remaining_turn_budget(
    tmp_path: Path, staging: Path
) -> None:
    tools = _tools(tmp_path, staging, "mapper")
    assert _call(tools, "search", pattern="no matches", max_output_bytes=2).text == "No"


def test_planning_read_outlines_oversized_files_and_still_allows_line_ranges(
    tmp_path: Path,
    staging: Path,
) -> None:
    (tmp_path / "large.py").write_text(
        "\n".join(["def useful():", *["    pass"] * 100, "# end"]), encoding="utf-8"
    )
    tools = _tools(tmp_path, staging, "mapper", file_max_tokens=20)
    result = _call(tools, "read_file", path="large.py").text
    assert "outline" in result.lower()
    assert "1: def useful():" in result
    assert "102: # end" in result
    result = _call(tools, "read_file", path="large.py", start=78, end=78).text
    assert "78:     pass" in result


def test_plan_writes_advance_only_after_the_required_stage_succeeds(
    tmp_path: Path,
    staging: Path,
) -> None:
    tools = _tools(tmp_path, staging, "plan")
    assert _call(tools, "write_invariants", content="premature").text.startswith(
        "Error:"
    )
    assert not _call(tools, "write_tasks", tasks=[_task_data()]).terminal
    assert not (staging / "INVARIANTS.md").exists()
    assert not (staging / "tasks.json").exists()

    _call(tools, "write_spec", content="old spec\n")
    _call(tools, "write_spec", content="S-1 final spec\n")
    assert not tools.ready_for_tasks
    _call(tools, "write_invariants", content="old invariants\n")
    assert tools.ready_for_tasks
    assert _call(tools, "write_spec", content="too late").text.startswith("Error:")
    _call(tools, "write_invariants", content="I-1 final invariants\n")
    assert _call(tools, "write_tasks", tasks=[_task_data()]).terminal
    assert _call(tools, "write_invariants", content="too late").text.startswith(
        "Error:"
    )

    assert (staging / "SPEC.md").read_bytes() == b"S-1 final spec\n"
    assert (staging / "INVARIANTS.md").read_bytes() == b"I-1 final invariants\n"
    tasks = TaskList.model_validate_json((staging / "tasks.json").read_bytes())
    assert tasks.greenfield
    assert tasks.tasks[0].id == "T-1"
    assert tasks.tasks[0].status == "pending"
    assert tasks.tasks[0].attempt_seq == 0


@pytest.mark.parametrize(
    "invalid",
    [
        _task_data(status="merged"),
        _task_data(acceptance={"test_files": ["test_feature.py"], "audit_tests": []}),
        _task_data(title=123),
    ],
)
def test_write_tasks_schema_error_leaves_the_phase_available(
    tmp_path: Path,
    staging: Path,
    invalid: dict[str, JsonValue],
) -> None:
    tools = _tools(tmp_path, staging, "plan")
    _call(tools, "write_spec", content="S-1 Feature")
    _call(tools, "write_invariants", content="I-1 Regression")
    result = _call(tools, "write_tasks", tasks=[invalid])
    assert result.text.startswith("Error:") and not result.terminal
    assert tools.ready_for_tasks
    assert not (staging / "tasks.json").exists()
    assert _call(tools, "write_tasks", tasks=[_task_data()]).terminal


def test_acceptance_writes_are_scoped_to_task_and_use_declared_spelling(
    tmp_path: Path,
    staging: Path,
) -> None:
    first = "tests/acceptance/test_feature.py"
    second = "tests/acceptance/test_other.py"
    task = Task.model_validate(_task_data(acceptance={"test_files": [first, second]}))
    tools = _tools(tmp_path, staging, "test", task=task)
    task_dir = staging / "acceptance" / task.id
    for other_path in (
        "../T-2/test.py",
        "tests/acceptance/helper.py",
        ".relay/SPEC.md",
    ):
        result = _call(tools, "write_acceptance_test", path=other_path, content="oops")
        assert result.text.startswith("Error:")
    assert list(tools.missing_tests) == [first, second]
    assert not task_dir.exists()

    _call(
        tools,
        "write_acceptance_test",
        path=r".\TESTS\ACCEPTANCE\TEST_FEATURE.PY",
        content="test",
    )
    assert list(tools.missing_tests) == [second]
    assert (task_dir / first).read_bytes() == b"test"
    assert not (tmp_path / first).exists()

    fresh = _tools(tmp_path, staging, "test", task=task)
    assert list(fresh.missing_tests) == [second]
    _call(fresh, "write_acceptance_test", path=second, content="second")
    assert list(fresh.missing_tests) == []


def test_acceptance_write_rejects_linked_staging_subdirectory(
    tmp_path: Path,
    staging: Path,
) -> None:
    other = staging / "acceptance" / "T-2"
    other.mkdir(parents=True)
    linking = staging / "acceptance" / "T-1"
    try:
        linking.symlink_to(other, target_is_directory=True)
    except OSError as exc:
        if getattr(exc, "winerror", None) == 1314:
            pytest.skip("Windows symlink creation requires Developer Mode or elevation")
        raise
    tools = _tools(tmp_path, staging, "test", task=Task.model_validate(_task_data()))
    result = _call(
        tools,
        "write_acceptance_test",
        path="tests/acceptance/test_feature.py",
        content="test",
    )
    assert result.text.startswith("Error:")
    assert list(other.iterdir()) == []
    assert tools.missing_tests == ("tests/acceptance/test_feature.py",)
