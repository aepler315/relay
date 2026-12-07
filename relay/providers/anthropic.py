"""Stream completions from the Anthropic Messages API."""

import json
from collections.abc import Iterator
from contextlib import closing
from dataclasses import dataclass, field
from typing import TypedDict, cast
from urllib.parse import quote

import httpx
from pydantic import JsonValue, ValidationError

from relay.providers._http import ProviderError, check_model, stream_events
from relay.providers.base import (
    Capabilities,
    ChatMessage,
    ChatRequest,
    ChatResponse,
    DefinitivelyUnbilledError,
    ProviderContinuation,
    StopReason,
    ToolCall,
    ToolDefinition,
    Usage,
)

CAPABILITIES = Capabilities(
    caching=True, extended_cache_ttl=True, strict_tools=True, forced_tool_choice=True
)
_API_VERSION = "2023-06-01"
_UNSUPPORTED_STRICT_BOUNDS = frozenset(
    {
        "minimum",
        "maximum",
        "exclusiveMinimum",
        "exclusiveMaximum",
        "multipleOf",
        "minLength",
        "maxLength",
        "maxItems",
        "uniqueItems",
        "minProperties",
        "maxProperties",
    }
)
_DELTA_FIELDS = {
    ("text", "text_delta"): "text",
    ("tool_use", "input_json_delta"): "partial_json",
    ("thinking", "thinking_delta"): "thinking",
    ("thinking", "signature_delta"): "signature",
}
_SIGNED_BLOCK_TYPES = ("thinking", "redacted_thinking")


class _Message(TypedDict):
    role: str
    content: list[dict[str, object]]


def _strict_schema(schema: dict[str, JsonValue]) -> dict[str, JsonValue]:
    # Relay still validates the original schema locally. The provider grammar
    # accepts a subset of JSON Schema, which does not include these bounds.
    result = {
        key: value
        for key, value in schema.items()
        if key not in _UNSUPPORTED_STRICT_BOUNDS
    }
    if result.get("minItems") not in (None, 0, 1):
        result.pop("minItems")
    if result.get("type") == "object":
        result.setdefault("additionalProperties", False)
    for key in ("properties", "$defs", "definitions"):
        children = result.get(key)
        if isinstance(children, dict):
            result[key] = {
                name: _strict_schema(child) if isinstance(child, dict) else child
                for name, child in children.items()
            }
    items = result.get("items")
    if isinstance(items, dict):
        result["items"] = _strict_schema(items)
    for key in ("anyOf", "allOf"):
        branches = result.get(key)
        if isinstance(branches, list):
            result[key] = [
                _strict_schema(branch) if isinstance(branch, dict) else branch
                for branch in branches
            ]
    return result


def _tool(tool: ToolDefinition, *, strict: bool) -> dict[str, object]:
    result: dict[str, object] = {
        "name": tool.name,
        "description": tool.description,
        "input_schema": tool.input_schema,
    }
    if strict:
        result["strict"] = True
        result["input_schema"] = _strict_schema(tool.input_schema)
    return result


def _text(value: str) -> dict[str, object]:
    return {"type": "text", "text": value}


def _tool_use(call: ToolCall) -> dict[str, JsonValue]:
    return {
        "type": "tool_use",
        "id": call.id,
        "name": call.name,
        "input": call.arguments if isinstance(call.arguments, dict) else {},
    }


def _blocks(message: ChatMessage) -> list[dict[str, object]]:
    if message.role == "tool":
        result: dict[str, object] = {
            "type": "tool_result",
            "tool_use_id": message.tool_call_id,
        }
        if message.text:
            result["content"] = message.text
        return [result]

    continuation = message.continuation
    if continuation is not None and continuation.kind == "anthropic":
        return [dict(block) for block in continuation.blocks]
    blocks = [_text(message.text)] if message.text else []
    blocks.extend(dict(_tool_use(call)) for call in message.tool_calls)
    return blocks


def _payload(request: ChatRequest) -> dict[str, object]:
    breakpoints = int(request.system_cache_breakpoint) + sum(
        message.cache_breakpoint for message in request.messages
    )
    if breakpoints > 4:
        raise DefinitivelyUnbilledError(
            "Anthropic supports at most four cache breakpoints"
        )
    cache_control = {"type": "ephemeral"}
    if request.cache_ttl == "extended":
        cache_control["ttl"] = "1h"

    messages: list[_Message] = []
    for message in request.messages:
        role = "assistant" if message.role == "assistant" else "user"
        content = _blocks(message)
        if message.cache_breakpoint:
            for block in reversed(content):
                if block["type"] not in _SIGNED_BLOCK_TYPES:
                    block["cache_control"] = cache_control
                    break
        # Anthropic requires tool results together as the first blocks in the
        # user message immediately following the assistant's calls.
        if messages and messages[-1]["role"] == role:
            messages[-1]["content"].extend(content)
        else:
            messages.append({"role": role, "content": content})
    if request.prefill is not None:
        if request.prefill[-1].isspace():
            raise DefinitivelyUnbilledError(
                "Anthropic prefill cannot end with whitespace"
            )
        messages.append({"role": "assistant", "content": [_text(request.prefill)]})

    payload: dict[str, object] = {
        "model": request.model,
        "max_tokens": request.max_output_tokens,
        "stream": True,
        "messages": messages,
    }
    if request.system_cache_breakpoint:
        payload["system"] = [{**_text(request.system), "cache_control": cache_control}]
    elif request.system:
        payload["system"] = request.system
    if request.tools:
        payload["tools"] = [
            _tool(tool, strict=request.strict_tools) for tool in request.tools
        ]
    if request.forced_tool is not None:
        payload["tool_choice"] = {"type": "tool", "name": request.forced_tool}
    return payload


def _object(value: object) -> dict[str, object]:
    if not isinstance(value, dict):
        raise ProviderError("Anthropic stream contained an invalid event object")
    return cast(dict[str, object], value)


def _index(event: dict[str, object]) -> int:
    index = event.get("index")
    if not isinstance(index, int) or isinstance(index, bool) or index < 0:
        raise ProviderError("Anthropic stream contained an invalid content index")
    return index


def _update_usage(target: dict[str, int], raw: object, *, final: bool) -> None:
    if not isinstance(raw, dict):
        return
    fields: tuple[str, ...] = (
        "input_tokens",
        "cache_read_input_tokens",
        "cache_creation_input_tokens",
    )
    if final:
        fields += ("output_tokens",)
    for field_name in fields:
        count = raw.get(field_name)
        if isinstance(count, int) and not isinstance(count, bool):
            target[field_name] = max(0, count)


@dataclass(slots=True)
class _Content:
    initial: dict[str, object]
    fragments: dict[str, list[str]] = field(default_factory=dict)
    closed: bool = False

    def append_delta(self, delta: dict[str, object]) -> None:
        block_type = self.initial.get("type")
        delta_type = delta.get("type")
        if not isinstance(block_type, str) or not isinstance(delta_type, str):
            return
        key = _DELTA_FIELDS.get((block_type, delta_type))
        if key is None:
            return
        fragment = delta.get(key)
        if not isinstance(fragment, str):
            raise ProviderError("Anthropic stream contained a non-text content delta")
        self.fragments.setdefault(key, []).append(fragment)

    def string(self, key: str) -> str:
        first = self.initial.get(key, "")
        if not isinstance(first, str):
            raise ProviderError("Anthropic stream contained an invalid content block")
        return first + "".join(self.fragments.get(key, ()))

    def signed_block(self, kind: str) -> dict[str, JsonValue]:
        if kind == "redacted_thinking":
            data = self.string("data")
            if data:
                return {"type": kind, "data": data}
        else:
            signature = self.string("signature")
            if signature:
                return {
                    "type": kind,
                    "thinking": self.string("thinking"),
                    "signature": signature,
                }
        raise ProviderError("Anthropic stream contained an incomplete thinking block")

    def tool(self) -> ToolCall:
        call_id = self.initial.get("id")
        name = self.initial.get("name")
        if (
            not isinstance(call_id, str)
            or not call_id
            or not isinstance(name, str)
            or not name
        ):
            raise ProviderError("Anthropic stream contained an invalid tool call")
        partial = self.string("partial_json")
        arguments = self.initial.get("input", {})
        if partial:
            try:
                arguments = json.loads(partial)
            except ValueError:
                arguments = None
        try:
            return ToolCall(id=call_id, name=name, arguments=cast(JsonValue, arguments))
        except ValidationError:
            raise ProviderError(
                "Anthropic stream contained an invalid tool call"
            ) from None


def _response(events: Iterator[tuple[str, str]], prefill: str) -> ChatResponse:
    content: dict[int, _Content] = {}
    counts: dict[str, int] = {}
    reason: str | None = None
    started = False
    for event_name, data in events:
        try:
            event = _object(json.loads(data))
        except ValueError:
            raise ProviderError("Anthropic stream contained invalid JSON") from None
        kind = event.get("type") if event_name == "message" else event_name
        match kind:
            case "message_start":
                started = True
                usage = _object(event.get("message")).get("usage")
                _update_usage(counts, usage, final=False)
            case "content_block_start":
                index = _index(event)
                if index in content:
                    raise ProviderError("Anthropic stream repeated a content index")
                content[index] = _Content(_object(event.get("content_block")))
            case "content_block_delta" | "content_block_stop":
                block = content.get(_index(event))
                if block is None or block.closed:
                    raise ProviderError(
                        "Anthropic stream updated an inactive content block"
                    )
                if kind == "content_block_stop":
                    block.closed = True
                else:
                    block.append_delta(_object(event.get("delta")))
            case "message_delta":
                stop = _object(event.get("delta")).get("stop_reason")
                if isinstance(stop, str) and stop:
                    reason = stop
                # Output usage is cumulative. Only the last delta can settle it.
                counts.pop("output_tokens", None)
                _update_usage(counts, event.get("usage"), final=True)
            case "error":
                raise ProviderError("Anthropic returned an error during streaming")
            case "message_stop":
                break
    else:
        raise ProviderError("Anthropic stream ended before message_stop")

    if not started or reason is None:
        raise ProviderError("Anthropic stream ended without a complete message")
    stop_reason: StopReason = "end_turn"
    if reason in ("max_tokens", "model_context_window_exceeded"):
        stop_reason = "output_limit"
    elif reason == "tool_use":
        stop_reason = "tool_calls"
    if stop_reason != "output_limit" and any(
        not block.closed for block in content.values()
    ):
        raise ProviderError("Anthropic stream ended with unfinished content blocks")

    text = [prefill]
    calls: list[ToolCall] = []
    replay: list[dict[str, JsonValue]] = (
        [{"type": "text", "text": prefill}] if prefill else []
    )
    preserve_blocks = stop_reason != "output_limit" and any(
        block.initial.get("type") in _SIGNED_BLOCK_TYPES for block in content.values()
    )
    for index in sorted(content):
        block = content[index]
        match block.initial.get("type"):
            case "text":
                value = block.string("text")
                text.append(value)
                if preserve_blocks:
                    replay.append({"type": "text", "text": value})
            case "tool_use" if stop_reason != "output_limit":
                call = block.tool()
                calls.append(call)
                if preserve_blocks:
                    replay.append(_tool_use(call))
            case "thinking" | "redacted_thinking" as kind if preserve_blocks:
                replay.append(block.signed_block(kind))
    usage = None
    if "input_tokens" in counts and "output_tokens" in counts:
        usage = Usage(
            input=counts["input_tokens"],
            cached_input=counts.get("cache_read_input_tokens", 0),
            cache_write=counts.get("cache_creation_input_tokens", 0),
            output=counts["output_tokens"],
        )
    return ChatResponse(
        text="".join(text),
        tool_calls=tuple(calls),
        stop_reason=stop_reason,
        usage=usage,
        continuation=ProviderContinuation(kind="anthropic", blocks=tuple(replay))
        if preserve_blocks
        and calls
        and all(isinstance(call.arguments, dict) for call in calls)
        else None,
    )


class AnthropicProvider:
    def __init__(
        self,
        api_key: str,
        *,
        base_url: str = "https://api.anthropic.com/v1",
        client: httpx.Client | None = None,
    ) -> None:
        self._base_url = base_url.rstrip("/")
        self._headers = {"x-api-key": api_key, "anthropic-version": _API_VERSION}
        self._client = client

    def capabilities(self) -> Capabilities:
        return CAPABILITIES

    def complete(self, req: ChatRequest) -> ChatResponse:
        with closing(
            stream_events(
                self._client,
                url=f"{self._base_url}/messages",
                headers=self._headers,
                payload=_payload(req),
            )
        ) as events:
            return _response(events, req.prefill or "")

    def check_model(self, model: str) -> None:
        check_model(
            self._client,
            url=f"{self._base_url}/models/{quote(model, safe='')}",
            headers=self._headers,
        )
