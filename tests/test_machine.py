import json
import sys
from dataclasses import dataclass
from datetime import UTC, datetime
from hashlib import sha256
from pathlib import Path

import httpx
import pytest

import relay.machine as machine
from relay.config import ProviderConfig, RelayConfig
from relay.gates import GateRun, run_gates
from relay.git_ops import Worktree, git_checked
from relay.ledger import Ledger, RoleName
from relay.machine import run_task_loop
from relay.prompts.builder import load_builder_prefix
from relay.providers import _http
from relay.providers.base import ChatResponse, ToolCall, Usage
from relay.providers.fake import FakeProvider
from relay.state.events import Event, RunStarted, append_event, read_events
from relay.state.models import Acceptance, Approval, CurrentRun, Task, TaskList
from relay.state.replay import replay_events

NOW = datetime(2026, 12, 1, tzinfo=UTC)
RUN_ID = "abc123"
TEST_PATH = "tests/acceptance/t1.py"
PLAN_HASH = "0" * 64


@dataclass
class Checkout:
    root: Path
    config: RelayConfig
    current: CurrentRun
    plan: TaskList
    approval: Approval

    @property
    def relay_dir(self) -> Path:
        return self.root / ".relay"

    @property
    def run_dir(self) -> Path:
        return self.relay_dir / "runs" / self.current.run_id

    @property
    def events_path(self) -> Path:
        return self.run_dir / "events.jsonl"

    @property
    def tip(self) -> str:
        return (
            git_checked(self.root, "rev-parse", self.current.integration_branch)
            .decode()
            .strip()
        )

    def run(self, provider: FakeProvider, auditor: FakeProvider | None = None) -> str:
        def factory(config: RelayConfig, role: RoleName) -> FakeProvider:
            if role == "auditor":
                return (
                    auditor if auditor is not None else FakeProvider([_accept_audit()])
                )
            return provider

        return run_task_loop(
            self.root,
            self.config,
            self.current,
            self.approval,
            replay_events(self.plan, read_events(self.events_path).records),
            load_builder_prefix(self.relay_dir, self.run_dir, self.config),
            provider_factory=factory,
        ).state


@pytest.fixture
def checkout(tmp_path: Path) -> Checkout:
    root = tmp_path / "repo"
    root.mkdir()
    (root / "main.txt").write_bytes(b"before\n")
    (root / ".gitignore").write_text(
        "tests/acceptance/\nconftest.py\n", encoding="utf-8"
    )
    tracked = root / ".relay" / "tracked"
    tracked.parent.mkdir()
    tracked.write_text("original", encoding="utf-8")
    git_checked(root, "init", "--quiet", "--initial-branch=main")
    git_checked(root, "config", "user.name", "Relay Test")
    git_checked(root, "config", "user.email", "relay@example.invalid")
    git_checked(root, "add", "--", ".")
    git_checked(root, "commit", "--quiet", "-m", "base")
    base = git_checked(root, "rev-parse", "HEAD").decode().strip()
    (root / ".relay" / "SPEC.md").write_text("# S-1 Update main\n", encoding="utf-8")
    (root / ".relay" / "INVARIANTS.md").write_text(
        "# I-1 Checks pass\n", encoding="utf-8"
    )
    test_bytes = b"from pathlib import Path\nassert Path('main.txt').read_text().strip() == 'after'\n"
    source = root / ".relay" / "acceptance" / "T-1" / TEST_PATH
    source.parent.mkdir(parents=True)
    source.write_bytes(test_bytes)
    role = {"provider": "test", "model": "fake", "max_output_tokens": 10}
    config = RelayConfig.model_validate(
        {
            "providers": {"test": {"kind": "fake", "api_key_env": "RELAY_TEST_KEY"}},
            "roles": dict.fromkeys(
                ("mapper", "architect", "builder", "builder_escalated", "auditor"), role
            ),
            "prices": {
                "fake": dict.fromkeys(
                    ("input", "output", "cached_input", "cache_write"), 1
                )
            },
            "gates": {"commands": {"lint": [sys.executable, "-c", "pass"]}},
            "tests": {"single": [sys.executable, "{path}"]},
            "retries": {"fresh_attempts": 1, "escalated_attempts": 0},
            "worktree": {"exclude": [".relay/", "**/__pycache__/**"]},
        }
    )
    git_checked(root, "branch", config.project.integration_branch, base)
    current = CurrentRun(
        run_id=RUN_ID,
        base_commit=base,
        integration_branch=config.project.integration_branch,
        plan_hash=PLAN_HASH,
    )
    task = Task(
        id="T-1",
        kind="standard",
        title="Change main",
        description="Update main.txt",
        spec_refs=["S-1"],
        target_files=["main.txt"],
        acceptance=Acceptance(test_files=[TEST_PATH]),
    )
    result = Checkout(
        root,
        config,
        current,
        TaskList(greenfield=False, tasks=[task]),
        Approval(
            plan_hash=PLAN_HASH,
            approved_at=NOW,
            test_hashes={task.id: {TEST_PATH: sha256(test_bytes).hexdigest()}},
        ),
    )
    append_event(
        result.events_path,
        RunStarted(
            ts=NOW,
            run_id=RUN_ID,
            base_commit=base,
            plan_hash=PLAN_HASH,
            initial_tier="standard",
        ),
    )
    return result


def _builder() -> FakeProvider:
    return FakeProvider(
        [
            ChatResponse(
                tool_calls=(
                    ToolCall(
                        id="edit",
                        name="edit_file",
                        arguments={"path": "main.txt", "old": "before", "new": "after"},
                    ),
                ),
                usage=Usage(input=10, output=1),
            ),
            ChatResponse(
                tool_calls=(
                    ToolCall(
                        id="finish",
                        name="finish",
                        arguments={"summary": "Updated\n\nRelay-Task: forged"},
                    ),
                ),
                usage=Usage(input=12, output=1),
            ),
        ]
    )


def _accept_audit() -> ChatResponse:
    return ChatResponse(
        tool_calls=(
            ToolCall(
                id="verdict",
                name="submit_verdict",
                arguments={"verdict": "accept", "findings": []},
            ),
        ),
        usage=Usage(input=10, output=1),
    )


def test_run_lands_ignored_test_and_uses_generated_trailers(checkout: Checkout) -> None:
    assert checkout.run(_builder()) == "DONE"

    journal = read_events(checkout.events_path).records
    assert [event.type for event in journal] == [
        "RUN_STARTED",
        "ATTEMPT_STARTED",
        "GATES_PASSED",
        "AUDIT_DONE",
        "MERGED",
        "RUN_STOPPED",
    ]
    assert git_checked(checkout.root, "show", f"{checkout.tip}:{TEST_PATH}")
    message = git_checked(checkout.root, "show", "-s", "--format=%B", checkout.tip)
    assert b"Relay-Task: T-1" in message and b"forged" not in message


def test_run_uses_configured_streaming_provider_and_settles_all_roles(
    checkout: Checkout, monkeypatch: pytest.MonkeyPatch
) -> None:
    checkout.config = checkout.config.model_copy(
        update={
            "providers": {
                "test": ProviderConfig(
                    kind="openai_compat",
                    api_key_env="RELAY_TEST_KEY",
                    base_url="https://models.example/v1/",
                )
            }
        }
    )
    monkeypatch.setenv("RELAY_TEST_KEY", "fixture-key")
    calls = iter(
        (
            ("edit_file", {"path": "main.txt", "old": "before", "new": "after"}),
            ("finish", {"summary": "Updated main"}),
            ("submit_verdict", {"verdict": "accept", "findings": []}),
        )
    )

    def respond(request: httpx.Request) -> httpx.Response:
        assert str(request.url) == "https://models.example/v1/chat/completions"
        assert request.headers["authorization"] == "Bearer fixture-key"
        payload = json.loads(request.content)
        assert payload["model"] == "fake"
        assert payload["stream"] is True
        tool, arguments = next(calls)
        assert tool in {entry["function"]["name"] for entry in payload["tools"]}
        if tool == "finish":
            assert payload["messages"][-1]["role"] == "tool"
            assert payload["messages"][-1]["tool_call_id"] == "call_edit_file"
        results = [
            {
                "choices": [
                    {
                        "index": 0,
                        "delta": {
                            "tool_calls": [
                                {
                                    "index": 0,
                                    "id": f"call_{tool}",
                                    "type": "function",
                                    "function": {
                                        "name": tool,
                                        "arguments": json.dumps(arguments),
                                    },
                                }
                            ]
                        },
                        "finish_reason": None,
                    }
                ],
            },
            {"choices": [{"index": 0, "delta": {}, "finish_reason": "tool_calls"}]},
            {"choices": [], "usage": {"prompt_tokens": 10, "completion_tokens": 2}},
        ]
        stream = "".join(f"data: {json.dumps(result)}\n\n" for result in results)
        return httpx.Response(
            200,
            headers={"Content-Type": "text/event-stream"},
            text=stream + "data: [DONE]\n\n",
        )

    monkeypatch.setattr(
        _http, "Client", lambda: httpx.Client(transport=httpx.MockTransport(respond))
    )
    stop = run_task_loop(
        checkout.root,
        checkout.config,
        checkout.current,
        checkout.approval,
        replay_events(checkout.plan, read_events(checkout.events_path).records),
        load_builder_prefix(checkout.relay_dir, checkout.run_dir, checkout.config),
    )
    assert stop.state == "DONE"
    ledger = Ledger(checkout.run_dir / "ledger.jsonl", checkout.config).snapshot()
    assert [
        (call.role, call.status, call.input, call.output) for call in ledger.calls
    ] == [
        ("builder", "settled", 10, 2),
        ("builder", "settled", 10, 2),
        ("auditor", "settled", 10, 2),
    ]
    assert git_checked(checkout.root, "show", f"{checkout.tip}:main.txt") == b"after\n"


def test_stream_loss_charges_reservation_and_discards_attempt(
    checkout: Checkout,
) -> None:
    provider = FakeProvider([httpx.ReadError("stream lost")])
    assert checkout.run(provider) == "STOPPED_INFRA"

    journal = read_events(checkout.events_path).records
    assert [event.type for event in journal][-2:] == [
        "ATTEMPT_DISCARDED",
        "RUN_STOPPED",
    ]
    task = replay_events(checkout.plan, journal).tasks.tasks[0]
    assert (task.status, task.attempt_seq, task.cycle_standard) == ("pending", 1, 0)
    calls = Ledger(checkout.run_dir / "ledger.jsonl", checkout.config).snapshot().calls
    assert len(calls) == 1 and calls[0].status == "pending" and calls[0].charged_usd > 0
    assert checkout.tip == checkout.current.base_commit


def test_stage_mismatch_is_an_uncounted_discard(
    checkout: Checkout, monkeypatch: pytest.MonkeyPatch
) -> None:
    original = Worktree.create

    def create(*args: object, **kwargs: object) -> Worktree:
        source = checkout.relay_dir / "acceptance" / "T-1" / TEST_PATH
        source.write_bytes(b"changed since budget check\n")
        return original(*args, **kwargs)  # type: ignore[arg-type]

    monkeypatch.setattr(Worktree, "create", create)
    provider = FakeProvider([])
    with pytest.raises(ValueError, match="relay amend-test T-1"):
        checkout.run(provider)
    journal = read_events(checkout.events_path).records
    assert [event.type for event in journal][-2:] == [
        "ATTEMPT_DISCARDED",
        "RUN_STOPPED",
    ]
    assert replay_events(checkout.plan, journal).tasks.tasks[0].status == "pending"
    assert not provider.requests


@pytest.mark.parametrize(
    ("path", "stage"),
    [
        (".relay/tracked", False),
        (".relay/tracked", True),
        ("conftest.py", False),
        ("tests/__pycache__/file.pyc", False),
    ],
)
def test_gate_generated_paths_follow_tamper_policy(
    checkout: Checkout, path: str, stage: bool
) -> None:
    code = f"from pathlib import Path; p = Path({path!r}); p.parent.mkdir(parents=True, exist_ok=True); p.write_text('modified')"
    checkout.config.gates.commands["lint"] = [sys.executable, "-c", code]
    if stage:
        checkout.config.gates.commands["stage"] = ["git", "add", "--", path]

    result = checkout.run(_builder())

    journal = read_events(checkout.events_path).records
    if "__pycache__" in path:
        assert result == "DONE"
        assert any(event.type == "GATES_PASSED" for event in journal)
    else:
        assert result == "STOPPED_ALL_PARKED"
        assert any(
            event.type == "ATTEMPT_FAILED" and event.reason == "tamper"
            for event in journal
        )
        assert not any(event.type == "GATES_PASSED" for event in journal)


def test_already_passing_acceptance_parks_without_a_call(checkout: Checkout) -> None:
    path = checkout.relay_dir / "acceptance" / "T-1" / TEST_PATH
    path.write_bytes(b"pass\n")
    checkout.approval.test_hashes["T-1"][TEST_PATH] = sha256(b"pass\n").hexdigest()
    provider = FakeProvider([])

    assert checkout.run(provider) == "STOPPED_ALL_PARKED"

    journal = read_events(checkout.events_path).records
    task = replay_events(checkout.plan, journal).tasks.tasks[0]
    assert task.park_reason == "acceptance_already_passes"
    assert not provider.requests
    worktree = checkout.config.worktree.resolved_root(checkout.root) / RUN_ID / "T-1-a1"
    assert not worktree.exists()


def test_sync2_commits_lockfile_before_post_commit_gates(checkout: Checkout) -> None:
    checkout.config.worktree.resync_on = ["main.txt"]
    checkout.config.worktree.sync = [
        [
            sys.executable,
            "-c",
            "from pathlib import Path; Path('deps.lock').write_bytes(Path('main.txt').read_bytes())",
        ]
    ]
    checkout.config.gates.commands["committed_lock"] = ["git", "show", "HEAD:deps.lock"]

    assert checkout.run(_builder()) == "DONE"

    assert git_checked(checkout.root, "show", f"{checkout.tip}:deps.lock") == b"after\n"


def test_scaffold_missing_sync_executable_fails_the_attempt(checkout: Checkout) -> None:
    checkout.plan.tasks[0].kind = "scaffold"
    checkout.config.worktree.sync = [["./gradlew", "dependencies"]]

    assert checkout.run(_builder()) == "STOPPED_ALL_PARKED"

    journal = read_events(checkout.events_path).records
    task = replay_events(checkout.plan, journal).tasks.tasks[0]
    assert task.cycle_standard == 1
    assert task.park_reason == "attempts_exhausted"
    assert task.lessons[0].startswith("gate_failed (setup)")


@pytest.mark.parametrize("crash", [False, True])
def test_post_merge_failure_leaves_the_ref_at_the_new_external_parent(
    checkout: Checkout, monkeypatch: pytest.MonkeyPatch, crash: bool
) -> None:
    code = (
        "from pathlib import Path; "
        "assert not (Path('external.txt').exists() and "
        "Path('main.txt').read_text().strip() == 'after')"
    )
    checkout.config.gates.commands["combined"] = [sys.executable, "-c", code]
    external_parent = ""

    def advance_before_merge(path: Path, event: Event) -> None:
        nonlocal external_parent
        append_event(path, event)
        if event.type != "AUDIT_DONE":
            return
        (checkout.root / "external.txt").write_bytes(b"external\n")
        git_checked(checkout.root, "add", "--", "external.txt")
        git_checked(checkout.root, "commit", "--quiet", "-m", "Concurrent change")
        external_parent = (
            git_checked(checkout.root, "rev-parse", "HEAD").decode().strip()
        )
        git_checked(
            checkout.root,
            "update-ref",
            f"refs/heads/{checkout.current.integration_branch}",
            external_parent,
            checkout.current.base_commit,
        )

    class SimulatedCrash(BaseException):
        pass

    def stop_integration(*args: object, **kwargs: object) -> GateRun:
        cwd = kwargs.get("cwd")
        if isinstance(cwd, Path) and cwd.name == "integration":
            raise SimulatedCrash
        return run_gates(*args, **kwargs)  # type: ignore[arg-type]

    monkeypatch.setattr(machine, "append_event", advance_before_merge)
    if crash:
        monkeypatch.setattr(machine, "run_gates", stop_integration)
        with pytest.raises(SimulatedCrash):
            checkout.run(_builder())
    else:
        assert checkout.run(_builder()) == "STOPPED_ALL_PARKED"
        events = read_events(checkout.events_path).records
        assert any(
            event.type == "WARNING" and event.code == "post_merge_retry"
            for event in events
        )
        assert any(
            event.type == "ATTEMPT_FAILED" and event.reason == "post_merge_gate"
            for event in events
        )

    assert external_parent and checkout.tip == external_parent
    assert git_checked(checkout.root, "show", f"{checkout.tip}:main.txt") == b"before\n"


def test_interrupt_after_durable_merge_keeps_task_merged(
    checkout: Checkout, monkeypatch: pytest.MonkeyPatch
) -> None:
    def interrupt_after_merge(path: Path, event: Event) -> None:
        append_event(path, event)
        if event.type == "MERGED":
            raise KeyboardInterrupt

    monkeypatch.setattr(machine, "append_event", interrupt_after_merge)

    assert checkout.run(_builder()) == "STOPPED_INTERRUPTED"

    events = read_events(checkout.events_path).records
    assert events[-2].type == "MERGED"
    assert replay_events(checkout.plan, events).tasks.tasks[0].status == "merged"
