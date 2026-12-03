"""Run one metered audit session against a gated attempt worktree."""

from collections.abc import Callable, Iterable
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Literal

from relay.config import ContextConfig, RelayConfig
from relay.gates import GateRun
from relay.ledger import CallSession, CapExceeded, Ledger
from relay.prompts.auditor import (
    AUDITOR_INSTRUCTIONS,
    bounded_audit_diff,
    render_audit_prompt,
)
from relay.providers.base import ChatMessage, ChatRequest, ChatResponse, Provider
from relay.roles.turn import (
    TRUNCATION_NUDGE,
    TURN_LIMIT_REPLY,
    TurnBudget,
    assistant_message,
    message_bytes,
    token_count,
    tool_message,
)
from relay.state.events import Event, WarningEvent, append_event
from relay.state.models import Task
from relay.tools.auditor import AUDITOR_TOOLS, AuditorTools, AuditVerdict

_TOOL_NUDGE = "Call an auditor tool to continue, or call submit_verdict to finish."


@dataclass(frozen=True, slots=True)
class AuditorResult:
    verdict: AuditVerdict | None = None
    test_bytes: dict[str, bytes] = field(default_factory=dict)
    invalid_test_paths: frozenset[str] = frozenset()
    incomplete: Literal["turn_cap", "budget"] | None = None


def _process_turn(
    config: ContextConfig,
    tools: AuditorTools,
    messages: list[ChatMessage],
    response: ChatResponse,
    *,
    last: bool,
    emit: Callable[[Event], None],
    now: Callable[[], datetime],
    checkpoint: Callable[[], None] | None,
    tool_started: Callable[[str], None],
) -> AuditVerdict | None:
    message = assistant_message(response)
    messages.append(message)
    calls = message.tool_calls
    if response.stop_reason == "output_limit":
        emit(WarningEvent(ts=now(), code="output_truncated", detail=TRUNCATION_NUDGE))
        messages.append(ChatMessage(role="user", text=TRUNCATION_NUDGE))
    elif not calls and not last:
        messages.append(ChatMessage(role="user", text=_TOOL_NUDGE))

    budget = TurnBudget(config.turn_output_max_bytes, config.max_tool_calls_per_turn)
    for index, call in enumerate(calls):
        verdict = None
        if budget.exhausted(index):
            text = TURN_LIMIT_REPLY
        elif call.name == "submit_verdict" and len(calls) > 1:
            text = budget.consume("Error: submit_verdict must be called alone")
        else:
            tool_started(call.name)
            if checkpoint is not None:
                checkpoint()
            result = tools.execute(call, max_output_bytes=budget.remaining_bytes)
            verdict = result.verdict
            text = budget.consume(result.text)
        messages.append(tool_message(call, text))
        if checkpoint is not None:
            checkpoint()
        if verdict is not None:
            return verdict
    return None


def run_auditor(
    config: RelayConfig,
    provider: Provider,
    *,
    task: Task,
    tasks: Iterable[Task],
    cwd: Path,
    relay_dir: Path,
    run_dir: Path,
    stage_commit: str,
    gated_commit: str,
    gates: GateRun,
    run_added_usd: float = 0,
    audit_retry: bool = False,
    now: Callable[[], datetime] = lambda: datetime.now(UTC),
    progress: Callable[[int, int | None, str | None], None] | None = None,
    checkpoint: Callable[[], None] | None = None,
) -> AuditorResult:
    """Gather one verdict and its evidence. The caller owns verification and retries."""
    role = config.roles.auditor
    session = CallSession(
        role="auditor", task=task.id, attempt=task.attempt_seq, audit_retry=audit_retry
    )
    events_path = run_dir / "events.jsonl"

    def emit(event: Event) -> None:
        append_event(events_path, event)

    tools = AuditorTools(
        config,
        cwd=cwd,
        log_dir=run_dir / "logs",
        task=task,
        tasks=tasks,
        emit=emit,
        now=now,
    )
    diff = bounded_audit_diff(
        cwd,
        stage_commit,
        gated_commit,
        config.context.audit_diff_max_tokens,
        api_key_envs=(item.api_key_env for item in config.providers.values()),
    )
    if diff.truncated:
        emit(
            WarningEvent(
                ts=now(),
                code="audit_diff_truncated",
                detail=f"{task.id} audit diff exceeded {config.context.audit_diff_max_tokens} tokens",
            )
        )
    prompt = render_audit_prompt(
        config,
        cwd=cwd,
        relay_dir=relay_dir,
        task=task,
        gates=gates,
        log_handles=tools.seed_gate_logs(gates),
        diff=diff,
    )
    messages = [ChatMessage(role="user", text=prompt)]
    ledger = Ledger(run_dir / "ledger.jsonl", config, events_path=events_path)
    input_bytes = len(AUDITOR_INSTRUCTIONS.encode("utf-8")) + message_bytes(messages[0])
    delta_bytes = 0
    last_tool: str | None = None

    def publish_progress() -> None:
        if progress is not None:
            progress(turn + 1, None, last_tool)

    def tool_started(name: str) -> None:
        nonlocal last_tool
        last_tool = name
        publish_progress()

    def before_dispatch() -> None:
        publish_progress()
        if checkpoint is not None:
            checkpoint()

    for turn in range(config.auditor.max_turns):
        if checkpoint is not None:
            checkpoint()
        last = turn == config.auditor.max_turns - 1
        request = ChatRequest(
            model=role.model,
            max_output_tokens=role.max_output_tokens,
            system=AUDITOR_INSTRUCTIONS,
            system_cache_breakpoint=True,
            messages=tuple(messages),
            tools=AUDITOR_TOOLS,
            forced_tool="submit_verdict" if last else None,
        )
        try:
            response = ledger.complete(
                provider,
                request,
                session,
                local_input_estimate=token_count(input_bytes),
                delta_local_estimate=token_count(delta_bytes),
                run_added_usd=run_added_usd,
                task_added_usd=task.added_usd,
                on_dispatch=before_dispatch,
            )
        except CapExceeded as exc:
            if exc.cap != "audit_usd":
                raise
            return AuditorResult(incomplete="budget")
        if checkpoint is not None:
            checkpoint()
        publish_progress()
        start = len(messages)
        verdict = _process_turn(
            config.context,
            tools,
            messages,
            response,
            last=last,
            emit=emit,
            now=now,
            checkpoint=checkpoint,
            tool_started=tool_started,
        )
        if verdict is not None:
            tests, invalid = tools.capture_tests()
            return AuditorResult(
                verdict=verdict, test_bytes=tests, invalid_test_paths=invalid
            )
        delta_bytes = sum(map(message_bytes, messages[start:]))
        input_bytes += delta_bytes
    return AuditorResult(incomplete="turn_cap")
