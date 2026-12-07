import json
from collections.abc import Callable, Iterator
from pathlib import Path

import httpx
import pytest

from relay.config import RoleConfig
from relay.providers.base import (
    ChatMessage,
    ChatRequest,
    ToolCall,
    ToolDefinition,
    Usage,
)
from relay.roles.turn import assistant_message, tool_message
from relay.tools.builder import BUILDER_TOOLS

_FIXTURES = Path(__file__).parent / "fixtures" / "providers"
_MODEL = "claude-fixture"


def _anthropic_client(
    handler: Callable[[httpx.Request], httpx.Response],
) -> httpx.Client:
    return httpx.Client(transport=httpx.MockTransport(handler))


def _fixture(name: str) -> str:
    return (_FIXTURES / f"anthropic_{name}.sse").read_text(encoding="utf-8")


def _sse(text: str) -> httpx.Response:
    return httpx.Response(200, text=text, headers={"Content-Type": "text/event-stream"})


def _request() -> ChatRequest:
    return ChatRequest(
        model=_MODEL,
        max_output_tokens=30,
        messages=(ChatMessage(role="user", text="Read the file."),),
    )


def test_anthropic_reassembles_streamed_tool_calls_and_cumulative_usage() -> None:
    from relay.providers.anthropic import AnthropicProvider

    with _anthropic_client(lambda _: _sse(_fixture("tool"))) as client:
        response = AnthropicProvider("fake-key", client=client).complete(_request())

    assert response.text == "I’ll read the file."
    assert response.stop_reason == "tool_calls"
    assert response.tool_calls == (
        ToolCall(id="toolu_read", name="read_file", arguments={"path": "hello.py"}),
        ToolCall(id="toolu_list", name="list_dir", arguments={}),
    )
    assert response.usage == Usage(input=7, cache_write=4, cached_input=13, output=19)
    assert response.usage.total_input == 24


def test_anthropic_does_not_settle_using_an_interim_output_count() -> None:
    from relay.providers.anthropic import AnthropicProvider

    data = _fixture("tool").replace(',"usage":{"output_tokens":19}', "")
    with _anthropic_client(lambda _: _sse(data)) as client:
        response = AnthropicProvider("fake-key", client=client).complete(_request())

    assert response.stop_reason == "tool_calls"
    assert len(response.tool_calls) == 2
    assert response.usage is None


def test_anthropic_echoes_signed_blocks_in_original_tool_turn_order() -> None:
    from relay.providers.anthropic import AnthropicProvider

    requests: list[httpx.Request] = []

    def handler(wire: httpx.Request) -> httpx.Response:
        requests.append(wire)
        return _sse(_fixture("thinking" if len(requests) == 1 else "text"))

    with _anthropic_client(handler) as client:
        provider = AnthropicProvider("fake-key", client=client)
        request = _request()
        response = provider.complete(request)
        (call,) = response.tool_calls
        assistant = assistant_message(response).model_copy(
            update={"cache_breakpoint": True}
        )
        provider.complete(
            request.model_copy(
                update={
                    "messages": (
                        *request.messages,
                        assistant,
                        tool_message(call, "result"),
                    )
                }
            )
        )

    assert response.text == "I’ll check."
    assert "fixture-signature" not in assistant.model_dump_json()
    payload = json.loads(requests[1].content)
    assert payload["messages"][1] == {
        "role": "assistant",
        "content": [
            {
                "type": "thinking",
                "thinking": "A private summary.",
                "signature": "fixture-signature",
            },
            {"type": "text", "text": "I’ll check."},
            {"type": "redacted_thinking", "data": "fixture-opaque-data"},
            {
                "type": "tool_use",
                "id": "toolu_read",
                "name": "read_file",
                "input": {"path": "hello.py"},
                "cache_control": {"type": "ephemeral"},
            },
        ],
    }
    assert payload["messages"][2]["content"][0] == {
        "type": "tool_result",
        "tool_use_id": "toolu_read",
        "content": "result",
    }


def test_anthropic_sends_grouped_tool_results_and_cache_breakpoints() -> None:
    from relay.providers.anthropic import AnthropicProvider

    request = ChatRequest(
        model=_MODEL,
        max_output_tokens=30,
        system="Instructions",
        system_cache_breakpoint=True,
        cache_ttl="extended",
        messages=(
            ChatMessage(role="user", text="Read both files."),
            ChatMessage(
                role="assistant",
                tool_calls=(
                    ToolCall(id="a", name="read_file", arguments={"path": "a.py"}),
                    ToolCall(id="b", name="read_file", arguments={"path": "b.py"}),
                ),
            ),
            ChatMessage(role="tool", tool_call_id="a", text="First result"),
            ChatMessage(
                role="tool",
                tool_call_id="b",
                text="Second result",
                cache_breakpoint=True,
            ),
            ChatMessage(role="user", text="Summarize."),
        ),
        tools=BUILDER_TOOLS[:1],
        strict_tools=True,
        forced_tool="read_file",
    )
    wire_requests: list[httpx.Request] = []

    def handler(wire: httpx.Request) -> httpx.Response:
        wire_requests.append(wire)
        return _sse(_fixture("text"))

    with _anthropic_client(handler) as client:
        AnthropicProvider("fake-key", client=client).complete(request)

    (wire,) = wire_requests
    assert wire.method == "POST"
    assert wire.url == httpx.URL("https://api.anthropic.com/v1/messages")
    assert wire.headers["x-api-key"] == "fake-key"
    assert wire.headers["anthropic-version"]
    payload = json.loads(wire.content)
    assert payload["stream"] is True
    assert payload["model"] == _MODEL
    assert payload["max_tokens"] == 30
    cache = {"type": "ephemeral", "ttl": "1h"}
    assert payload["system"] == [
        {"type": "text", "text": "Instructions", "cache_control": cache}
    ]
    assert payload["messages"] == [
        {"role": "user", "content": [{"type": "text", "text": "Read both files."}]},
        {
            "role": "assistant",
            "content": [
                {
                    "type": "tool_use",
                    "id": "a",
                    "name": "read_file",
                    "input": {"path": "a.py"},
                },
                {
                    "type": "tool_use",
                    "id": "b",
                    "name": "read_file",
                    "input": {"path": "b.py"},
                },
            ],
        },
        {
            "role": "user",
            "content": [
                {"type": "tool_result", "tool_use_id": "a", "content": "First result"},
                {
                    "type": "tool_result",
                    "tool_use_id": "b",
                    "content": "Second result",
                    "cache_control": cache,
                },
                {"type": "text", "text": "Summarize."},
            ],
        },
    ]
    assert payload["tool_choice"] == {"type": "tool", "name": "read_file"}
    (tool,) = payload["tools"]
    assert tool["strict"] is True
    assert tool["input_schema"]["additionalProperties"] is False
    assert tool["input_schema"]["properties"]["start"]["anyOf"] == [
        {"type": "integer"},
        {"type": "null"},
    ]
    assert (
        BUILDER_TOOLS[0].model_dump()["input_schema"]["properties"]["start"]["anyOf"][
            0
        ]["exclusiveMinimum"]
        == 0
    )


def test_anthropic_forces_named_tool_choice_by_default() -> None:
    from relay.providers.anthropic import AnthropicProvider

    request = ChatRequest(
        model=_MODEL,
        max_output_tokens=30,
        messages=(ChatMessage(role="user", text="Finish."),),
        tools=(
            ToolDefinition(
                name="submit_verdict",
                description="End",
                input_schema={"type": "object"},
            ),
        ),
        forced_tool="submit_verdict",
    )
    role = RoleConfig(model=_MODEL, max_output_tokens=30, provider="anthropic")
    wire_requests: list[httpx.Request] = []

    def handler(wire: httpx.Request) -> httpx.Response:
        wire_requests.append(wire)
        return _sse(_fixture("text"))

    with _anthropic_client(handler) as client:
        provider = AnthropicProvider("fake-key", client=client)
        prepared = request.for_capabilities(
            provider.capabilities().with_overrides(role), cache_ttl="default"
        )
        provider.complete(prepared)

    payload = json.loads(wire_requests[0].content)
    assert payload["tool_choice"] == {"type": "tool", "name": "submit_verdict"}


def test_anthropic_applies_role_overrides_and_completes_prefill() -> None:
    from relay.providers.anthropic import AnthropicProvider

    request = ChatRequest(
        model=_MODEL,
        max_output_tokens=30,
        system="Instructions",
        system_cache_breakpoint=True,
        messages=(ChatMessage(role="user", text="Go", cache_breakpoint=True),),
        tools=(
            ToolDefinition(
                name="go", description="Go", input_schema={"type": "object"}
            ),
        ),
        forced_tool="go",
        prefill="Result:",
    )
    role = RoleConfig(
        model=_MODEL,
        max_output_tokens=30,
        provider="anthropic",
        extended_cache_ttl=False,
        strict_tools=False,
        forced_tool_choice=False,
        prefill=True,
    )
    wire_requests: list[httpx.Request] = []

    def handler(wire: httpx.Request) -> httpx.Response:
        wire_requests.append(wire)
        return _sse(_fixture("text"))

    with _anthropic_client(handler) as client:
        provider = AnthropicProvider("fake-key", client=client)
        prepared = request.for_capabilities(
            provider.capabilities().with_overrides(role), cache_ttl="extended"
        )
        response = provider.complete(prepared)

    payload = json.loads(wire_requests[0].content)
    assert payload["system"][0]["cache_control"] == {"type": "ephemeral"}
    assert payload["messages"][0]["content"][0]["cache_control"] == {
        "type": "ephemeral"
    }
    assert payload["messages"][-1] == {
        "role": "assistant",
        "content": [{"type": "text", "text": "Result:"}],
    }
    assert "strict" not in payload["tools"][0]
    assert "tool_choice" not in payload
    assert response.text == "Result:Done."


@pytest.mark.parametrize(
    ("start_usage", "final_usage", "expected"),
    [
        (
            ' ,"usage":{"input_tokens":7,"output_tokens":1}',
            ',"usage":{"output_tokens":3}',
            Usage(input=7, output=3),
        ),
        (
            ',"usage":{"input_tokens":-7,"cache_creation_input_tokens":-4,"cache_read_input_tokens":-2,"output_tokens":1}',
            ',"usage":{"output_tokens":-3}',
            Usage(input=0, output=0),
        ),
        ("", "", None),
        (',"usage":{"input_tokens":7,"output_tokens":1}', "", None),
    ],
)
def test_anthropic_accepts_complete_responses_with_optional_usage(
    start_usage: str, final_usage: str, expected: Usage | None
) -> None:
    from relay.providers.anthropic import AnthropicProvider

    data = (
        _fixture("text")
        .replace(',"usage":{"input_tokens":7,"output_tokens":1}', start_usage)
        .replace(',"usage":{"output_tokens":3}', final_usage)
    )
    with _anthropic_client(lambda _: _sse(data)) as client:
        response = AnthropicProvider("fake-key", client=client).complete(_request())

    assert response.stop_reason == "end_turn"
    assert response.text == "Done."
    assert response.usage == expected


@pytest.mark.parametrize("stop", ["max_tokens", "model_context_window_exceeded"])
def test_anthropic_output_limit_retains_text_and_drops_partial_tools(stop: str) -> None:
    from relay.providers.anthropic import AnthropicProvider

    data = _fixture("tool").replace(
        '"stop_reason":"tool_use"', f'"stop_reason":"{stop}"'
    )
    data = data.replace('\\"hello.py\\"}', '\\"hello.py')
    with _anthropic_client(lambda _: _sse(data)) as client:
        response = AnthropicProvider("fake-key", client=client).complete(_request())

    assert response.text == "I’ll read the file."
    assert response.stop_reason == "output_limit"
    assert response.usage == Usage(input=7, cache_write=4, cached_input=13, output=19)
    assert response.tool_calls == ()


def test_anthropic_retries_pre_stream_overload(monkeypatch: pytest.MonkeyPatch) -> None:
    from relay.providers import _http
    from relay.providers.anthropic import AnthropicProvider

    monkeypatch.setattr(_http, "sleep", lambda _: None)
    attempts = 0

    def handler(_: httpx.Request) -> httpx.Response:
        nonlocal attempts
        attempts += 1
        if attempts == 1:
            return httpx.Response(529, json={"type": "error"})
        return _sse(_fixture("text"))

    with _anthropic_client(handler) as client:
        response = AnthropicProvider("fake-key", client=client).complete(_request())

    assert attempts == 2
    assert response.text == "Done."


class _InterruptedStream(httpx.SyncByteStream):
    def __init__(self, error: Exception | None) -> None:
        self.error = error

    def __iter__(self) -> Iterator[bytes]:
        prefix = _fixture("text").split("event: message_delta")[0]
        yield prefix.encode("utf-8")
        if self.error is not None:
            raise self.error


@pytest.mark.parametrize(
    "failure",
    [httpx.ReadTimeout("timeout"), httpx.RemoteProtocolError("disconnected"), None],
    ids=["read-timeout", "disconnected", "early-eof"],
)
def test_anthropic_does_not_retry_incomplete_streams(failure: Exception | None) -> None:
    from relay.providers._http import ProviderError
    from relay.providers.anthropic import AnthropicProvider

    attempts = 0

    def handler(_: httpx.Request) -> httpx.Response:
        nonlocal attempts
        attempts += 1
        return httpx.Response(
            200,
            headers={"Content-Type": "text/event-stream"},
            stream=_InterruptedStream(failure),
        )

    with (
        _anthropic_client(handler) as client,
        pytest.raises(ProviderError),
    ):
        AnthropicProvider("fake-key", client=client).complete(_request())

    assert attempts == 1


def test_anthropic_does_not_retry_sse_overload() -> None:
    from relay.providers._http import ProviderError
    from relay.providers.anthropic import AnthropicProvider

    attempts = 0

    def handler(_: httpx.Request) -> httpx.Response:
        nonlocal attempts
        attempts += 1
        return _sse(
            _fixture("text").split("event: message_delta")[0]
            + 'event: error\ndata: {"type":"error","error":{"type":"overloaded_error"}}\n\n'
        )

    with _anthropic_client(handler) as client, pytest.raises(ProviderError):
        AnthropicProvider("fake-key", client=client).complete(_request())

    assert attempts == 1


def test_anthropic_reachability_uses_authenticated_model_lookup() -> None:
    from relay.providers.anthropic import AnthropicProvider

    requests: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        return httpx.Response(200, json={"type": "model", "id": "a/b"})

    with _anthropic_client(handler) as client:
        provider = AnthropicProvider(
            "fake-key", base_url="https://example.test/prefix/v1/", client=client
        )
        provider.check_model("a/b")

    (request,) = requests
    assert request.method == "GET"
    assert request.url.raw_path == b"/prefix/v1/models/a%2Fb"
    assert request.headers["x-api-key"] == "fake-key"
