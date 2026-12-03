"""Exercise M8 through the CLI, live Relay state, and a scripted provider."""

from datetime import UTC, datetime
from pathlib import Path
from sys import executable

import pytest
import tomli_w
from pydantic import JsonValue
from typer.testing import CliRunner, Result

from relay import lifecycle
from relay.cli import app
from relay.config import RelayConfig
from relay.git_ops import git_checked
from relay.ledger import RoleName, read_ledger
from relay.providers.base import ChatResponse, ToolCall, Usage
from relay.providers.fake import FakeProvider
from relay.run_state import read_run, read_tasks
from relay.state.events import RunStarted, WarningEvent, append_event, read_events
from relay.state.io import atomic_write_json
from relay.state.models import CurrentRun

TEST_ONE = "tests/acceptance/test_first.py"
TEST_TWO = "tests/acceptance/test_next.py"
NOW = datetime(2026, 12, 2, tzinfo=UTC)


@pytest.fixture
def repo(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    root = tmp_path / "project"
    root.mkdir()
    monkeypatch.chdir(root)
    git_checked(root, "init", "--quiet", "--initial-branch=main")
    git_checked(root, "config", "user.name", "Relay")
    git_checked(root, "config", "user.email", "relay@example.test")
    relay = root / ".relay"
    relay.mkdir()
    (relay / "BRIEF.md").write_text("Extend the project.", encoding="utf-8")
    (relay / ".gitignore").write_text(
        "runs/\nplan/\ncurrent_run.json\nrelay.lock\n", encoding="utf-8"
    )
    role = {"provider": "test", "model": "offline", "max_output_tokens": 256}
    config = {
        "gates": {"commands": {"check": [executable, "-c", "pass"]}},
        "tests": {"single": [executable, "{path}"]},
        "providers": {"test": {"kind": "fake", "api_key_env": "FAKE_KEY"}},
        "roles": dict.fromkeys(
            ("mapper", "architect", "builder", "builder_escalated", "auditor"), role
        ),
        "prices": {
            "offline": {
                "input": 0.0,
                "cached_input": 0.0,
                "cache_write": 0.0,
                "output": 1000.0,
            }
        },
        "planner": {
            "mapper_max_turns": 1,
            "architect_max_turns": 3,
            "test_writer_max_turns": 2,
        },
    }
    (root / "relay.toml").write_text(tomli_w.dumps(config), encoding="utf-8")
    return root


def _cli(*arguments: str) -> Result:
    return CliRunner().invoke(app, list(arguments), color=False)


def _source_commit(root: Path) -> None:
    (root / "main.txt").write_bytes(b"before\n")
    git_checked(root, "add", "--", "main.txt")
    git_checked(root, "commit", "-qm", "Initial source")


def _call(name: str, **arguments: JsonValue) -> ChatResponse:
    return ChatResponse(
        tool_calls=(ToolCall(id=name, name=name, arguments=arguments),),
        usage=Usage(input=10, output=1),
    )


def _task(
    test: str,
    *,
    task_id: str = "T-1",
    kind: str = "standard",
    ref: str = "S-1",
) -> dict[str, JsonValue]:
    return {
        "id": task_id,
        "kind": kind,
        "title": f"Implement {task_id}",
        "spec_refs": [ref],
        "description": f"Change main.txt for {task_id}.",
        "target_files": ["main.txt"],
        "context_files": [],
        "acceptance": {"test_files": [test]},
        "depends_on": [],
    }


def _plan(
    *tasks: dict[str, JsonValue], spec: str = "# S-1 Update the project\n"
) -> list[ChatResponse]:
    return [
        _call("write_spec", content=spec),
        _call("write_invariants", content="- I-1 Keep gates passing\n"),
        _call("write_tasks", tasks=list(tasks)),
    ]


def _write_test(test: str, expected: str = "after") -> ChatResponse:
    return _call(
        "write_acceptance_test",
        path=test,
        content=f"from pathlib import Path\nassert Path('main.txt').read_text().strip().startswith({expected!r})\n",
    )


def _mapper() -> FakeProvider:
    return FakeProvider([_call("write_repo_map", content="# Repo map\nmain.txt\n")])


def _install_providers(
    monkeypatch: pytest.MonkeyPatch, **providers: FakeProvider
) -> None:
    def provider(config: RelayConfig, role: RoleName) -> FakeProvider:
        return providers[role]

    monkeypatch.setattr("relay.planning.create_provider", provider)


def test_plan_greenfield_with_unborn_head_removes_stale_repo_map(
    repo: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    stale = repo / ".relay/REPO_MAP.md"
    stale.write_bytes(b"stale map")
    (repo / "README.md").write_bytes(b"read me")
    architect = FakeProvider(
        [
            *_plan(_task(TEST_ONE, kind="scaffold")),
            _write_test(TEST_ONE),
            ChatResponse(),
        ]
    )
    _install_providers(monkeypatch, architect=architect)

    result = _cli("plan")

    assert result.exit_code == 0, result.output
    assert "AWAITING_APPROVAL" in result.output
    assert read_tasks(repo).greenfield
    assert not stale.exists()
    assert (repo / ".relay/acceptance/T-1" / TEST_ONE).is_file()
    assert not (repo / ".relay/plan/staging").exists()
    assert _cli("approve").exit_code == 0


def test_plan_refuses_untracked_source_before_provider_calls(repo: Path) -> None:
    (repo / "main.txt").write_bytes(b"untracked source")

    result = _cli("plan")

    assert result.exit_code != 0
    assert "untracked" in result.output.lower()
    assert "stage" in result.output.lower()
    assert not (repo / ".relay/plan/ledger.jsonl").exists()


def test_plan_warns_for_dirty_tracked_source_and_reruns_only_missing_tests(
    repo: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _source_commit(repo)
    (repo / "main.txt").write_bytes(b"staged change")
    git_checked(repo, "add", "--", "main.txt")
    (repo / "main.txt").write_bytes(b"before\n")
    mapper = _mapper()
    architect = FakeProvider(
        [
            *_plan(_task(TEST_ONE), _task(TEST_TWO, task_id="T-2")),
            _write_test(TEST_ONE),
            ChatResponse(),
            ChatResponse(text="I considered the second test."),
            ChatResponse(text="No file yet.", stop_reason="output_limit"),
            _write_test(TEST_TWO),
            ChatResponse(),
        ]
    )
    _install_providers(monkeypatch, mapper=mapper, architect=architect)

    result = _cli("plan")

    assert result.exit_code == 0, result.output
    assert "Warning:" in result.output
    assert "HEAD" in result.output
    assert not read_tasks(repo).greenfield
    assert (repo / ".relay/REPO_MAP.md").read_bytes() == b"# Repo map\nmain.txt\n"
    journal = read_ledger(repo / ".relay/plan/ledger.jsonl")
    assert len(mapper.requests) == 1
    assert len({call.session_id for call in journal.calls if call.task == "T-1"}) == 1
    assert len({call.session_id for call in journal.calls if call.task == "T-2"}) == 2
    assert (repo / ".relay/acceptance/T-1" / TEST_ONE).is_file()
    assert (repo / ".relay/acceptance/T-2" / TEST_TWO).is_file()
    events = read_events(repo / ".relay/plan/events.jsonl")
    assert [
        event.code for event in events.records if isinstance(event, WarningEvent)
    ] == ["output_truncated"]
    assert "output_truncated" in _cli("report").output


def test_plan_cap_preserves_live_files_after_a_staged_write(
    repo: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    config = repo / "relay.toml"
    with config.open("a", encoding="utf-8") as file:
        file.write("\n[caps]\nplan_usd = 0.3\n")
    relay = repo / ".relay"
    live = {
        "SPEC.md": b"live spec",
        "INVARIANTS.md": b"live invariants",
        "tasks.json": b"live tasks",
        "acceptance/T-0/old.py": b"old acceptance",
    }
    for name, value in live.items():
        path = relay / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(value)
    architect = FakeProvider(
        [
            ChatResponse(
                tool_calls=(
                    ToolCall(
                        id="spec", name="write_spec", arguments={"content": "# S-1 New"}
                    ),
                ),
                usage=Usage(input=10, output=200),
            )
        ]
    )
    _install_providers(monkeypatch, architect=architect)

    result = _cli("plan")

    assert result.exit_code != 0
    assert "caps.plan_usd" in result.output
    assert len(architect.requests) == 1
    assert (relay / "plan/staging/SPEC.md").read_bytes() == b"# S-1 New"
    assert {name: (relay / name).read_bytes() for name in live} == live


def test_plan_limits_mapper_to_two_reruns(
    repo: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _source_commit(repo)
    mapper = FakeProvider([ChatResponse(text="A map in prose.")] * 3)
    _install_providers(monkeypatch, mapper=mapper)

    result = _cli("plan")

    assert result.exit_code != 0
    assert "2 reruns" in result.output
    assert "write_repo_map" in result.output
    journal = read_ledger(repo / ".relay/plan/ledger.jsonl")
    assert len({call.session_id for call in journal.calls}) == 3
    assert not (repo / ".relay/REPO_MAP.md").exists()


def test_plan_refuses_unfinished_run_before_writing_staging(
    repo: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _source_commit(repo)
    head = git_checked(repo, "rev-parse", "HEAD").decode().strip()
    current = CurrentRun(
        run_id="abc123",
        base_commit=head,
        integration_branch="relay/integration",
        plan_hash="0" * 64,
    )
    relay = repo / ".relay"
    atomic_write_json(relay / "current_run.json", current)
    append_event(
        relay / "runs/abc123/events.jsonl",
        RunStarted(
            ts=NOW,
            run_id=current.run_id,
            base_commit=head,
            plan_hash=current.plan_hash,
            initial_tier="standard",
        ),
    )
    _install_providers(monkeypatch)

    result = _cli("plan")

    assert result.exit_code != 0
    assert "relay reset" in result.output
    assert not (relay / "plan/staging").exists()


def test_status_reports_torn_planning_journal_read_only(repo: Path) -> None:
    ledger = repo / ".relay/plan/ledger.jsonl"
    ledger.parent.mkdir()
    ledger.write_bytes(b'{"call_id":')

    result = _cli("status")

    assert result.exit_code == 0, result.output
    assert "incomplete JSONL record" in result.output
    assert ledger.read_bytes() == b'{"call_id":'
    assert not (repo / ".relay/relay.lock").exists()


def _build(repo: Path, before: str, after: str) -> str:
    builder = FakeProvider(
        [
            _call("edit_file", path="main.txt", old=before, new=after),
            _call("finish", summary="Updated main.txt"),
        ]
    )
    auditor = FakeProvider([_call("submit_verdict", verdict="accept", findings=[])])

    def provider(config: RelayConfig, role: RoleName) -> FakeProvider:
        return {"builder": builder, "auditor": auditor}[role]

    return lifecycle.run(repo, provider_factory=provider).state


def test_done_then_replan_approve_and_run_rejects_prior_acceptance_collision(
    repo: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _source_commit(repo)
    architect = FakeProvider(
        [*_plan(_task(TEST_ONE)), _write_test(TEST_ONE), ChatResponse()]
    )
    _install_providers(monkeypatch, mapper=_mapper(), architect=architect)
    result = _cli("plan")
    assert result.exit_code == 0, result.output
    assert _cli("approve").exit_code == 0
    assert _build(repo, "before", "after") == "DONE"
    first = read_run(repo)
    assert first is not None and first.done is not None
    first_events = first.events_path.read_bytes()
    git_checked(repo, "merge", "--ff-only", "relay/integration")

    architect = FakeProvider(
        [
            *_plan(_task(TEST_ONE)),
            *_plan(_task(TEST_TWO), spec="# S-1 Update main again\n"),
            _write_test(TEST_TWO, "after again"),
            ChatResponse(),
        ]
    )
    _install_providers(monkeypatch, mapper=_mapper(), architect=architect)
    result = _cli("plan")

    assert result.exit_code == 0, result.output
    assert any(
        "already tracked" in message.text for message in architect.requests[3].messages
    )
    assert not (repo / ".relay/acceptance/T-1" / TEST_ONE).exists()
    assert "Run state AWAITING_APPROVAL" in _cli("status").output
    assert _cli("approve").exit_code == 0
    assert _build(repo, "after", "after again") == "DONE"
    second = read_run(repo)
    assert second is not None and second.done is not None
    assert second.current.run_id != first.current.run_id
    assert first.events_path.read_bytes() == first_events
    assert git_checked(repo, "show", "relay/integration:main.txt") == b"after again\n"
    assert git_checked(repo, "show", f"relay/integration:{TEST_ONE}")
