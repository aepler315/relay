"""Meter planning sessions and keep their conversations provider-valid."""

from collections.abc import Callable, Iterable, Iterator
from contextlib import contextmanager
from datetime import datetime
from pathlib import Path
from typing import Literal

from relay._git_fs import is_link
from relay.config import ContextConfig, RelayConfig, RoleConfig
from relay.ledger import CallSession, Ledger
from relay.providers.base import (
    ChatMessage,
    ChatRequest,
    Provider,
    ToolCall,
    ToolDefinition,
)
from relay.roles.turn import (
    TRUNCATION_NUDGE,
    TURN_LIMIT_REPLY,
    SessionTranscript,
    TurnBudget,
    assistant_message,
    message_bytes,
    token_count,
    tool_message,
)
from relay.state.events import Event, WarningEvent
from relay.state.io import atomic_write_json
from relay.tools.planning import PlanningTools


def _check_transcript_path(path: Path) -> None:
    directory = path.parent
    if directory.exists(follow_symlinks=False) and (
        is_link(directory) or not directory.is_dir()
    ):
        raise ValueError(f"Unsafe planning transcript directory: {directory}")
    if path.exists(follow_symlinks=False) and is_link(path):
        raise ValueError(f"Planning transcript cannot be a link: {path}")


@contextmanager
def _record_transcript(
    ledger: Ledger, session: CallSession, system: str, messages: list[ChatMessage]
) -> Iterator[None]:
    path = ledger.path.parent / "transcripts" / f"{session.session_id}.json"
    _check_transcript_path(path)
    try:
        yield
    finally:
        _check_transcript_path(path)
        atomic_write_json(
            path,
            SessionTranscript(
                session_id=session.session_id, prefix=system, messages=tuple(messages)
            ),
        )


def _execute_tool_turn(
    context: ContextConfig,
    tools: PlanningTools,
    definitions: tuple[ToolDefinition, ...],
    terminal_name: str | None,
    calls: tuple[ToolCall, ...],
    messages: list[ChatMessage],
) -> bool:
    available = {tool.name for tool in definitions}
    budget = TurnBudget(context.turn_output_max_bytes, context.max_tool_calls_per_turn)
    for index, call in enumerate(calls):
        if budget.exhausted(index):
            messages.append(tool_message(call, TURN_LIMIT_REPLY))
            continue
        if call.name == terminal_name and len(calls) > 1:
            text = f"Error: {call.name} must be called alone"
        elif call.name not in available:
            text = f"Error: {call.name} is not available on this turn"
        else:
            result = tools.execute(call, max_output_bytes=budget.remaining_bytes)
            if result.terminal:
                messages.append(tool_message(call, budget.consume(result.text)))
                return True
            text = result.text
        messages.append(tool_message(call, budget.consume(text)))
    return False


def run_planning_session(
    config: RelayConfig,
    provider: Provider,
    *,
    ledger: Ledger,
    role_name: Literal["mapper", "architect"],
    tools: PlanningTools,
    definitions: tuple[ToolDefinition, ...],
    max_turns: int,
    system: str,
    prompt: str,
    errors: Iterable[str],
    emit: Callable[[Event], None],
    now: Callable[[], datetime],
    terminal_name: str | None = None,
    task_id: str | None = None,
) -> bool:
    """Run one Mapper, plan-writing, or test-writing conversation."""
    role: RoleConfig = getattr(config.roles, role_name)
    session = CallSession(role=role_name, task=task_id)
    feedback = "\n".join(f"- {error}" for error in errors)
    if feedback:
        prompt += f"\n\n## Problems to correct\n{feedback}"
    messages = [ChatMessage(role="user", text=prompt)]
    with _record_transcript(ledger, session, system, messages):
        input_bytes = len(system.encode("utf-8")) + message_bytes(messages[0])
        delta_bytes = 0
        for turn in range(max_turns):
            last = turn == max_turns - 1
            if last and terminal_name == "write_tasks" and not tools.ready_for_tasks:
                return False

            forced_tool = terminal_name if last else None
            offered = (
                tuple(tool for tool in definitions if tool.name == forced_tool)
                if forced_tool is not None
                else definitions
            )
            request = ChatRequest(
                model=role.model,
                max_output_tokens=role.max_output_tokens,
                system=system,
                # Test definitions and the system block stay identical across tasks.
                system_cache_breakpoint=terminal_name is None,
                messages=tuple(messages),
                tools=offered,
                forced_tool=forced_tool,
            )
            tool_bytes = sum(
                len(tool.model_dump_json().encode("utf-8")) for tool in offered
            )
            response = ledger.complete(
                provider,
                request,
                session,
                local_input_estimate=token_count(input_bytes + tool_bytes),
                delta_local_estimate=token_count(delta_bytes),
            )

            start = len(messages)
            assistant = assistant_message(response)
            messages.append(assistant)
            if response.stop_reason == "output_limit":
                emit(
                    WarningEvent(
                        ts=now(), code="output_truncated", detail=TRUNCATION_NUDGE
                    )
                )
                messages.append(ChatMessage(role="user", text=TRUNCATION_NUDGE))
            elif assistant.tool_calls:
                if _execute_tool_turn(
                    config.context,
                    tools,
                    offered,
                    terminal_name,
                    assistant.tool_calls,
                    messages,
                ):
                    return True
            elif terminal_name is None:
                missing = tools.missing_tests
                if not missing:
                    return True
                if not last:
                    paths = "\n".join(missing)
                    nudge = (
                        f"Call write_acceptance_test for each remaining path.\n{paths}"
                    )
                    messages.append(ChatMessage(role="user", text=nudge))
            elif not last:
                nudge = f"Call a planning tool to continue, or call {terminal_name} when ready."
                messages.append(ChatMessage(role="user", text=nudge))

            delta_bytes = sum(map(message_bytes, messages[start:]))
            input_bytes += delta_bytes

        # At the test turn cap, report whether all requested files are staged.
        return terminal_name is None and not tools.missing_tests
