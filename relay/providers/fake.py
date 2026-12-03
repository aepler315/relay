"""Scripted provider for deterministic and offline execution."""

from collections import deque
from collections.abc import Iterable

from relay.providers.base import Capabilities, ChatRequest, ChatResponse


class FakeProvider:
    def __init__(
        self,
        script: Iterable[ChatResponse | Exception],
        *,
        capabilities: Capabilities | None = None,
    ) -> None:
        self._script = deque(script)
        self._capabilities = Capabilities() if capabilities is None else capabilities
        self.requests: list[ChatRequest] = []

    def complete(self, req: ChatRequest) -> ChatResponse:
        self.requests.append(req.model_copy(deep=True))
        if not self._script:
            raise AssertionError("Fake provider script exhausted")
        step = self._script.popleft()
        if isinstance(step, Exception):
            raise step
        return step

    def capabilities(self) -> Capabilities:
        return self._capabilities
