import signal
from collections.abc import Iterable
from pathlib import Path
from typing import Literal

import pytest
from test_machine import Checkout, _builder
from test_machine import checkout as checkout
from test_machine_regressions import _factory, _live_run, _write_live_config_and_plan

from relay import git_merge, lifecycle
from relay.config import RelayConfig
from relay.git_ops import Worktree, commit_tree, git_checked, registered_worktrees
from relay.ledger import RoleName, read_ledger
from relay.providers.base import ChatResponse, ToolCall, Usage
from relay.providers.fake import FakeProvider
from relay.state.events import read_events
from relay.state.models import TaskList
from relay.tools.auditor import AuditorTools, AuditToolResult
from relay.tools.builder import BuilderTools, ToolResult
from relay.tui import RunDashboard


@pytest.mark.parametrize("role", ["builder", "auditor"])
def test_sigint_finishes_the_current_tool_discards_and_resumes(
    checkout: Checkout,
    monkeypatch: pytest.MonkeyPatch,
    role: Literal["builder", "auditor"],
) -> None:
    _write_live_config_and_plan(checkout)
    lifecycle.approve(checkout.root)
    seen: list[str] = []
    turn = ChatResponse(
        tool_calls=tuple(
            ToolCall(id=call_id, name="read_file", arguments={"path": "main.txt"})
            for call_id in ("first", "second")
        ),
        usage=Usage(input=12, output=1),
    )

    def signal_during_tool(call: ToolCall) -> None:
        seen.append(call.id)
        if call.id == "first":
            signal.raise_signal(signal.SIGINT)
            signal.raise_signal(signal.SIGINT)
            seen.append("tool finished")

    run_builder_tool = BuilderTools.execute
    run_auditor_tool = AuditorTools.execute

    def builder_tool(
        self: BuilderTools, call: ToolCall, *, max_output_bytes: int | None = None
    ) -> ToolResult:
        signal_during_tool(call)
        return run_builder_tool(self, call, max_output_bytes=max_output_bytes)

    def auditor_tool(
        self: AuditorTools, call: ToolCall, *, max_output_bytes: int
    ) -> AuditToolResult:
        signal_during_tool(call)
        return run_auditor_tool(self, call, max_output_bytes=max_output_bytes)

    def factory(config: RelayConfig, selected: RoleName) -> FakeProvider:
        return FakeProvider([turn]) if selected == role else _builder()

    previous_handler = signal.getsignal(signal.SIGINT)
    with monkeypatch.context() as patch:
        if role == "builder":
            patch.setattr(BuilderTools, "execute", builder_tool)
        else:
            patch.setattr(AuditorTools, "execute", auditor_tool)
        stop = lifecycle.run(checkout.root, provider_factory=factory)
    assert signal.getsignal(signal.SIGINT) == previous_handler
    assert seen == ["first", "tool finished"]
    assert stop.state == "STOPPED_INTERRUPTED" and stop.reason is None

    active = _live_run(checkout)
    discard, stopped = read_events(active.events_path).records[-2:]
    assert discard.type == "ATTEMPT_DISCARDED" and discard.reason == "interrupted"
    assert discard.attempt_seq == 1 and stopped == stop
    projected = TaskList.model_validate_json(
        (active.relay_dir / "tasks.json").read_bytes()
    )
    (task,) = projected.tasks
    assert (
        task.status,
        task.attempt_seq,
        task.cycle_standard,
        task.cycle_escalated,
    ) == ("pending", 1, 0, 0)
    assert {Path(path) for path in registered_worktrees(active.root)} == {active.root}
    assert not git_checked(
        active.root, "branch", "--list", f"relay/{active.current.run_id}/*"
    )

    assert (
        lifecycle.resume(active.root, provider_factory=_factory(_builder())).state
        == "DONE"
    )
    events = read_events(active.events_path).records
    assert any(event.type == "RUN_RESUMED" for event in events)
    assert any(event.type == "MERGED" and event.attempt_seq == 2 for event in events)


@pytest.mark.parametrize("phase", ["stage", "merge"])
def test_sigint_precedes_failure_or_integration_publication(
    checkout: Checkout,
    monkeypatch: pytest.MonkeyPatch,
    phase: Literal["stage", "merge"],
) -> None:
    base = checkout.tip

    def empty_stage(worktree: Worktree) -> list[str]:
        signal.raise_signal(signal.SIGINT)
        return []

    def commit_then_interrupt(
        cwd: Path, parent: str, tree: str, message: str, *, api_key_envs: Iterable[str]
    ) -> str:
        candidate = commit_tree(cwd, parent, tree, message, api_key_envs=api_key_envs)
        signal.raise_signal(signal.SIGINT)
        return candidate

    if phase == "stage":
        monkeypatch.setattr(Worktree, "stage", empty_stage)
    else:
        monkeypatch.setattr(git_merge, "commit_tree", commit_then_interrupt)

    assert checkout.run(_builder()) == "STOPPED_INTERRUPTED"
    events = read_events(checkout.events_path).records
    discard = events[-2]
    assert discard.type == "ATTEMPT_DISCARDED" and discard.reason == "interrupted"
    assert not any(event.type in {"ATTEMPT_FAILED", "MERGED"} for event in events)
    assert checkout.tip == base


def test_sigint_during_dispatch_update_releases_unbilled_reservation(
    checkout: Checkout,
) -> None:
    class InterruptAtDispatch(RunDashboard):
        def builder_progress(
            self, turn: int, tail_tokens: int, last_tool: str | None
        ) -> None:
            signal.raise_signal(signal.SIGINT)

    _write_live_config_and_plan(checkout)
    lifecycle.approve(checkout.root)
    provider = _builder()
    with InterruptAtDispatch() as dashboard:
        stop = lifecycle.run(
            checkout.root, provider_factory=_factory(provider), dashboard=dashboard
        )

    assert stop.state == "STOPPED_INTERRUPTED"
    assert not provider.requests
    active = _live_run(checkout)
    (call,) = read_ledger(active.run_dir / "ledger.jsonl").calls
    assert call.status == "settled" and call.cost_usd == 0
