"""HTTP transport for streamed completions and model metadata requests."""

import re
from collections.abc import Generator, Iterator, Mapping
from contextlib import nullcontext
from email.utils import parsedate_to_datetime
from time import monotonic, sleep, time

import httpx
from httpx import Client

from relay.providers.base import DefinitivelyUnbilledError

_STREAM_TIMEOUT = httpx.Timeout(90.0, connect=10.0, pool=10.0, write=30.0)
_TOTAL_SECONDS = 20 * 60
_MODEL_TIMEOUT = httpx.Timeout(10.0)
_RETRY_STATUS = frozenset({429, 502, 503, 529})
_BACKOFF_SECONDS = (0.5, 1.0, 2.0)
_BEFORE_SEND = (httpx.ConnectError, httpx.ConnectTimeout, httpx.PoolTimeout)
_LINE_END = re.compile(r"\r\n|\r|\n")


class ProviderError(RuntimeError):
    """A provider failure whose billing outcome cannot be inferred."""


def _stream_lines(response: httpx.Response, deadline: float) -> Iterator[str]:
    # Check the deadline as bytes arrive, even when an event or line is incomplete.
    response.encoding = "utf-8"
    fragments: list[str] = []
    skip_lf = False
    first_chunk = True
    for chunk in response.iter_text():
        if monotonic() >= deadline:
            raise ProviderError("Provider stream exceeded its total time limit")
        if first_chunk:
            chunk = chunk.removeprefix("\ufeff")
            first_chunk = False
        if not chunk:
            continue
        if skip_lf:
            chunk = chunk.removeprefix("\n")
            if not chunk:
                skip_lf = False
                continue
        start = 0
        for end in _LINE_END.finditer(chunk):
            fragments.append(chunk[start : end.start()])
            yield "".join(fragments)
            fragments.clear()
            start = end.end()
        if start < len(chunk):
            fragments.append(chunk[start:])
        skip_lf = chunk.endswith("\r")


def _events(response: httpx.Response, deadline: float) -> Iterator[tuple[str, str]]:
    event = "message"
    data: list[str] = []
    for line in _stream_lines(response, deadline):
        if not line:
            if data:
                yield event, "\n".join(data)
            event = "message"
            data.clear()
            continue
        field, _, value = line.partition(":")
        value = value.removeprefix(" ")
        if field == "event":
            event = value or "message"
        elif field == "data":
            data.append(value)


def _retry_after(headers: httpx.Headers) -> float:
    value = headers.get("retry-after", "").strip()
    if not value:
        return 0.0
    if value.isascii() and value.isdecimal():
        return float(value)
    try:
        instant = parsedate_to_datetime(value)
        if instant.tzinfo is not None:
            return max(0.0, instant.timestamp() - time())
    except (OSError, OverflowError, ValueError):
        pass
    return 0.0


def stream_events(
    client: Client | None,
    *,
    url: str,
    headers: Mapping[str, str],
    payload: dict[str, object],
) -> Generator[tuple[str, str], None, None]:
    """Yield complete SSE frames, retrying only explicit pre-stream rejections."""
    deadline = monotonic() + _TOTAL_SECONDS
    retries = iter(_BACKOFF_SECONDS)
    with Client() if client is None else nullcontext(client) as http:
        while True:
            received_headers = False
            try:
                with http.stream(
                    "POST",
                    url,
                    headers={"Accept": "text/event-stream", **headers},
                    json=payload,
                    timeout=_STREAM_TIMEOUT,
                    follow_redirects=False,
                ) as response:
                    received_headers = True
                    if response.is_success:
                        yield from _events(response, deadline)
                        return
                    status = response.status_code
                    retry_after = _retry_after(response.headers)
            except (httpx.HTTPError, httpx.InvalidURL) as exc:
                detail = f"Provider request failed ({type(exc).__name__})"
                if not received_headers and isinstance(exc, _BEFORE_SEND):
                    raise DefinitivelyUnbilledError(detail) from None
                raise ProviderError(detail) from None

            if status in _RETRY_STATUS:
                delay = next(retries, None)
                if delay is not None:
                    delay = max(delay, retry_after)
                    if monotonic() + delay < deadline:
                        sleep(delay)
                        continue
            detail = f"Provider request returned HTTP {status}"
            if 400 <= status < 500 or status in _RETRY_STATUS:
                raise DefinitivelyUnbilledError(detail)
            raise ProviderError(detail)


def check_model(
    client: Client | None,
    *,
    url: str,
    headers: Mapping[str, str],
    wrapped: bool = False,
) -> None:
    """Check the model metadata endpoint without requesting a generation."""
    with Client() if client is None else nullcontext(client) as http:
        try:
            with http.stream(
                "GET",
                url,
                headers=headers,
                timeout=_MODEL_TIMEOUT,
                follow_redirects=False,
            ) as response:
                if not response.is_success:
                    raise ProviderError(
                        f"Model lookup returned HTTP {response.status_code}"
                    )
                response.read()
                metadata: object = response.json()
        except (httpx.HTTPError, httpx.InvalidURL) as exc:
            raise ProviderError(f"Model lookup failed ({type(exc).__name__})") from None
        except (ValueError, RecursionError):
            raise ProviderError("Provider did not return model metadata") from None

    if wrapped and isinstance(metadata, dict):
        metadata = metadata.get("data")
    model_id = metadata.get("id") if isinstance(metadata, dict) else None
    if not isinstance(model_id, str) or not model_id.strip():
        raise ProviderError("Provider did not return model metadata")
