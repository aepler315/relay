"""Streaming adapter for OpenAI-compatible Chat Completions endpoints."""

import json
from contextlib import closing
from dataclasses import dataclass, field
from typing import cast
from urllib.parse import quote

import httpx
from pydantic import JsonValue

from relay.providers._http import ProviderError, check_model, stream_events
from relay.providers.base import (
    Capabilities,
    ChatRequest,
    ChatResponse,
    ProviderContinuation,
    StopReason,
    ToolCall,
    ToolDefinition,
    Usage,
)

CAPABILITIES = Capabilities()
_FINISH_REASONS: dict[str, StopReason] = {
    "stop": "end_turn",
    "content_filter": "end_turn",
    "tool_calls": "tool_calls",
    "length": "output_limit",
}
_REASONING_TEXT_FIELDS = {"reasoning.text": "text", "reasoning.summary": "summary"}


class OpenAICompatProvider:
    def __init__(
        self, api_key: str, *, base_url: str, client: httpx.Client | None = None
    ) -> None:
        self._base_url = base_url.rstrip("/")
        self._host = httpx.URL(self._base_url).host
        self._headers = {"Authorization": f"Bearer {api_key}"}
        self._client = client

    def capabilities(self) -> Capabilities:
        return CAPABILITIES

    def check_model(self, model: str) -> None:
        openrouter = self._is_openrouter
        if openrouter:
            author, _, slug = model.partition("/")
            if not author or not slug:
                raise ProviderError(
                    "OpenRouter model IDs must include an author and slug"
                )
            path = f"model/{quote(author, safe='')}/{quote(slug, safe='')}"
        else:
            path = f"models/{quote(model, safe='')}"
        check_model(
            self._client,
            url=f"{self._base_url}/{path}",
            headers=self._headers,
            wrapped=openrouter,
        )

    @property
    def _is_openrouter(self) -> bool:
        return self._host in {"openrouter.ai", "eu.openrouter.ai"}

    def complete(self, req: ChatRequest) -> ChatResponse:
        native_openai = self._host == "api.openai.com"
        openrouter = self._is_openrouter
        openai_cache = native_openai or (
            openrouter and req.model.removeprefix("~").startswith("openai/")
        )
        stream = stream_events(
            self._client,
            url=f"{self._base_url}/chat/completions",
            headers=self._headers,
            payload=_payload(
                req,
                openai_cache=openai_cache,
                native_openai=native_openai,
                openrouter=openrouter,
            ),
        )
        completion = _Completion(openrouter=openrouter)
        with closing(stream):
            for event, data in stream:
                if event == "error":
                    raise ProviderError("Chat Completions stream reported an error")
                if data == "[DONE]":
                    return completion.response(req.prefill)
                completion.consume(data)
        raise ProviderError("Chat Completions stream ended before [DONE]")


def _payload(
    req: ChatRequest, *, openai_cache: bool, native_openai: bool, openrouter: bool
) -> dict[str, object]:
    extended = req.cache_ttl == "extended"
    messages: list[dict[str, object]] = []
    if req.system:
        messages.append(
            {
                "role": "system",
                "content": _content(
                    req.system, req.system_cache_breakpoint, openai_cache, extended
                ),
            }
        )
    for message in req.messages:
        item: dict[str, object] = {"role": message.role}
        mark_message = (
            openrouter
            and not openai_cache
            and message.cache_breakpoint
            and (message.role == "tool" or not message.text)
        )
        if message.text or message.role == "tool":
            item["content"] = _content(
                message.text,
                message.cache_breakpoint and not mark_message,
                openai_cache,
                extended,
            )
        if mark_message:
            item["cache_control"] = _cache_control(extended)
        if message.tool_call_id is not None:
            item["tool_call_id"] = message.tool_call_id
        if message.tool_calls:
            item["tool_calls"] = [
                {
                    "id": call.id,
                    "type": "function",
                    "function": {
                        "name": call.name,
                        "arguments": json.dumps(call.arguments, separators=(",", ":")),
                    },
                }
                for call in message.tool_calls
            ]
        if (
            openrouter
            and message.continuation is not None
            and message.continuation.kind == "openai_compat"
        ):
            item["reasoning_details"] = list(message.continuation.blocks)
        messages.append(item)
    if req.prefill is not None:
        messages.append({"role": "assistant", "content": req.prefill})

    payload: dict[str, object] = {
        "model": req.model,
        "messages": messages,
        "max_completion_tokens"
        if native_openai
        else "max_tokens": req.max_output_tokens,
        "stream": True,
        "stream_options": {"include_usage": True},
    }
    if openai_cache and req.has_cache_breakpoint:
        payload["prompt_cache_options"] = {"mode": "explicit"}
    if req.tools:
        payload["tools"] = [_tool(tool, strict=req.strict_tools) for tool in req.tools]
    if req.forced_tool is not None:
        payload["tool_choice"] = {
            "type": "function",
            "function": {"name": req.forced_tool},
        }
    return payload


def _content(text: str, breakpoint: bool, openai_cache: bool, extended: bool) -> object:
    if not breakpoint:
        return text
    part: dict[str, object] = {"type": "text", "text": text}
    if openai_cache:
        marker = {"mode": "explicit"}
        if extended:
            marker["ttl"] = "12h"
        part["prompt_cache_breakpoint"] = marker
    else:
        part["cache_control"] = _cache_control(extended)
    return [part]


def _cache_control(extended: bool) -> dict[str, str]:
    marker = {"type": "ephemeral"}
    if extended:
        marker["ttl"] = "1h"
    return marker


def _tool(tool: ToolDefinition, *, strict: bool) -> dict[str, object]:
    function: dict[str, object] = {
        "name": tool.name,
        "description": tool.description,
        "parameters": _strict_schema(tool.input_schema)
        if strict
        else tool.input_schema,
    }
    if strict:
        function["strict"] = True
    return {"type": "function", "function": function}


def _strict_schema(schema: dict[str, JsonValue]) -> dict[str, JsonValue]:
    """Express Relay's optional arguments as nullable fields in strict mode."""
    result = schema.copy()
    result.pop("default", None)
    if schema.get("type") == "object":
        properties = schema.get("properties", {})
        if isinstance(properties, dict):
            required = schema.get("required", [])
            normalized: dict[str, JsonValue] = {}
            for name, value in properties.items():
                if isinstance(value, dict):
                    value = _strict_schema(value)
                    if (
                        isinstance(required, list)
                        and name not in required
                        and not _nullable(value)
                    ):
                        value = {"anyOf": [value, {"type": "null"}]}
                normalized[name] = value
            result.update(
                properties=normalized,
                required=list(normalized),
                additionalProperties=False,
            )
    definitions = schema.get("$defs")
    if isinstance(definitions, dict):
        result["$defs"] = {
            name: _strict_schema(value) if isinstance(value, dict) else value
            for name, value in definitions.items()
        }
    items = schema.get("items")
    if isinstance(items, dict):
        result["items"] = _strict_schema(items)
    alternatives = schema.get("anyOf")
    if isinstance(alternatives, list):
        result["anyOf"] = [
            _strict_schema(value) if isinstance(value, dict) else value
            for value in alternatives
        ]
    return result


def _nullable(schema: dict[str, JsonValue]) -> bool:
    kind = schema.get("type")
    if kind == "null" or (isinstance(kind, list) and "null" in kind):
        return True
    alternatives = schema.get("anyOf")
    return isinstance(alternatives, list) and any(
        isinstance(value, dict) and _nullable(value) for value in alternatives
    )


@dataclass(slots=True)
class _ToolFragments:
    ids: list[str] = field(default_factory=list)
    names: list[str] = field(default_factory=list)
    arguments: list[str] = field(default_factory=list)

    def consume(self, fragment: dict[str, object]) -> None:
        call_id = fragment.get("id")
        if isinstance(call_id, str):
            self.ids.append(call_id)
        function = fragment.get("function")
        if isinstance(function, dict):
            for key, parts in (("name", self.names), ("arguments", self.arguments)):
                value = function.get(key)
                if isinstance(value, str):
                    parts.append(value)

    def tool_call(self) -> ToolCall:
        call_id = "".join(self.ids)
        name = "".join(self.names)
        if not call_id or not name:
            raise ProviderError(
                "Chat Completions stream included an incomplete tool call"
            )
        try:
            arguments = cast(JsonValue, json.loads("".join(self.arguments)))
        except (ValueError, RecursionError):
            # The tool runner can return a validation error to the model in-session.
            arguments = None
        return ToolCall(id=call_id, name=name, arguments=arguments)


@dataclass(slots=True)
class _Completion:
    openrouter: bool
    text: list[str] = field(default_factory=list)
    tools: dict[int, _ToolFragments] = field(default_factory=dict)
    finish_reason: str | None = None
    usage: Usage | None = None
    reasoning_details: list[dict[str, JsonValue]] | None = None

    def consume(self, data: str) -> None:
        try:
            chunk: object = json.loads(data)
        except (ValueError, RecursionError):
            raise ProviderError(
                "Chat Completions stream included invalid JSON"
            ) from None
        if not isinstance(chunk, dict):
            raise ProviderError("Chat Completions stream included an invalid chunk")
        if chunk.get("error") is not None:
            raise ProviderError("Chat Completions stream reported an error")
        if chunk.get("usage") is not None:
            self.usage = _usage(chunk["usage"])
        choices = chunk.get("choices", [])
        if not isinstance(choices, list):
            raise ProviderError("Chat Completions stream included invalid choices")
        for choice in choices:
            if not isinstance(choice, dict) or choice.get("index", 0) != 0:
                raise ProviderError(
                    "Chat Completions stream included an unexpected choice"
                )
            reason = choice.get("finish_reason")
            if isinstance(reason, str):
                if reason not in _FINISH_REASONS or self.finish_reason not in (
                    None,
                    reason,
                ):
                    raise ProviderError(
                        "Chat Completions stream reported an invalid finish reason"
                    )
                self.finish_reason = reason
            delta = choice.get("delta")
            if isinstance(delta, dict):
                self._consume_delta(delta)

    def _consume_delta(self, delta: dict[str, object]) -> None:
        reasoning = delta.get("reasoning_details")
        if self.openrouter and isinstance(reasoning, list):
            self._consume_reasoning(reasoning)
        for key in ("content", "refusal"):
            content = delta.get(key)
            if isinstance(content, str):
                self.text.append(content)
        calls = delta.get("tool_calls")
        if not isinstance(calls, list):
            return
        for fragment in calls:
            index = fragment.get("index") if isinstance(fragment, dict) else None
            if type(index) is not int or index < 0:
                raise ProviderError(
                    "Chat Completions stream included an invalid tool index"
                )
            self.tools.setdefault(index, _ToolFragments()).consume(fragment)

    def _consume_reasoning(self, fragments: list[object]) -> None:
        if self.reasoning_details is None:
            self.reasoning_details = []
        for fragment in fragments:
            if not isinstance(fragment, dict):
                raise ProviderError(
                    "OpenRouter stream included invalid reasoning details"
                )
            block = cast(dict[str, JsonValue], fragment)
            previous = self.reasoning_details[-1] if self.reasoning_details else None
            kind = block.get("type")
            key = _REASONING_TEXT_FIELDS.get(kind) if isinstance(kind, str) else None
            # Text and summaries can arrive in several adjacent deltas. A
            # signature closes its text block, and opaque blocks stay separate.
            if (
                previous is None
                or key is None
                or previous.get("type") != kind
                or previous.get("signature")
                or any(
                    previous.get(name) is not None
                    and block.get(name) not in (None, previous[name])
                    for name in ("id", "format", "index")
                )
            ):
                self.reasoning_details.append(block)
                continue
            text = block.get(key)
            if isinstance(text, str):
                existing = previous.get(key)
                previous[key] = (existing if isinstance(existing, str) else "") + text
            for name, value in block.items():
                if name != key and value is not None and previous.get(name) is None:
                    previous[name] = value

    def response(self, prefill: str | None) -> ChatResponse:
        if self.finish_reason is None:
            raise ProviderError("Chat Completions stream ended before a finish reason")
        stop_reason = _FINISH_REASONS[self.finish_reason]
        calls: tuple[ToolCall, ...] = ()
        if self.finish_reason in {"stop", "tool_calls"}:
            calls = tuple(self.tools[index].tool_call() for index in sorted(self.tools))
            if calls:
                stop_reason = "tool_calls"
        continuation = (
            ProviderContinuation(
                kind="openai_compat", blocks=tuple(self.reasoning_details)
            )
            if calls and self.reasoning_details is not None
            else None
        )
        return ChatResponse(
            text=(prefill or "") + "".join(self.text),
            stop_reason=stop_reason,
            tool_calls=calls,
            usage=self.usage,
            continuation=continuation,
        )


def _usage(raw: object) -> Usage | None:
    if not isinstance(raw, dict):
        return None
    prompt = raw.get("prompt_tokens")
    output = raw.get("completion_tokens")
    details = raw.get("prompt_tokens_details")
    if details is None:
        details = {}
    if (
        type(prompt) is not int
        or type(output) is not int
        or not isinstance(details, dict)
    ):
        return None
    cached = details.get("cached_tokens")
    written = details.get("cache_write_tokens")
    if cached is not None and type(cached) is not int:
        return None
    if written is not None and type(written) is not int:
        return None
    return Usage.from_prompt_tokens(
        max(0, prompt),
        max(0, output),
        cached_input=max(0, cached or 0),
        cache_write=max(0, written or 0),
    )
