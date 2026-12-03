"""Run one metered builder session in an already prepared worktree."""

from collections.abc import Callable, Iterable
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from time import monotonic

from relay.config import ContextConfig, RelayConfig, RoleConfig
from relay.guillotine import FailureRecord, Guillotine, KillReason
from relay.ledger import CallSession, CapExceeded, Ledger
from relay.prompts.builder import (
    BuilderStart,
    build_task_block,
    builder_repo_delta,
    load_builder_prefix,
    warn_preload,
)
from relay.providers.base import (
    ChatMessage,
    ChatRequest,
    ChatResponse,
    Provider,
)
from relay.roles.turn import (
    TRUNCATION_NUDGE,
    TURN_LIMIT_REPLY,
    TurnBudget,
    assistant_message,
    message_bytes,
    token_count,
    tool_message,
)
from relay.roles.turn import SessionTranscript as BuilderTranscript
from relay.state.events import Event, WarningEvent, append_event
from relay.state.io import atomic_write_json
from relay.state.models import Task
from relay.tools.builder import BUILDER_TOOLS, BuilderTools, ToolResult

_STOPPED_REPLY = "attempt ended before this tool call could run"
_TOOL_NUDGE = "Call a builder tool to continue, or call finish if the task is complete."


@dataclass(frozen=True, slots=True)
class BuilderResult:
    summary: str | None = None
    failure: FailureRecord | None = None


def builder_request(
    role: RoleConfig, prefix: str, messages: tuple[ChatMessage, ...]
) -> ChatRequest:
    return ChatRequest(
        model=role.model,
        max_output_tokens=role.max_output_tokens,
        system=prefix,
        system_cache_breakpoint=True,
        messages=messages,
        tools=BUILDER_TOOLS,
    )


class _BuilderSession:
    def __init__(
        self,
        *,
        context: ContextConfig,
        prefix: str,
        task_block: str,
        tools: BuilderTools,
        guillotine: Guillotine,
        emit: Callable[[Event], None],
        now: Callable[[], datetime],
        clock: Callable[[], float],
        progress: Callable[[int, int, str | None], None] | None,
        checkpoint: Callable[[], None] | None,
    ) -> None:
        self.context = context
        self.prefix = prefix
        self.messages = [ChatMessage(role="user", text=task_block)]
        self.tools = tools
        self.guillotine = guillotine
        self.emit = emit
        self.now = now
        self.clock = clock
        self.progress = progress
        self.checkpoint = checkpoint
        self.last_tool: str | None = None
        self.started: float | None = None
        self.input_bytes = len(prefix.encode("utf-8")) + message_bytes(self.messages[0])
        self.unsubmitted_bytes = 0

    def request(self, role: RoleConfig) -> ChatRequest:
        messages = tuple(self.messages)
        if len(messages) > 1:
            # Cache markers are request metadata. The conversation remains append-only.
            messages = (
                *messages[:-1],
                messages[-1].model_copy(update={"cache_breakpoint": True}),
            )
        return builder_request(role, self.prefix, messages)

    def reason(self) -> KillReason | None:
        assert self.started is not None
        return self.guillotine.reason(
            elapsed_seconds=self.clock() - self.started,
            unsubmitted_tokens=token_count(self.unsubmitted_bytes),
        )

    def on_dispatch(self) -> None:
        self.publish_progress()
        self.check_interrupt()
        if self.started is None:
            self.started = self.clock()

    def publish_progress(self) -> None:
        if self.progress is not None:
            self.progress(
                self.guillotine.turns,
                self.guillotine.tail_tokens(token_count(self.unsubmitted_bytes)),
                self.last_tool,
            )

    def check_interrupt(self) -> None:
        if self.checkpoint is not None:
            self.checkpoint()

    def append(self, message: ChatMessage) -> None:
        self.messages.append(message)
        added = message_bytes(message)
        self.input_bytes += added
        self.unsubmitted_bytes += added

    def process(self, response: ChatResponse, local_input: int) -> BuilderResult | None:
        assistant = assistant_message(response)
        calls = assistant.tool_calls
        self.guillotine.record_response(
            total_input=response.usage.total_input
            if response.usage is not None
            else None,
            local_input=local_input,
            usable_tools=bool(calls),
        )
        reason = self.reason()
        self.append(assistant)
        if not calls:
            if response.stop_reason == "output_limit":
                self.emit(
                    WarningEvent(
                        ts=self.now(), code="output_truncated", detail=TRUNCATION_NUDGE
                    )
                )
                self.append(ChatMessage(role="user", text=TRUNCATION_NUDGE))
            elif reason is None:
                self.append(ChatMessage(role="user", text=_TOOL_NUDGE))
            self.guillotine.finish_turn()
            self.publish_progress()
            reason = reason or self.reason()
            return self.failure(reason) if reason is not None else None

        budget = TurnBudget(
            self.context.turn_output_max_bytes, self.context.max_tool_calls_per_turn
        )
        for index, call in enumerate(calls):
            if reason is not None:
                reply = TURN_LIMIT_REPLY if budget.exhausted(index) else _STOPPED_REPLY
                self.append(tool_message(call, reply))
                continue
            if budget.exhausted(index):
                result = ToolResult(TURN_LIMIT_REPLY)
                text = result.text
            elif call.name == "finish" and len(calls) > 1:
                result = ToolResult("Error: finish must be called alone")
                text = budget.consume(result.text)
            else:
                self.last_tool = call.name
                self.publish_progress()
                self.check_interrupt()
                result = self.tools.execute(
                    call, max_output_bytes=budget.remaining_bytes
                )
                text = budget.consume(result.text)
            self.append(tool_message(call, text))
            self.guillotine.record_tool(
                edited=result.edited, gates=result.gates, full_suite=result.full_suite
            )
            self.publish_progress()
            self.check_interrupt()
            reason = self.reason()
            if reason is None and result.finish is not None:
                return BuilderResult(summary=result.finish)
        self.guillotine.finish_turn()
        reason = reason or self.reason()
        return self.failure(reason) if reason is not None else None

    def failure(self, reason: KillReason) -> BuilderResult:
        return BuilderResult(
            failure=self.guillotine.failure_record(
                reason, touched_files=self.tools.touched_files
            )
        )


def run_builder(
    config: RelayConfig,
    provider: Provider,
    *,
    task: Task,
    cwd: Path,
    relay_dir: Path,
    run_dir: Path,
    base_commit: str,
    start: BuilderStart | None = None,
    sync: Callable[[Path], bool] | None = None,
    protected: Iterable[str] = (),
    run_added_usd: float = 0,
    progress: Callable[[int, int, str | None], None] | None = None,
    checkpoint: Callable[[], None] | None = None,
    now: Callable[[], datetime] = lambda: datetime.now(UTC),
    clock: Callable[[], float] = monotonic,
) -> BuilderResult:
    """Run BUILD under the repository lock after STAGE; the caller owns run events and cleanup.

    Run and task cap exceptions and provider errors propagate to the task machine.
    """
    role = (
        config.roles.builder_escalated
        if task.tier == "escalated"
        else config.roles.builder
    )
    session = CallSession(
        role="builder_escalated" if task.tier == "escalated" else "builder",
        task=task.id,
        attempt=task.attempt_seq,
    )
    events_path = run_dir / "events.jsonl"

    def emit(event: Event) -> None:
        append_event(events_path, event)

    if start is None:
        prefix = load_builder_prefix(relay_dir, run_dir, config)
        repo_delta = builder_repo_delta(
            cwd,
            base_commit,
            tip=f"refs/heads/{config.project.integration_branch}",
            api_key_envs=(item.api_key_env for item in config.providers.values()),
        )
        task_block = build_task_block(
            config,
            prefix=prefix,
            task=task,
            relay_dir=relay_dir,
            cwd=cwd,
            repo_delta=repo_delta,
            emit=emit,
            now=now,
        )
    else:
        prefix = start.prefix
        task_block = start.task_block
        warn_preload(task, start.preload_excess, emit=emit, now=now)
    tools = BuilderTools(
        config,
        cwd=cwd,
        log_dir=run_dir / "logs",
        task=task,
        emit=emit,
        now=now,
        sync=sync,
        protected=protected,
    )
    builder = _BuilderSession(
        context=config.context,
        prefix=prefix.prefix,
        task_block=task_block,
        tools=tools,
        guillotine=Guillotine(config.guillotine),
        emit=emit,
        now=now,
        clock=clock,
        progress=progress,
        checkpoint=checkpoint,
    )
    ledger = Ledger(run_dir / "ledger.jsonl", config, events_path=events_path)
    attempt_dir = run_dir / "attempts" / task.id / str(task.attempt_seq)
    result: BuilderResult | None = None
    try:
        while result is None:
            builder.check_interrupt()
            request = builder.request(role)
            local_input = token_count(builder.input_bytes)
            delta = token_count(builder.unsubmitted_bytes)
            if builder.started is not None and (reason := builder.reason()) is not None:
                result = builder.failure(reason)
                break
            try:
                response = ledger.complete(
                    provider,
                    request,
                    session,
                    local_input_estimate=local_input,
                    delta_local_estimate=delta,
                    run_added_usd=run_added_usd,
                    task_added_usd=task.added_usd,
                    on_dispatch=builder.on_dispatch,
                )
            except CapExceeded as exc:
                if exc.cap not in {"attempt_usd", "escalated_attempt_usd"}:
                    raise
                result = builder.failure("attempt_cap")
                break
            builder.unsubmitted_bytes = 0
            builder.check_interrupt()
            result = builder.process(response, local_input)
    finally:
        atomic_write_json(
            attempt_dir / "transcript.json",
            BuilderTranscript(
                session_id=session.session_id,
                prefix=prefix.prefix,
                messages=tuple(builder.messages),
            ),
        )
    if result.failure is not None:
        atomic_write_json(attempt_dir / "failure_record.json", result.failure)
    return result
