import json
import os
import subprocess
from pathlib import Path

import pytest
from pydantic import JsonValue

from relay.config import RelayConfig
from relay.ledger import Ledger
from relay.providers.base import Capabilities, ChatResponse, ToolCall
from relay.providers.fake import FakeProvider
from relay.roles.architect import (
    build_test_prefix,
    run_architect_plan,
    run_architect_test,
)
from relay.roles.mapper import run_mapper
from relay.roles.turn import TURN_LIMIT_REPLY
from relay.state.events import Event, WarningEvent
from relay.state.models import Acceptance, Task


def _call(name: str, **arguments: JsonValue) -> ToolCall:
    return ToolCall(id=name, name=name, arguments=arguments)


def _turn(*calls: ToolCall) -> ChatResponse:
    return ChatResponse(tool_calls=calls, stop_reason="tool_calls")


def _task(task_id: str, *dependencies: str) -> Task:
    return Task(
        id=task_id,
        kind="standard",
        title=f"Implement {task_id}",
        description=f"Detailed description of {task_id}",
        spec_refs=["S-1"],
        target_files=[f"{task_id}.py"],
        acceptance=Acceptance(test_files=[f"tests/acceptance/test_{task_id}.py"]),
        depends_on=list(dependencies),
    )


@pytest.fixture
def config() -> RelayConfig:
    role = {"provider": "local", "model": "model", "max_output_tokens": 10}
    return RelayConfig.model_validate(
        {
            "providers": {"local": {"kind": "fake", "api_key_env": "RELAY_TEST_KEY"}},
            "roles": dict.fromkeys(
                ("mapper", "architect", "builder", "builder_escalated", "auditor"), role
            ),
            "prices": {
                "model": dict.fromkeys(
                    ("input", "cached_input", "cache_write", "output"), 0
                )
            },
            "gates": {"commands": {"lint": ["python", "-c", "pass"]}},
            "tests": {"single": ["python", "-m", "pytest", "{path}"]},
        }
    )


@pytest.fixture
def staging(tmp_path: Path) -> Path:
    path = tmp_path / ".relay" / "plan" / "staging"
    path.mkdir(parents=True)
    return path


@pytest.mark.parametrize("can_force", [True, False])
def test_mapper_nudges_and_only_offers_terminal_tool_on_final_turn(
    tmp_path: Path, config: RelayConfig, staging: Path, can_force: bool
) -> None:
    (tmp_path / "existing.py").touch()
    config.planner.mapper_max_turns = 3
    provider = FakeProvider(
        [
            ChatResponse(text="I can inspect the code."),
            _turn(
                _call("write_repo_map", content="discard this"),
                _call("list_dir", path="."),
            ),
            _turn(_call("write_repo_map", content="Confirmed map")),
        ],
        capabilities=Capabilities(forced_tool_choice=can_force),
    )
    assert run_mapper(
        config,
        provider,
        cwd=tmp_path,
        staging=staging,
        ledger=Ledger(staging.parent / "ledger.jsonl", config),
        brief="Map the existing checkout",
        emit=lambda event: None,
    )
    first, second, last = provider.requests
    assert "existing.py" in first.messages[0].text
    assert "Map the existing checkout" in first.messages[0].text
    assert [message.role for message in second.messages] == [
        "user",
        "assistant",
        "user",
    ]
    assert "write_repo_map" in second.messages[-1].text
    assert [message.tool_call_id for message in last.messages[-2:]] == [
        "write_repo_map",
        "list_dir",
    ]
    assert "alone" in last.messages[-2].text
    assert [tool.name for tool in last.tools] == ["write_repo_map"]
    assert last.forced_tool == ("write_repo_map" if can_force else None)
    assert (staging / "REPO_MAP.md").read_text(encoding="utf-8") == "Confirmed map"


def test_mapper_transcripts_preserve_each_session_and_rerun_feedback(
    tmp_path: Path, config: RelayConfig, staging: Path
) -> None:
    config.planner.mapper_max_turns = 1
    provider = FakeProvider(
        [
            ChatResponse(text="I still need to inspect the checkout."),
            _turn(_call("write_repo_map", content="Confirmed map")),
        ]
    )
    ledger = Ledger(staging.parent / "ledger.jsonl", config)
    retry_feedback = "The previous session did not write REPO_MAP.md."
    for errors in ((), (retry_feedback,)):
        assert run_mapper(
            config,
            provider,
            cwd=tmp_path,
            staging=staging,
            ledger=ledger,
            brief="Map the checkout",
            errors=errors,
            emit=lambda event: None,
        ) == bool(errors)

    first, second = ledger.snapshot().calls
    assert first.session_id != second.session_id
    transcripts = staging.parent / "transcripts"
    prior, retry = [
        json.loads((transcripts / f"{call.session_id}.json").read_bytes())
        for call in (first, second)
    ]
    assert prior["session_id"] == first.session_id
    assert prior["messages"][-1]["text"] == "I still need to inspect the checkout."
    assert retry["session_id"] == second.session_id
    assert retry_feedback in retry["messages"][0]["text"]
    assert retry["messages"][-1]["tool_call_id"] == "write_repo_map"


def test_mapper_rejects_a_linked_transcript_directory_before_dispatch(
    tmp_path: Path, config: RelayConfig, staging: Path
) -> None:
    external = tmp_path / "external"
    external.mkdir()
    directory = staging.parent / "transcripts"
    if os.name == "nt":
        subprocess.run(
            ["cmd.exe", "/d", "/c", "mklink", "/J", str(directory), str(external)],
            check=True,
            capture_output=True,
        )
    else:
        directory.symlink_to(external, target_is_directory=True)

    ledger = Ledger(staging.parent / "ledger.jsonl", config)
    provider = FakeProvider([])
    with pytest.raises(ValueError, match="Unsafe planning transcript directory"):
        run_mapper(
            config,
            provider,
            cwd=tmp_path,
            staging=staging,
            ledger=ledger,
            brief="Map the checkout",
            emit=lambda event: None,
        )
    assert not provider.requests
    assert not ledger.snapshot().calls
    assert not tuple(external.iterdir())


def test_architect_skips_last_call_when_invariants_are_missing(
    tmp_path: Path, config: RelayConfig, staging: Path
) -> None:
    config.planner.architect_max_turns = 2
    provider = FakeProvider([_turn(_call("write_spec", content="S-1 Behavior"))])
    ledger = Ledger(staging.parent / "ledger.jsonl", config)
    assert not run_architect_plan(
        config,
        provider,
        cwd=tmp_path,
        staging=staging,
        ledger=ledger,
        brief="Design a change",
        greenfield=False,
        emit=lambda event: None,
    )
    assert len(provider.requests) == len(ledger.snapshot().calls) == 1
    assert not (staging / "tasks.json").exists()


def test_architect_offers_only_tasks_on_last_call_when_ready(
    tmp_path: Path, config: RelayConfig, staging: Path
) -> None:
    config.planner.architect_max_turns = 4
    (staging / "REPO_MAP.md").write_text("Mapped topology", encoding="utf-8")
    task = _task("T-001")
    task_arguments: dict[str, JsonValue] = {
        "id": task.id,
        "kind": "standard",
        "title": task.title,
        "description": task.description,
        "spec_refs": ["S-1"],
        "target_files": ["T-001.py"],
        "acceptance": {"test_files": [*task.acceptance.test_files]},
    }
    provider = FakeProvider(
        [
            ChatResponse(text="I can design this change."),
            _turn(
                _call("write_spec", content="S-1 Behavior"),
                _call("write_invariants", content="I-1 Safety"),
            ),
            _turn(_call("write_tasks", tasks=[{**task_arguments, "status": "merged"}])),
            _turn(_call("write_tasks", tasks=[task_arguments])),
        ],
        capabilities=Capabilities(forced_tool_choice=True),
    )
    assert run_architect_plan(
        config,
        provider,
        cwd=tmp_path,
        staging=staging,
        ledger=Ledger(staging.parent / "ledger.jsonl", config),
        brief="Design a change",
        greenfield=False,
        emit=lambda event: None,
    )
    first, after_prose, _, last = provider.requests
    assert "Mapped topology" in first.messages[0].text
    assert after_prose.messages[-1].role == "user"
    assert "write_tasks" in after_prose.messages[-1].text
    assert "Extra inputs are not permitted" in last.messages[-1].text
    assert [tool.name for tool in last.tools] == ["write_tasks"]
    assert last.forced_tool == "write_tasks"
    assert (staging / "tasks.json").is_file()


@pytest.mark.parametrize(("max_calls", "max_bytes"), [(3, 24), (2, 4096)])
def test_planning_turn_returns_a_result_for_every_skipped_tool_call(
    tmp_path: Path, config: RelayConfig, staging: Path, max_calls: int, max_bytes: int
) -> None:
    config.planner.mapper_max_turns = 2
    config.context.max_tool_calls_per_turn = max_calls
    config.context.turn_output_max_bytes = max_bytes
    (tmp_path / "large.txt").write_text("é" * 50, encoding="utf-8")
    provider = FakeProvider(
        [
            _turn(
                _call("read_file", path="large.txt"),
                _call("search", pattern="é"),
                _call("list_dir", path="."),
            ),
            _turn(_call("write_repo_map", content="Ready")),
        ]
    )
    assert run_mapper(
        config,
        provider,
        cwd=tmp_path,
        staging=staging,
        ledger=Ledger(staging.parent / "ledger.jsonl", config),
        brief="Map the checkout",
        emit=lambda event: None,
    )
    results = provider.requests[-1].messages[-3:]
    assert [message.tool_call_id for message in results] == [
        "read_file",
        "search",
        "list_dir",
    ]
    assert (
        sum(
            len(message.text.encode("utf-8"))
            for message in results
            if message.text != TURN_LIMIT_REPLY
        )
        <= max_bytes
    )
    assert results[-1].text == TURN_LIMIT_REPLY


def test_test_sessions_share_cached_prefix_and_only_include_direct_descriptions(
    tmp_path: Path, config: RelayConfig, staging: Path
) -> None:
    for name, text in {
        "SPEC.md": "S-1 Behavior",
        "INVARIANTS.md": "I-1 Safety",
        "REPO_MAP.md": "Mapped topology",
    }.items():
        (staging / name).write_text(text, encoding="utf-8")
    parent = _task("T-001")
    child = _task("T-002", parent.id)
    grandchild = _task("T-003", child.id)
    tasks = [parent, child, grandchild]
    prefix = build_test_prefix(config, staging=staging, tasks=tasks)
    ledger = Ledger(staging.parent / "ledger.jsonl", config)
    provider = FakeProvider(
        [
            response
            for task in (child, grandchild)
            for response in (
                _turn(
                    _call(
                        "write_acceptance_test",
                        path=task.acceptance.test_files[0],
                        content="# a targeted test",
                    )
                ),
                ChatResponse(text="Tests ready."),
            )
        ],
        capabilities=Capabilities(caching=True),
    )
    for task in (child, grandchild):
        assert run_architect_test(
            config,
            provider,
            cwd=tmp_path,
            staging=staging,
            ledger=ledger,
            task=task,
            tasks=tasks,
            prefix=prefix,
            emit=lambda event: None,
        )
    for request in provider.requests:
        assert request.system_cache_breakpoint
        assert request.system == prefix
        assert request.tools == provider.requests[0].tools
        assert "Mapped topology" in request.system
        assert "## Tool definitions" in request.system
        assert '"name":"write_acceptance_test"' in request.system
        assert all(task.title in request.system for task in tasks)
        assert all(task.description not in request.system for task in tasks)
    grandchild_context = provider.requests[2].messages[0].text
    assert grandchild.description in grandchild_context
    assert child.description in grandchild_context
    assert parent.description not in grandchild_context
    calls = ledger.snapshot().calls
    assert len({call.session_id for call in calls}) == 2
    assert [call.task for call in calls] == [
        child.id,
        child.id,
        grandchild.id,
        grandchild.id,
    ]


def test_test_phase_nudges_missing_paths_and_keeps_going_after_truncation(
    tmp_path: Path, config: RelayConfig, staging: Path
) -> None:
    (staging / "SPEC.md").write_text("S-1 Behavior", encoding="utf-8")
    (staging / "INVARIANTS.md").write_text("I-1 Safety", encoding="utf-8")
    task = _task("T-001")
    path = task.acceptance.test_files[0]
    events: list[Event] = []
    provider = FakeProvider(
        [
            ChatResponse(text="I know what to test."),
            _turn(_call("write_acceptance_test", path=path, content="# complete")),
            ChatResponse(
                tool_calls=(
                    _call("write_acceptance_test", path=path, content="# cut"),
                ),
                stop_reason="output_limit",
            ),
            ChatResponse(text="Tests ready."),
        ]
    )
    assert run_architect_test(
        config,
        provider,
        cwd=tmp_path,
        staging=staging,
        ledger=Ledger(staging.parent / "ledger.jsonl", config),
        task=task,
        tasks=[task],
        prefix=build_test_prefix(config, staging=staging, tasks=[task]),
        emit=events.append,
    )
    _, after_prose, _, after_truncation = provider.requests
    assert after_prose.messages[-1].role == "user"
    assert path in after_prose.messages[-1].text
    assert after_truncation.messages[-1].role == "user"
    assert after_truncation.messages[-2].text
    assert not after_truncation.messages[-2].tool_calls
    assert [event.code for event in events if isinstance(event, WarningEvent)] == [
        "output_truncated"
    ]
    written = staging / "acceptance" / task.id / path
    assert written.read_text(encoding="utf-8") == "# complete"
