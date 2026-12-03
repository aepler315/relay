import sys
from collections.abc import Callable, Iterator
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path

import httpx
import pytest
from pydantic import JsonValue

from relay.budget import builder_first_call_reservation, prepare_builder_start
from relay.config import ContextConfig, GuillotineConfig, PriceConfig, RelayConfig
from relay.git_ops import Worktree, git_checked
from relay.ledger import CapExceeded, Ledger
from relay.prompts.builder import load_builder_prefix
from relay.providers.base import (
    Capabilities,
    ChatRequest,
    ChatResponse,
    ToolCall,
    Usage,
)
from relay.providers.fake import FakeProvider
from relay.roles.builder import BuilderResult, run_builder
from relay.state.events import DecisionNoted, WarningEvent, read_events
from relay.state.io import read_jsonl
from relay.state.models import Acceptance, Task, Tier

NOW = datetime(2026, 12, 1, tzinfo=UTC)
TURN_LIMIT = "turn tool-call or byte limit exceeded; split across turns"


@dataclass
class Attempt:
    config: RelayConfig
    task: Task
    worktree: Worktree
    relay_dir: Path
    run_dir: Path
    base_commit: str

    @property
    def cwd(self) -> Path:
        return self.worktree.path

    @property
    def attempt_dir(self) -> Path:
        return self.run_dir / "attempts" / self.task.id / str(self.task.attempt_seq)

    def run(
        self, provider: FakeProvider, *, clock: Callable[[], float] = lambda: 0.0
    ) -> BuilderResult:
        return run_builder(
            self.config,
            provider,
            task=self.task,
            cwd=self.cwd,
            relay_dir=self.relay_dir,
            run_dir=self.run_dir,
            base_commit=self.base_commit,
            sync=self.worktree.sync,
            now=lambda: NOW,
            clock=clock,
        )


def _command(code: str) -> list[str]:
    return [sys.executable, "-c", code]


@pytest.fixture
def attempt(tmp_path: Path) -> Iterator[Attempt]:
    repo = tmp_path / "checkout"
    repo.mkdir()
    (repo / "main.txt").write_bytes(b"before\n")
    (repo / ".gitattributes").write_bytes(b"main.txt -text\n")
    git_checked(repo, "init", "--quiet", "--initial-branch=main")
    git_checked(repo, "add", "--", ".gitattributes", "main.txt")
    git_checked(
        repo,
        "-c",
        "user.name=Relay Tests",
        "-c",
        "user.email=relay@example.invalid",
        "commit",
        "--quiet",
        "-m",
        "base",
    )
    base = git_checked(repo, "rev-parse", "HEAD").decode().strip()
    git_checked(repo, "branch", "relay/integration", base)
    relay_dir = repo / ".relay"
    relay_dir.mkdir()
    (relay_dir / "SPEC.md").write_text("# S-1 Behavior\n", encoding="utf-8")
    (relay_dir / "INVARIANTS.md").write_text("# I-1 Safety\n", encoding="utf-8")
    role = {"provider": "local", "model": "model", "max_output_tokens": 10}
    config = RelayConfig.model_validate(
        {
            "providers": {"local": {"kind": "fake", "api_key_env": "RELAY_TEST_KEY"}},
            "roles": dict.fromkeys(
                ("mapper", "architect", "builder", "builder_escalated", "auditor"),
                role,
            ),
            "prices": {
                "model": dict.fromkeys(
                    ("input", "cached_input", "cache_write", "output"), 0
                )
            },
            "gates": {
                "commands": {
                    "lint": _command("pass"),
                    "test": _command(
                        "print('ERROR: checks failed'); raise SystemExit(1)"
                    ),
                }
            },
            "tests": {"single": [*_command("pass"), "{path}"]},
        }
    )
    task = Task(
        id="T-001",
        kind="standard",
        title="Change main",
        description="Update the text",
        spec_refs=["S-1"],
        target_files=["main.txt"],
        acceptance=Acceptance(test_files=[]),
        attempt_seq=1,
    )
    worktree = Worktree.create(
        repo, config.worktree, "abc123", "T-001-a1", base, attempt=True
    )
    yield Attempt(
        config, task, worktree, relay_dir, relay_dir / "runs" / "abc123", base
    )
    worktree.teardown()


def _call(name: str, call_id: str = "call", **arguments: JsonValue) -> ToolCall:
    return ToolCall(id=call_id, name=name, arguments=arguments)


def _turn(*calls: ToolCall, usage: Usage | None = None) -> ChatResponse:
    return ChatResponse(tool_calls=calls, stop_reason="tool_calls", usage=usage)


def _edit() -> ToolCall:
    return _call("edit_file", path="main.txt", old="before", new="after")


def _finish() -> ChatResponse:
    return _turn(_call("finish", summary="Updated main"))


def test_two_call_task_persists_prefix_transcript_and_ledger(attempt: Attempt) -> None:
    provider = FakeProvider(
        [_turn(_edit(), usage=Usage(input=20, output=4)), _finish()],
        capabilities=Capabilities(caching=True),
    )

    result = attempt.run(provider)

    assert result.summary == "Updated main"
    assert result.failure is None
    assert (attempt.cwd / "main.txt").read_bytes() == b"after\n"
    first, second = provider.requests
    assert first.system == second.system
    assert first.system_cache_breakpoint and second.system_cache_breakpoint
    assert first.messages == second.messages[:1]
    assert second.messages[-1].cache_breakpoint
    assert second.messages[-1].tool_call_id == _edit().id
    assert (attempt.run_dir / "prefix.json").is_file()
    assert (attempt.attempt_dir / "transcript.json").is_file()
    ledger = read_jsonl(attempt.run_dir / "ledger.jsonl").records
    assert [item["status"] for item in ledger] == ["pending", "settled", "pending"]
    assert len({item["session_id"] for item in ledger}) == 1
    assert (
        ledger[0]["local_input_estimate"]
        == (len((first.system + first.messages[0].text).encode("utf-8")) + 2) // 3
    )


def test_progress_tracks_turns_tail_and_tool_names(attempt: Attempt) -> None:
    provider = FakeProvider(
        [
            _turn(_edit(), usage=Usage(input=20, output=4)),
            _turn(
                _call("finish", "final", summary="Done"),
                usage=Usage(input=80, output=4),
            ),
        ]
    )
    updates: list[tuple[int, int, str | None]] = []
    run_builder(
        attempt.config,
        provider,
        task=attempt.task,
        cwd=attempt.cwd,
        relay_dir=attempt.relay_dir,
        run_dir=attempt.run_dir,
        base_commit=attempt.base_commit,
        progress=lambda turn, tail, tool: updates.append((turn, tail, tool)),
    )

    assert updates[0] == (0, 0, None)
    assert any(
        turn == 1 and tail > 0 and tool == "edit_file" for turn, tail, tool in updates
    )
    assert updates[-1][0] == 2
    assert updates[-1][1] >= 60
    assert updates[-1][2] == "finish"


def test_checkpoint_stops_after_recording_completed_tool(attempt: Attempt) -> None:
    first = _edit()
    second = _call("write_file", "second", path="second.txt", content="unexpected")
    provider = FakeProvider([_turn(first, second)])

    def checkpoint() -> None:
        if (attempt.cwd / "main.txt").read_bytes() == b"after\n":
            raise KeyboardInterrupt

    with pytest.raises(KeyboardInterrupt):
        run_builder(
            attempt.config,
            provider,
            task=attempt.task,
            cwd=attempt.cwd,
            relay_dir=attempt.relay_dir,
            run_dir=attempt.run_dir,
            base_commit=attempt.base_commit,
            checkpoint=checkpoint,
        )

    assert not (attempt.cwd / "second.txt").exists()
    transcript = (attempt.attempt_dir / "transcript.json").read_text(encoding="utf-8")
    assert f'"tool_call_id": "{first.id}"' in transcript


def test_first_call_quote_uses_integration_blob_and_matches_durable_reservation(
    attempt: Attempt,
) -> None:
    config = attempt.config
    config.prices["model"] = PriceConfig(
        input=1.123456789012345,
        cached_input=0.5,
        cache_write=3.12345678901234,
        output=5,
    )
    config.roles.builder = config.roles.builder.model_copy(update={"caching": True})
    repo = attempt.relay_dir.parent
    git_checked(repo, "switch", "--detach", "HEAD")
    (repo / "main.txt").write_text("integration café\n", encoding="utf-8")
    (attempt.relay_dir / "private.txt").write_text(
        "hidden file bytes", encoding="utf-8"
    )
    git_checked(repo, "add", "--", "main.txt", ".relay/private.txt")
    git_checked(
        repo,
        "-c",
        "user.name=Relay Tests",
        "-c",
        "user.email=relay@example.invalid",
        "commit",
        "-m",
        "integration",
    )
    tip = git_checked(repo, "rev-parse", "HEAD").decode().strip()
    git_checked(repo, "branch", "--force", "relay/integration", tip)
    git_checked(repo, "switch", "main")
    (repo / "main.txt").write_text("dirty main checkout\n", encoding="utf-8")
    path = "tests/acceptance/test_main.py"
    attempt.task.acceptance.test_files.append(path)
    attempt.task.context_files.append(".relay/private.txt")
    test_file = attempt.relay_dir / "acceptance" / attempt.task.id / path
    test_file.parent.mkdir(parents=True)
    test_file.write_text("approved test content\n", encoding="utf-8")
    prefix = load_builder_prefix(attempt.relay_dir, attempt.run_dir, config)
    start = prepare_builder_start(
        config,
        repo=repo,
        integration_tip=tip,
        base_commit=attempt.base_commit,
        relay_dir=attempt.relay_dir,
        prefix=prefix,
        task=attempt.task,
    )
    provider = FakeProvider([_finish()])
    quote = builder_first_call_reservation(
        config, attempt.task.tier, start, provider.capabilities()
    )

    result = run_builder(
        config,
        provider,
        task=attempt.task,
        cwd=attempt.cwd,
        relay_dir=attempt.relay_dir,
        run_dir=attempt.run_dir,
        base_commit=attempt.base_commit,
        start=start,
    )

    assert result.summary == "Updated main"
    (request,) = provider.requests
    body = request.messages[0].text
    assert "M\tmain.txt" in body
    assert "integration café" in body
    assert "approved test content" in body
    assert "dirty main checkout" not in body
    assert "hidden file bytes" not in body
    assert request.system_cache_breakpoint
    (charge,) = Ledger(attempt.run_dir / "ledger.jsonl", config).snapshot().calls
    assert charge.charged_usd == quote


def test_tail_uses_moving_breakpoint_without_changing_prior_content(
    attempt: Attempt,
) -> None:
    provider = FakeProvider(
        [_turn(_edit()), _turn(_call("read_file", path="main.txt")), _finish()],
        capabilities=Capabilities(caching=True),
    )
    attempt.run(provider)

    _, second, third = provider.requests
    assert second.messages[-1].cache_breakpoint
    assert not third.messages[len(second.messages) - 1].cache_breakpoint
    assert third.messages[-1].cache_breakpoint
    assert tuple(
        m.model_dump_json(exclude={"cache_breakpoint"}) for m in second.messages
    ) == tuple(
        m.model_dump_json(exclude={"cache_breakpoint"})
        for m in third.messages[: len(second.messages)]
    )


@pytest.mark.parametrize("limit", ["bytes", "calls"])
def test_turn_limits_return_fixed_replies_without_running_remaining_calls(
    attempt: Attempt, limit: str
) -> None:
    attempt.config.context = ContextConfig(
        turn_output_max_bytes=4 if limit == "bytes" else 40,
        max_tool_calls_per_turn=1 if limit == "calls" else 8,
    )
    provider = FakeProvider(
        [
            _turn(
                _call("read_file", "first", path="main.txt"),
                _call(
                    "write_file", "second", path="second.txt", content="must not run"
                ),
                _call("write_file", "third", path="third.txt", content="must not run"),
            ),
            _finish(),
        ]
    )

    assert attempt.run(provider).failure is None
    replies = provider.requests[1].messages[2:]
    assert [reply.tool_call_id for reply in replies] == ["first", "second", "third"]
    assert 0 < len(replies[0].text.encode("utf-8")) <= 40
    if limit == "bytes":
        assert len(replies[0].text.encode("utf-8")) == 4
    assert [reply.text for reply in replies[1:]] == [TURN_LIMIT, TURN_LIMIT]
    assert not (attempt.cwd / "second.txt").exists()
    assert not (attempt.cwd / "third.txt").exists()


def test_batched_finish_is_rejected_and_invalid_arguments_stay_in_session(
    attempt: Attempt,
) -> None:
    provider = FakeProvider(
        [
            _turn(_edit(), _call("finish", "bad-finish", summary="premature")),
            _turn(_call("write_file", path="other.txt")),
            _finish(),
        ]
    )

    assert attempt.run(provider).summary == "Updated main"
    assert provider.requests[1].messages[-1].tool_call_id == "bad-finish"
    assert "finish" in provider.requests[1].messages[-1].text
    assert "error" in provider.requests[2].messages[-1].text.lower()
    assert not (attempt.cwd / "other.txt").exists()
    assert (attempt.cwd / "main.txt").read_bytes() == b"after\n"


@pytest.mark.parametrize("truncated", [False, True])
def test_tool_free_turn_prompts_a_plain_user_nudge(
    attempt: Attempt, truncated: bool
) -> None:
    first = ChatResponse(
        text="Working on it" if not truncated else "",
        stop_reason="output_limit" if truncated else "end_turn",
        tool_calls=(_edit(),) if truncated else (),
    )
    provider = FakeProvider([first, _finish()])

    assert attempt.run(provider).summary == "Updated main"
    _, assistant, nudge = provider.requests[1].messages
    assert assistant.role == "assistant" and assistant.text and not assistant.tool_calls
    assert nudge.role == "user" and nudge.tool_call_id is None
    assert "smaller" in nudge.text if truncated else "finish" in nudge.text
    assert (attempt.cwd / "main.txt").read_bytes() == b"before\n"
    events = read_events(attempt.run_dir / "events.jsonl").records
    assert [event.code for event in events if isinstance(event, WarningEvent)] == (
        ["output_truncated"] if truncated else []
    )


def test_decision_is_journaled_without_committing_attempt_decisions(
    attempt: Attempt,
) -> None:
    provider = FakeProvider(
        [
            _turn(
                _call(
                    "note_decision",
                    text=" Use\n the simpler approach. ",
                    files=["main.txt"],
                )
            ),
            _finish(),
        ]
    )

    attempt.run(provider)

    (event,) = read_events(attempt.run_dir / "events.jsonl").records
    assert isinstance(event, DecisionNoted)
    assert event.ts == NOW and event.text == "Use the simpler approach."
    assert not (attempt.relay_dir / "DECISIONS.md").exists()


def test_two_consecutive_tool_free_responses_stop_attempt(attempt: Attempt) -> None:
    provider = FakeProvider([ChatResponse(stop_reason="output_limit"), ChatResponse()])

    failure = attempt.run(provider).failure

    assert failure is not None and failure.reason == "no_tool_call"
    assert len(provider.requests) == 2


def test_max_turns_stops_before_running_extra_turns_tools(attempt: Attempt) -> None:
    attempt.config.guillotine = GuillotineConfig(max_turns=1)
    provider = FakeProvider(
        [_turn(_call("read_file", path="main.txt")), _turn(_edit())]
    )

    failure = attempt.run(provider).failure

    assert failure is not None and failure.reason == "max_turns"
    assert (attempt.cwd / "main.txt").read_bytes() == b"before\n"


def test_no_edit_spin_counts_completed_turns(attempt: Attempt) -> None:
    attempt.config.guillotine = GuillotineConfig(no_edit_turns=2)
    read = _turn(_call("read_file", path="main.txt"))
    provider = FakeProvider([read, _turn(_edit()), read, read])

    failure = attempt.run(provider).failure

    assert failure is not None and failure.reason == "no_edit_spin"
    assert failure.touched_files == ["main.txt"]
    assert len(provider.requests) == 4


def test_tail_budget_kills_after_tool_result_before_next_call(attempt: Attempt) -> None:
    attempt.config.guillotine = GuillotineConfig(tail_tokens=100)
    (attempt.cwd / "big.txt").write_text("a" * 450, encoding="utf-8")
    provider = FakeProvider(
        [
            _turn(
                _call("read_file", "large", path="big.txt"),
                _call("write_file", "late", path="never.txt", content="must not run"),
            )
        ]
    )

    failure = attempt.run(provider).failure

    assert failure is not None and failure.reason == "tail_tokens"
    assert len(provider.requests) == 1
    assert not (attempt.cwd / "never.txt").exists()


def test_wall_clock_starts_at_first_call_and_checks_response(attempt: Attempt) -> None:
    attempt.config.guillotine = GuillotineConfig(wall_clock_minutes=1)

    class SlowProvider(FakeProvider):
        elapsed = 1000.0

        def complete(self, req: ChatRequest) -> ChatResponse:
            self.elapsed += 61
            return super().complete(req)

    provider = SlowProvider([_turn(_edit())])

    failure = attempt.run(provider, clock=lambda: provider.elapsed).failure

    assert failure is not None and failure.reason == "wall_clock"
    assert (attempt.cwd / "main.txt").read_bytes() == b"before\n"


def test_wall_clock_excludes_first_reservation(attempt: Attempt) -> None:
    attempt.config.guillotine = GuillotineConfig(wall_clock_minutes=1)

    class SlowReservationProvider(FakeProvider):
        elapsed = 0.0

        def capabilities(self) -> Capabilities:
            self.elapsed += 61
            return super().capabilities()

    provider = SlowReservationProvider([_finish()])

    assert (
        attempt.run(provider, clock=lambda: provider.elapsed).summary == "Updated main"
    )


@pytest.mark.parametrize("tier", ["standard", "escalated"])
def test_attempt_cap_blocks_next_dispatch_for_both_tiers(
    attempt: Attempt, tier: Tier
) -> None:
    attempt.task.tier = tier
    attempt.config.caps.attempt_usd = 1
    attempt.config.caps.escalated_attempt_usd = 1
    attempt.config.prices["model"] = PriceConfig(
        input=0, cached_input=0, cache_write=0, output=100000
    )
    provider = FakeProvider(
        [_turn(_edit(), usage=Usage(input=1, output=10)), _finish()]
    )

    failure = attempt.run(provider).failure

    assert failure is not None and failure.reason == "attempt_cap"
    assert len(provider.requests) == 1
    assert (attempt.attempt_dir / "failure_record.json").is_file()
    ledger = read_jsonl(attempt.run_dir / "ledger.jsonl").records
    assert ledger[0]["role"] == (
        "builder" if tier == "standard" else "builder_escalated"
    )


def test_run_cap_and_read_timeout_remain_uncounted_for_task_machine(
    attempt: Attempt,
) -> None:
    attempt.config.prices["model"] = PriceConfig(
        input=0, cached_input=0, cache_write=0, output=100000
    )
    attempt.config.caps.run_usd = 1
    provider = FakeProvider([httpx.ReadTimeout("stream cut off")])

    with pytest.raises(httpx.ReadTimeout, match="stream cut off"):
        attempt.run(provider)
    ledger = read_jsonl(attempt.run_dir / "ledger.jsonl").records
    assert [item["status"] for item in ledger] == ["pending"]
    with pytest.raises(CapExceeded) as error:
        attempt.run(provider)
    assert error.value.cap == "run_usd"
    assert len(provider.requests) == 1
    assert not (attempt.attempt_dir / "failure_record.json").exists()


def test_partial_gate_pass_keeps_other_gate_history(attempt: Attempt) -> None:
    attempt.config.guillotine = GuillotineConfig(same_failure_repeats=2)
    failing = _turn(_call("run_gates", names=["test"]))
    passing = _turn(_call("run_gates", names=["lint"]))
    provider = FakeProvider([failing, passing, failing])

    failure = attempt.run(provider).failure

    assert failure is not None and failure.reason == "same_failure"
    assert failure.failing_gate == "test"
    assert "checks failed" in failure.lesson
    assert len(provider.requests) == 3


def test_alternating_gate_failures_kill_attempt(attempt: Attempt) -> None:
    attempt.config.gates.commands["lint"] = _command(
        "print('ERROR: lint'); raise SystemExit(1)"
    )
    first = _turn(_call("run_gates", names=["lint"]))
    second = _turn(_call("run_gates", names=["test"]))

    failure = attempt.run(FakeProvider([first, second, first, second])).failure

    assert failure is not None and failure.reason == "oscillation"
