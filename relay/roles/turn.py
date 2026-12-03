"""Build provider-valid assistant turns and enforce shared tool output limits."""

import json
from dataclasses import dataclass

from relay.providers.base import ChatMessage, ChatResponse, ToolCall
from relay.state.models import VersionedState
from relay.tools.text import utf8_prefix

TURN_LIMIT_REPLY = "turn tool-call or byte limit exceeded; split across turns"
TRUNCATION_NUDGE = "Your output was cut off. Split the change into smaller steps."


class SessionTranscript(VersionedState):
    session_id: str
    prefix: str
    messages: tuple[ChatMessage, ...]


def token_count(byte_count: int) -> int:
    return (byte_count + 2) // 3


def message_bytes(message: ChatMessage) -> int:
    size = len(message.text.encode("utf-8"))
    size += sum(
        len(call.model_dump_json().encode("utf-8")) for call in message.tool_calls
    )
    if message.continuation is not None:
        size += len(message.continuation.model_dump_json().encode("utf-8"))
    if message.tool_call_id is not None:
        size += len(message.tool_call_id.encode("utf-8"))
    return size


def tool_message(call: ToolCall, text: str) -> ChatMessage:
    return ChatMessage(role="tool", text=text, tool_call_id=call.id)


def _usable_calls(response: ChatResponse) -> tuple[ToolCall, ...]:
    if response.stop_reason == "output_limit":
        return ()
    if len({call.id for call in response.tool_calls}) != len(response.tool_calls):
        return ()
    calls: list[ToolCall] = []
    for call in response.tool_calls:
        try:
            call.id.encode("utf-8")
            call.name.encode("utf-8")
        except UnicodeEncodeError:
            return ()
        try:
            json.dumps(call.arguments, ensure_ascii=False, allow_nan=False).encode(
                "utf-8"
            )
        except ValueError:
            call = call.model_copy(update={"arguments": None})
        calls.append(call)
    return tuple(calls)


def assistant_message(response: ChatResponse) -> ChatMessage:
    calls = _usable_calls(response)
    text = response.text.encode("utf-8", errors="backslashreplace").decode("utf-8")
    return ChatMessage(
        role="assistant",
        text=text or ("" if calls else "[No assistant text returned.]"),
        tool_calls=calls,
        continuation=response.continuation
        if calls and calls == response.tool_calls
        else None,
    )


@dataclass(slots=True)
class TurnBudget:
    remaining_bytes: int
    max_calls: int

    def exhausted(self, index: int) -> bool:
        return index >= self.max_calls or self.remaining_bytes == 0

    def consume(self, text: str) -> str:
        bounded = utf8_prefix(text, self.remaining_bytes)
        self.remaining_bytes -= len(bounded.encode("utf-8"))
        return bounded
