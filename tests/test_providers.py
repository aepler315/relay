import pytest
from pydantic import ValidationError

from relay.config import RoleConfig
from relay.providers.base import (
    Capabilities,
    ChatMessage,
    ChatRequest,
    ChatResponse,
    DefinitivelyUnbilledError,
    Provider,
    ToolCall,
    ToolDefinition,
    Usage,
)
from relay.providers.fake import FakeProvider


def test_role_overrides_both_true_and_false_without_mutating_provider_defaults() -> (
    None
):
    adapter = Capabilities(caching=True, prefill=True, forced_tool_choice=True)
    role = RoleConfig(
        provider="local",
        model="test/model",
        max_output_tokens=8,
        caching=False,
        extended_cache_ttl=True,
        strict_tools=True,
        forced_tool_choice=False,
    )

    assert adapter.with_overrides(role) == Capabilities(
        caching=False,
        extended_cache_ttl=True,
        prefill=True,
        strict_tools=True,
        forced_tool_choice=False,
    )
    assert adapter.caching is True
    assert adapter.strict_tools is False


@pytest.mark.parametrize(
    (
        "prompt_tokens",
        "cached_input",
        "cache_write",
        "expected_input",
        "expected_total",
    ),
    [(12, 5, 4, 3, 12), (3, 5, 4, 0, 9), (12, None, None, 12, 12)],
)
def test_split_prompt_totals_into_disjoint_counts(
    prompt_tokens: int,
    cached_input: int | None,
    cache_write: int | None,
    expected_input: int,
    expected_total: int,
) -> None:
    usage = Usage.from_prompt_tokens(
        prompt_tokens, 2, cached_input=cached_input, cache_write=cache_write
    )

    assert usage == Usage(
        input=expected_input,
        cached_input=cached_input or 0,
        cache_write=cache_write or 0,
        output=2,
    )
    assert usage.total_input == expected_total


@pytest.mark.parametrize("field", ("input", "cached_input", "cache_write", "output"))
def test_every_usage_count_rejects_negatives(field: str) -> None:
    counts = dict(input=0, cached_input=0, cache_write=0, output=0)
    counts[field] = -1

    with pytest.raises(ValidationError, match=field):
        Usage(**counts)


def test_prompt_totals_can_omit_both_cache_counts() -> None:
    usage = Usage.from_prompt_tokens(6, 3)

    assert usage == Usage(input=6, output=3)
    assert usage.total_input == 6


@pytest.mark.parametrize(
    ("system", "system_breakpoint", "message_breakpoint", "expected"),
    [
        ("", False, False, False),
        ("instructions", True, False, True),
        ("", False, True, True),
    ],
)
def test_request_locates_cache_breakpoints(
    system: str, system_breakpoint: bool, message_breakpoint: bool, expected: bool
) -> None:
    request = ChatRequest(
        model="test/model",
        max_output_tokens=8,
        system=system,
        system_cache_breakpoint=system_breakpoint,
        messages=(
            ChatMessage(role="user", text="run", cache_breakpoint=message_breakpoint),
        ),
    )

    assert request.has_cache_breakpoint is expected


@pytest.mark.parametrize(
    "fields",
    [
        {"role": "assistant"},
        {"role": "user"},
        {"role": "tool", "text": "found"},
        {"role": "user", "text": "found", "tool_call_id": "call-a"},
        {
            "role": "tool",
            "tool_call_id": "call-a",
            "tool_calls": (ToolCall(id="call-a", name="read_file", arguments={}),),
        },
    ],
)
def test_message_roles_reject_invalid_payloads(fields: dict[str, object]) -> None:
    with pytest.raises(ValidationError):
        ChatMessage.model_validate(fields)


@pytest.fixture
def tool_exchange() -> tuple[ChatMessage, ChatMessage, ChatMessage]:
    call = ToolCall(id="call-a", name="read_file", arguments={"path": "notes.txt"})
    return (
        ChatMessage(role="user", text="Read the notes."),
        ChatMessage(role="assistant", tool_calls=(call,)),
        ChatMessage(role="tool", text="notes", tool_call_id="call-a"),
    )


@pytest.mark.parametrize(
    "transcript_error", ("orphan", "missing", "duplicate", "interrupted")
)
def test_request_requires_one_result_for_each_tool_call(
    tool_exchange: tuple[ChatMessage, ChatMessage, ChatMessage], transcript_error: str
) -> None:
    user, assistant, result = tool_exchange
    invalid_messages = {
        "orphan": (user, result),
        "missing": (user, assistant),
        "duplicate": (user, assistant, result, result),
        "interrupted": (user, assistant, user, result),
    }

    with pytest.raises(ValidationError, match="tool"):
        ChatRequest(
            model="test/model",
            max_output_tokens=8,
            messages=invalid_messages[transcript_error],
        )


def test_request_carries_tool_exchange_schema_and_forced_tool(
    tool_exchange: tuple[ChatMessage, ChatMessage, ChatMessage],
) -> None:
    read = ToolDefinition(
        name="read_file",
        description="Read a file",
        input_schema={"type": "object", "required": ["path"]},
    )
    request = ChatRequest(
        model="test/model",
        max_output_tokens=8,
        messages=tool_exchange,
        tools=(read,),
        forced_tool="read_file",
    )

    assert request.messages[1].tool_calls[0].arguments == {"path": "notes.txt"}
    assert request.tools[0].input_schema["required"] == ["path"]
    assert request.forced_tool == "read_file"


def test_request_rejects_ambiguous_duplicate_call_ids() -> None:
    call = ToolCall(id="call-a", name="read_file", arguments={})
    messages = (
        ChatMessage(role="user", text="read"),
        ChatMessage(role="assistant", tool_calls=(call, call)),
        ChatMessage(role="tool", tool_call_id="call-a"),
    )

    with pytest.raises(ValidationError, match="duplicate tool call"):
        ChatRequest(model="test/model", max_output_tokens=8, messages=messages)


def test_request_cannot_cache_an_empty_system_prompt() -> None:
    with pytest.raises(ValidationError, match="system cache breakpoint"):
        ChatRequest(
            model="test/model",
            max_output_tokens=8,
            messages=(ChatMessage(role="user", text="run"),),
            system_cache_breakpoint=True,
        )


def test_request_requires_user_nudge_after_tool_free_assistant_turn() -> None:
    messages = (
        ChatMessage(role="user", text="run"),
        ChatMessage(role="assistant", text="ready"),
    )

    with pytest.raises(ValidationError, match="user nudge"):
        ChatRequest(model="test/model", max_output_tokens=8, messages=messages)

    request = ChatRequest(
        model="test/model",
        max_output_tokens=8,
        messages=(*messages, ChatMessage(role="user", text="Use a tool.")),
        prefill="I'll",
    )
    assert request.prefill == "I'll"


def test_request_rejects_forcing_an_unavailable_tool() -> None:
    with pytest.raises(ValidationError, match="forced tool"):
        ChatRequest(
            model="test/model",
            max_output_tokens=8,
            messages=(ChatMessage(role="user", text="run"),),
            forced_tool="unknown",
        )


def test_fake_consumes_scripted_steps_including_errors_and_records_attempts() -> None:
    response = ChatResponse(text="tool-free response")
    timeout = TimeoutError("read timed out")
    unbilled = DefinitivelyUnbilledError("connection rejected before sending")
    fake = FakeProvider(
        [response, timeout, unbilled], capabilities=Capabilities(caching=True)
    )
    provider: Provider = fake
    first = ChatRequest(
        model="test/model",
        max_output_tokens=8,
        messages=(ChatMessage(role="user", text="one"),),
    )
    second = ChatRequest(
        model="test/model",
        max_output_tokens=8,
        messages=(ChatMessage(role="user", text="two"),),
    )
    third = ChatRequest(
        model="test/model",
        max_output_tokens=8,
        messages=(ChatMessage(role="user", text="three"),),
    )

    assert provider.complete(first) == ChatResponse(
        text="tool-free response", usage=None
    )
    with pytest.raises(TimeoutError) as timeout_error:
        provider.complete(second)
    assert timeout_error.value is timeout
    with pytest.raises(DefinitivelyUnbilledError) as unbilled_error:
        provider.complete(third)
    assert unbilled_error.value is unbilled
    assert [request.messages[0].text for request in fake.requests] == [
        "one",
        "two",
        "three",
    ]
    assert provider.capabilities() == Capabilities(caching=True)
    with pytest.raises(AssertionError, match="script exhausted"):
        provider.complete(first)


def test_fake_keeps_a_snapshot_of_nested_request_data() -> None:
    fake = FakeProvider([ChatResponse(stop_reason="output_limit")])
    request = ChatRequest(
        model="test/model",
        max_output_tokens=8,
        messages=(ChatMessage(role="user", text="read"),),
        tools=(
            ToolDefinition(
                name="read_file", description="Read", input_schema={"type": "object"}
            ),
        ),
    )

    response = fake.complete(request)
    request.tools[0].input_schema["type"] = "string"

    assert response.stop_reason == "output_limit"
    assert fake.requests[0].tools[0].input_schema == {"type": "object"}


def test_provider_continuation_reaches_the_next_request_without_entering_the_transcript() -> (
    None
):
    from relay.providers import base
    from relay.roles.turn import assistant_message, message_bytes

    assert hasattr(base, "ProviderContinuation")
    continuation = base.ProviderContinuation(
        kind="anthropic",
        blocks=({"type": "thinking", "thinking": "", "signature": "opaque-signature"},),
    )
    response = base.ChatResponse(
        tool_calls=(base.ToolCall(id="use-1", name="read", arguments={}),),
        continuation=continuation,
    )
    assistant = assistant_message(response)
    assert assistant.continuation == continuation
    assert "opaque-signature" not in assistant.model_dump_json()
    assert message_bytes(assistant) > message_bytes(
        assistant_message(response.model_copy(update={"continuation": None}))
    )
    assert (
        assistant_message(
            response.model_copy(update={"stop_reason": "output_limit"})
        ).continuation
        is None
    )
