"""Provider-neutral requests, responses, and billing quantities."""

from typing import Annotated, Literal, Protocol, Self

from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    JsonValue,
    PositiveInt,
    model_validator,
)

from relay.config import NonemptyStr, RoleConfig

TokenCount = Annotated[int, Field(ge=0)]
StopReason = Literal["end_turn", "tool_calls", "output_limit"]


class ProviderModel(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, frozen=True)


class Capabilities(ProviderModel):
    caching: bool = False
    extended_cache_ttl: bool = False
    prefill: bool = False
    strict_tools: bool = False
    forced_tool_choice: bool = False

    def with_overrides(self, role: RoleConfig) -> Self:
        overrides = role.model_dump(
            include=set(type(self).model_fields), exclude_none=True
        )
        return self.model_copy(update=overrides)


class Usage(ProviderModel):
    input: TokenCount
    cached_input: TokenCount = 0
    cache_write: TokenCount = 0
    output: TokenCount

    @property
    def total_input(self) -> int:
        return self.input + self.cached_input + self.cache_write

    @classmethod
    def from_prompt_tokens(
        cls,
        prompt_tokens: int,
        output: int,
        *,
        cached_input: int | None = None,
        cache_write: int | None = None,
    ) -> Self:
        """Split a prompt total that includes cache reads and writes."""
        cached = 0 if cached_input is None else cached_input
        written = 0 if cache_write is None else cache_write
        return cls(
            input=max(0, prompt_tokens - cached - written),
            cached_input=cached,
            cache_write=written,
            output=output,
        )


class ToolDefinition(ProviderModel):
    name: NonemptyStr
    description: str
    input_schema: dict[str, JsonValue]


class ToolCall(ProviderModel):
    id: NonemptyStr
    name: NonemptyStr
    arguments: JsonValue


class ProviderContinuation(ProviderModel):
    """Opaque provider state required to continue a streamed tool turn."""

    kind: Literal["anthropic", "openai_compat"]
    blocks: tuple[dict[str, JsonValue], ...]


class ChatMessage(ProviderModel):
    role: Literal["user", "assistant", "tool"]
    text: str = ""
    tool_calls: tuple[ToolCall, ...] = ()
    tool_call_id: NonemptyStr | None = None
    cache_breakpoint: bool = False
    continuation: ProviderContinuation | None = Field(
        default=None, exclude=True, repr=False
    )

    @model_validator(mode="after")
    def validate_role_payload(self) -> Self:
        if self.role == "tool":
            if self.tool_call_id is None:
                raise ValueError("tool results require a tool call ID")
        elif self.tool_call_id is not None:
            raise ValueError("only tool results can include a tool call ID")

        if self.role != "assistant" and self.tool_calls:
            raise ValueError("only assistant messages can include tool calls")
        if self.continuation is not None and not self.tool_calls:
            raise ValueError("provider continuations require an assistant tool turn")
        if self.role != "tool" and not (self.text or self.tool_calls):
            raise ValueError("user and assistant messages must have content")
        return self


class ChatRequest(ProviderModel):
    model: NonemptyStr
    max_output_tokens: PositiveInt
    messages: Annotated[tuple[ChatMessage, ...], Field(min_length=1)]
    system: str = ""
    system_cache_breakpoint: bool = False
    tools: tuple[ToolDefinition, ...] = ()
    forced_tool: NonemptyStr | None = None
    prefill: NonemptyStr | None = None
    cache_ttl: Literal["default", "extended"] = "default"
    strict_tools: bool = False

    @property
    def has_cache_breakpoint(self) -> bool:
        return self.system_cache_breakpoint or any(
            message.cache_breakpoint for message in self.messages
        )

    def for_capabilities(
        self, capabilities: Capabilities, *, cache_ttl: Literal["default", "extended"]
    ) -> Self:
        """Apply the effective role capabilities to the request sent to the adapter."""
        messages = self.messages
        if not capabilities.caching:
            messages = tuple(
                message.model_copy(update={"cache_breakpoint": False})
                if message.cache_breakpoint
                else message
                for message in messages
            )
        return self.model_copy(
            update={
                "messages": messages,
                "system_cache_breakpoint": self.system_cache_breakpoint
                and capabilities.caching,
                "cache_ttl": cache_ttl
                if capabilities.caching and capabilities.extended_cache_ttl
                else "default",
                "forced_tool": self.forced_tool
                if capabilities.forced_tool_choice
                else None,
                "prefill": self.prefill if capabilities.prefill else None,
                "strict_tools": capabilities.strict_tools,
            }
        )

    @model_validator(mode="after")
    def validate_conversation(self) -> Self:
        pending: set[str] = set()
        for index, message in enumerate(self.messages):
            if message.role == "tool":
                call_id = message.tool_call_id
                if call_id is None or call_id not in pending:
                    raise ValueError("orphan or duplicate tool result")
                pending.remove(call_id)
                continue

            if pending:
                raise ValueError(
                    "tool results must directly follow their assistant calls"
                )
            if message.role == "assistant":
                if index == 0 or self.messages[index - 1].role == "assistant":
                    raise ValueError(
                        "assistant messages must follow a user or tool message"
                    )
                pending = {call.id for call in message.tool_calls}
                if len(pending) != len(message.tool_calls):
                    raise ValueError("duplicate tool call ID in one assistant turn")

        if pending:
            raise ValueError("tool calls are missing results")
        if self.messages[-1].role == "assistant":
            raise ValueError(
                "a tool-free assistant turn requires a user nudge before dispatch"
            )
        if self.system_cache_breakpoint and not self.system:
            raise ValueError("a system cache breakpoint requires a system prompt")
        if self.forced_tool is not None and all(
            tool.name != self.forced_tool for tool in self.tools
        ):
            raise ValueError("the forced tool must appear among the request's tools")
        return self


class ChatResponse(ProviderModel):
    text: str = ""
    tool_calls: tuple[ToolCall, ...] = ()
    stop_reason: StopReason = "end_turn"
    usage: Usage | None = None
    continuation: ProviderContinuation | None = Field(
        default=None, exclude=True, repr=False
    )


class DefinitivelyUnbilledError(Exception):
    """A request that can be positively determined to have incurred no charge."""


class Provider(Protocol):
    def complete(self, req: ChatRequest) -> ChatResponse: ...

    def capabilities(self) -> Capabilities: ...
