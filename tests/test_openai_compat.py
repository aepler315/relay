import json
from collections.abc import Iterator
from pathlib import Path

import httpx
import pytest

from relay.config import RoleConfig
from relay.providers.base import (
    Capabilities,
    ChatMessage,
    ChatRequest,
    ChatResponse,
    ToolCall,
    ToolDefinition,
    Usage,
)
from relay.providers.openai_compat import OpenAICompatProvider
from relay.roles.turn import assistant_message, tool_message

_FIXTURES = Path(__file__).parent / "fixtures" / "providers"
_OPENROUTER = "https://openrouter.ai/api/v1"
_OPENAI = "https://api.openai.com/v1"
_HEADERS = {"content-type": "text/event-stream"}
_REQUEST = ChatRequest(
    model="anthropic/claude-test",
    max_output_tokens=64,
    messages=(ChatMessage(role="user", text="Check the source."),),
)


def _stream_response(fixture: str) -> httpx.Response:
    return httpx.Response(
        200, headers=_HEADERS, content=(_FIXTURES / fixture).read_bytes()
    )


def test_stream_reconstructs_parallel_tool_calls_by_index() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        assert request.method == "POST"
        assert str(request.url) == f"{_OPENROUTER}/chat/completions"
        assert request.headers["authorization"] == "Bearer test-key"
        data = json.loads(request.content)
        assert data["stream"] is True
        assert data["stream_options"] == {"include_usage": True}
        assert data["max_tokens"] == 64
        return _stream_response("openai_tools.sse")

    with httpx.Client(transport=httpx.MockTransport(handler)) as client:
        provider = OpenAICompatProvider("test-key", base_url=_OPENROUTER, client=client)
        assert provider.complete(_REQUEST) == ChatResponse(
            text="Checking both.",
            tool_calls=(
                ToolCall(id="call_1", name="read_file", arguments={"path": "src/é.py"}),
                ToolCall(id="call_2", name="search", arguments={"pattern": "value"}),
            ),
            stop_reason="tool_calls",
            usage=Usage(input=7, cached_input=13, cache_write=4, output=19),
        )


def test_stream_can_finish_without_usage() -> None:
    with httpx.Client(
        transport=httpx.MockTransport(lambda _: _stream_response("openai_no_usage.sse"))
    ) as client:
        provider = OpenAICompatProvider("test-key", base_url=_OPENROUTER, client=client)
        assert provider.complete(_REQUEST) == ChatResponse(text="Ready.")


def test_limit_preserves_text_and_usage_without_parsing_partial_tool_input() -> None:
    with httpx.Client(
        transport=httpx.MockTransport(
            lambda _: _stream_response("openai_truncation.sse")
        )
    ) as client:
        provider = OpenAICompatProvider("test-key", base_url=_OPENROUTER, client=client)
        assert provider.complete(_REQUEST) == ChatResponse(
            text="Partial", stop_reason="output_limit", usage=Usage(input=8, output=4)
        )


def test_usage_subtracts_and_clamps_inconsistent_reported_cache_totals() -> None:
    content = (
        (_FIXTURES / "openai_tools.sse")
        .read_bytes()
        .replace(b'"prompt_tokens":24', b'"prompt_tokens":1')
    )

    with httpx.Client(
        transport=httpx.MockTransport(
            lambda _: httpx.Response(200, headers=_HEADERS, content=content)
        )
    ) as client:
        provider = OpenAICompatProvider("test-key", base_url=_OPENROUTER, client=client)
        assert provider.complete(_REQUEST).usage == Usage(
            input=0, cached_input=13, cache_write=4, output=19
        )


@pytest.mark.parametrize("status", [429, 502, 503, 529])
def test_retries_unbilled_http_error_before_stream(status: int) -> None:
    seen = 0

    def handler(_: httpx.Request) -> httpx.Response:
        nonlocal seen
        seen += 1
        if seen == 1:
            return httpx.Response(status, headers={"Retry-After": "0"})
        return _stream_response("openai_no_usage.sse")

    with httpx.Client(transport=httpx.MockTransport(handler)) as client:
        provider = OpenAICompatProvider("test-key", base_url=_OPENROUTER, client=client)
        assert provider.complete(_REQUEST).text == "Ready."
    assert seen == 2


class _InterruptedStream(httpx.SyncByteStream):
    def __init__(self, error: type[httpx.TransportError]) -> None:
        self.error = error

    def __iter__(self) -> Iterator[bytes]:
        yield b'data: {"choices":[{"index":0,"delta":{"content":"partial"}}]}\n\n'
        raise self.error("interrupted")


@pytest.mark.parametrize("error", [httpx.ReadTimeout, httpx.RemoteProtocolError])
def test_interrupted_stream_never_retries(error: type[httpx.TransportError]) -> None:
    seen = 0

    def handler(_: httpx.Request) -> httpx.Response:
        nonlocal seen
        seen += 1
        return httpx.Response(200, headers=_HEADERS, stream=_InterruptedStream(error))

    with httpx.Client(transport=httpx.MockTransport(handler)) as client:
        provider = OpenAICompatProvider("test-key", base_url=_OPENROUTER, client=client)
        with pytest.raises(RuntimeError):
            provider.complete(_REQUEST)
    assert seen == 1


def test_openrouter_stream_error_event_never_retries() -> None:
    seen = 0

    def handler(_: httpx.Request) -> httpx.Response:
        nonlocal seen
        seen += 1
        return httpx.Response(
            200,
            headers=_HEADERS,
            content=(
                b'data: {"error":{"code":502,"message":"private-detail"},'
                b'"choices":[{"index":0,"delta":{},"finish_reason":"error"}]}\n\n'
            ),
        )

    with httpx.Client(transport=httpx.MockTransport(handler)) as client:
        provider = OpenAICompatProvider("test-key", base_url=_OPENROUTER, client=client)
        with pytest.raises(RuntimeError) as raised:
            provider.complete(_REQUEST)
    assert seen == 1
    assert "private-detail" not in str(raised.value)


def test_eof_after_finish_before_terminal_event_is_incomplete() -> None:
    content = (_FIXTURES / "openai_no_usage.sse").read_bytes().split(b"data: [DONE]")[0]

    with httpx.Client(
        transport=httpx.MockTransport(
            lambda _: httpx.Response(200, headers=_HEADERS, content=content)
        )
    ) as client:
        provider = OpenAICompatProvider("test-key", base_url=_OPENROUTER, client=client)
        with pytest.raises(RuntimeError, match="before"):
            provider.complete(_REQUEST)


def test_openrouter_replays_complete_signed_and_encrypted_reasoning_in_order() -> None:
    seen = 0
    expected_reasoning = [
        {
            "type": "reasoning.text",
            "text": "First thought.",
            "signature": "signed-text",
            "id": "reason-1",
            "format": "anthropic-claude-v1",
            "index": 0,
        },
        {"type": "reasoning.encrypted", "data": "opaque-data", "index": 0},
        {"type": "reasoning.summary", "summary": "One summary.", "index": 0},
    ]

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal seen
        seen += 1
        if seen == 1:
            return _stream_response("openrouter_reasoning.sse")
        messages = json.loads(request.content)["messages"]
        assert messages[1]["reasoning_details"] == expected_reasoning
        assert messages[2]["tool_call_id"] == "call_1"
        return _stream_response("openai_no_usage.sse")

    with httpx.Client(transport=httpx.MockTransport(handler)) as client:
        provider = OpenAICompatProvider("test-key", base_url=_OPENROUTER, client=client)
        response = provider.complete(_REQUEST)
        assistant = assistant_message(response)
        assert "signed-text" not in assistant.model_dump_json()
        assert "opaque-data" not in response.model_dump_json()
        request = _REQUEST.model_copy(
            update={
                "messages": (
                    *_REQUEST.messages,
                    assistant,
                    tool_message(response.tool_calls[0], "file"),
                )
            }
        )
        assert provider.complete(request).text == "Ready."


def test_role_overrides_serialize_supported_extensions_and_tool_history() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        data = json.loads(request.content)
        assert data["messages"] == [
            {
                "role": "system",
                "content": [
                    {
                        "type": "text",
                        "text": "System",
                        "cache_control": {"type": "ephemeral", "ttl": "1h"},
                    }
                ],
            },
            {
                "role": "user",
                "content": [
                    {
                        "type": "text",
                        "text": "Read a file.",
                        "cache_control": {"type": "ephemeral", "ttl": "1h"},
                    }
                ],
            },
            {
                "role": "assistant",
                "tool_calls": [
                    {
                        "id": "call_previous",
                        "type": "function",
                        "function": {
                            "name": "read_file",
                            "arguments": '{"path":"app.py"}',
                        },
                    }
                ],
            },
            {
                "role": "tool",
                "tool_call_id": "call_previous",
                "content": "file content",
            },
            {"role": "assistant", "content": "Result: "},
        ]
        assert data["tool_choice"] == {
            "type": "function",
            "function": {"name": "read_file"},
        }
        assert data["tools"][0]["function"]["strict"] is True
        assert data["tools"][0]["function"]["parameters"] == {
            "type": "object",
            "properties": {
                "path": {"type": "string"},
                "start": {"anyOf": [{"type": "integer"}, {"type": "null"}]},
            },
            "additionalProperties": False,
            "required": ["path", "start"],
        }
        return _stream_response("openai_no_usage.sse")

    tool = ToolDefinition(
        name="read_file",
        description="Read a file.",
        input_schema={
            "type": "object",
            "properties": {
                "path": {"type": "string"},
                "start": {
                    "anyOf": [{"type": "integer"}, {"type": "null"}],
                    "default": None,
                },
            },
            "required": ["path"],
        },
    )
    role = RoleConfig(
        provider="openrouter",
        model=_REQUEST.model,
        max_output_tokens=64,
        caching=True,
        extended_cache_ttl=True,
        prefill=True,
        strict_tools=True,
        forced_tool_choice=True,
    )
    request = ChatRequest(
        model=role.model,
        max_output_tokens=role.max_output_tokens,
        system="System",
        system_cache_breakpoint=True,
        messages=(
            ChatMessage(role="user", text="Read a file.", cache_breakpoint=True),
            ChatMessage(
                role="assistant",
                tool_calls=(
                    ToolCall(
                        id="call_previous",
                        name="read_file",
                        arguments={"path": "app.py"},
                    ),
                ),
            ),
            ChatMessage(role="tool", tool_call_id="call_previous", text="file content"),
        ),
        tools=(tool,),
        forced_tool="read_file",
        prefill="Result: ",
    )
    with httpx.Client(transport=httpx.MockTransport(handler)) as client:
        provider = OpenAICompatProvider("test-key", base_url=_OPENROUTER, client=client)
        assert provider.capabilities() == Capabilities()
        effective = provider.capabilities().with_overrides(role)
        assert (
            provider.complete(
                request.for_capabilities(effective, cache_ttl="extended")
            ).text
            == "Result: Ready."
        )
    assert tool.input_schema["required"] == ["path"]


def test_native_openai_uses_native_cache_breakpoints_and_token_cap() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        data = json.loads(request.content)
        assert data["max_completion_tokens"] == 64
        assert data["prompt_cache_options"] == {"mode": "explicit"}
        assert data["messages"][0]["content"] == [
            {
                "type": "text",
                "text": "System",
                "prompt_cache_breakpoint": {"mode": "explicit", "ttl": "12h"},
            }
        ]
        return _stream_response("openai_no_usage.sse")

    with httpx.Client(transport=httpx.MockTransport(handler)) as client:
        provider = OpenAICompatProvider("test-key", base_url=_OPENAI, client=client)
        request = _REQUEST.model_copy(
            update={
                "model": "gpt-5.6",
                "system": "System",
                "system_cache_breakpoint": True,
                "cache_ttl": "extended",
            }
        )
        assert provider.complete(request).text == "Ready."


@pytest.mark.parametrize(
    ("base_url", "model", "path", "resolved_id", "wrapped"),
    [
        (_OPENAI, "gpt-5.6", b"/v1/models/gpt-5.6", "gpt-5.6", False),
        (
            _OPENROUTER,
            "anthropic/claude-test:fast",
            b"/api/v1/model/anthropic/claude-test%3Afast",
            "anthropic/claude-test:fast",
            True,
        ),
        (
            _OPENROUTER,
            "~anthropic/claude-sonnet-latest",
            b"/api/v1/model/~anthropic/claude-sonnet-latest",
            "anthropic/claude-sonnet-5",
            True,
        ),
        (
            "https://compatible.example/v1/",
            "org/model",
            b"/v1/models/org%2Fmodel",
            "org/model",
            False,
        ),
    ],
)
def test_model_probe_uses_authenticated_model_metadata(
    base_url: str, model: str, path: bytes, resolved_id: str, wrapped: bool
) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        assert request.method == "GET"
        assert request.url.raw_path == path
        assert request.headers["authorization"] == "Bearer test-key"
        metadata = {"id": resolved_id}
        return httpx.Response(200, json={"data": metadata} if wrapped else metadata)

    with httpx.Client(transport=httpx.MockTransport(handler)) as client:
        provider = OpenAICompatProvider("test-key", base_url=base_url, client=client)
        provider.check_model(model)


def test_openrouter_model_probe_requires_wrapped_metadata() -> None:
    def handler(_: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"id": "anthropic/claude-test"})

    with httpx.Client(transport=httpx.MockTransport(handler)) as client:
        provider = OpenAICompatProvider("test-key", base_url=_OPENROUTER, client=client)
        with pytest.raises(RuntimeError):
            provider.check_model("anthropic/claude-test")
