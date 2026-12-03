from collections.abc import Iterator
from contextlib import closing

import httpx
import pytest

from relay.providers.base import DefinitivelyUnbilledError

_URL = "https://models.example/v1/chat/completions"
_HEADERS = {"Authorization": "Bearer secret"}


def test_status_retries_keep_one_stream_bound_to_the_request(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from relay.providers import _http

    delays: list[float] = []
    monkeypatch.setattr(_http, "sleep", delays.append)
    statuses = iter((429, 503, 200))

    def respond(request: httpx.Request) -> httpx.Response:
        assert request.method == "POST"
        assert request.headers["accept"] == "text/event-stream"
        assert request.headers["authorization"] == "Bearer secret"
        return httpx.Response(
            next(statuses),
            content=b": keepalive\r\n\r\nevent: reply\r\ndata: a\r\ndata: b\r\n\r\n",
        )

    with httpx.Client(transport=httpx.MockTransport(respond)) as client:
        with closing(
            _http.stream_events(client, url=_URL, headers=_HEADERS, payload={})
        ) as events:
            assert list(events) == [("reply", "a\nb")]
    assert len(delays) == 2
    assert 0 < delays[0] < delays[1]


def test_pre_stream_backoff_respects_retry_after(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from relay.providers import _http

    delays: list[float] = []
    monkeypatch.setattr(_http, "sleep", delays.append)
    replies = iter(
        (
            httpx.Response(429, headers={"Retry-After": "3"}),
            httpx.Response(200, content=b"data: done\n\n"),
        )
    )
    with httpx.Client(transport=httpx.MockTransport(lambda _: next(replies))) as client:
        assert list(
            _http.stream_events(client, url=_URL, headers=_HEADERS, payload={})
        ) == [("message", "done")]
    assert delays == [3.0]


@pytest.mark.parametrize(
    ("status", "unbilled", "attempts"),
    [(401, True, 1), (502, True, 4), (529, True, 4), (500, False, 1)],
)
def test_status_failure_keeps_billing_classification(
    monkeypatch: pytest.MonkeyPatch, status: int, unbilled: bool, attempts: int
) -> None:
    from relay.providers import _http

    monkeypatch.setattr(_http, "sleep", lambda _: None)
    called = 0

    def respond(request: httpx.Request) -> httpx.Response:
        nonlocal called
        called += 1
        return httpx.Response(status, content=b"sensitive request content")

    with httpx.Client(transport=httpx.MockTransport(respond)) as client:
        with pytest.raises(
            DefinitivelyUnbilledError if unbilled else _http.ProviderError
        ) as failure:
            list(_http.stream_events(client, url=_URL, headers=_HEADERS, payload={}))
    assert str(status) in str(failure.value)
    assert "sensitive" not in str(failure.value)
    assert called == attempts


@pytest.mark.parametrize(
    ("transport_error", "unbilled"),
    [(httpx.ConnectTimeout, True), (httpx.ReadTimeout, False)],
)
def test_transport_failures_before_headers_are_never_retried(
    transport_error: type[httpx.RequestError], unbilled: bool
) -> None:
    from relay.providers import _http

    called = 0

    def respond(request: httpx.Request) -> httpx.Response:
        nonlocal called
        called += 1
        raise transport_error("sensitive request content", request=request)

    with httpx.Client(transport=httpx.MockTransport(respond)) as client:
        with pytest.raises(
            DefinitivelyUnbilledError if unbilled else _http.ProviderError,
            match=transport_error.__name__,
        ):
            list(_http.stream_events(client, url=_URL, headers=_HEADERS, payload={}))
    assert called == 1


class _Stream(httpx.SyncByteStream):
    def __iter__(self) -> Iterator[bytes]:
        yield b"\xef\xbb\xbf: comment\r\ndata: caf\xc3"
        yield b"\xa9\r"
        yield b"\n\r\n"
        raise httpx.RemoteProtocolError("connection dropped")


def test_stream_drop_after_a_split_utf8_event_is_never_retried() -> None:
    from relay.providers import _http

    called = 0

    def respond(request: httpx.Request) -> httpx.Response:
        nonlocal called
        called += 1
        assert request.extensions["timeout"]["read"] > 0
        return httpx.Response(200, stream=_Stream())

    with httpx.Client(transport=httpx.MockTransport(respond)) as client:
        with closing(
            _http.stream_events(client, url=_URL, headers=_HEADERS, payload={})
        ) as events:
            assert next(events) == ("message", "caf\u00e9")
            with pytest.raises(_http.ProviderError, match="RemoteProtocolError"):
                next(events)
    assert called == 1


def test_stream_deadline_applies_even_during_a_partially_received_line(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from relay.providers import _http

    ticks = iter((0.0, 30.0, 1300.0))
    monkeypatch.setattr(_http, "monotonic", lambda: next(ticks))

    def respond(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, stream=_Stream())

    with httpx.Client(transport=httpx.MockTransport(respond)) as client:
        with pytest.raises(_http.ProviderError, match="total time limit"):
            list(_http.stream_events(client, url=_URL, headers=_HEADERS, payload={}))


def test_model_probe_does_not_forward_credentials_on_redirect() -> None:
    from relay.providers import _http

    def respond(request: httpx.Request) -> httpx.Response:
        assert str(request.url) == _URL
        assert request.method == "GET"
        assert request.headers["authorization"] == "Bearer secret"
        return httpx.Response(307, headers={"location": "https://other.example/"})

    with httpx.Client(
        transport=httpx.MockTransport(respond), follow_redirects=True
    ) as client:
        with pytest.raises(_http.ProviderError, match="HTTP 307"):
            _http.check_model(client, url=_URL, headers=_HEADERS)


@pytest.mark.parametrize("content", [b"<html>dashboard</html>", b'{"error":"unknown"}'])
def test_model_probe_rejects_success_status_without_model_metadata(
    content: bytes,
) -> None:
    from relay.providers import _http

    transport = httpx.MockTransport(lambda _: httpx.Response(200, content=content))
    with httpx.Client(transport=transport) as client:
        with pytest.raises(_http.ProviderError, match="model metadata"):
            _http.check_model(client, url=_URL, headers=_HEADERS)
