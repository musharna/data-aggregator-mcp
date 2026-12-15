"""Answers `_http` must classify that its other tests never sent (review of `_http`).

Each test pairs the broken answer with the valid one beside it (the positive control),
and the ones about what httpx raises while it reads an answer drive a real HTTP server
on 127.0.0.1 as well as ``httpx.MockTransport``: what httpx does with a corrupt gzip
stream or a redirect loop is a property of httpx, which a fixture cannot vouch for.
"""

from __future__ import annotations

import gzip
from http.server import BaseHTTPRequestHandler

import httpx
import pytest

from data_aggregator_mcp import _http
from data_aggregator_mcp.errors import UpstreamUnavailableError
from tests._listeners import listener

_URL = "https://x.test/r"


@pytest.fixture
def waits(monkeypatch: pytest.MonkeyPatch) -> list[float]:
    """Every delay `_http` sleeps, in order; nothing really sleeps."""
    seen: list[float] = []

    async def _record(d: float, *_a: object) -> None:
        seen.append(d)

    monkeypatch.setattr(_http.asyncio, "sleep", _record)
    return seen


def _answering(*responses: httpx.Response) -> tuple[httpx.AsyncClient, list[httpx.Request]]:
    """A client whose requests get ``responses`` in turn (the last repeats)."""
    seen: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return responses[min(len(seen), len(responses)) - 1]

    return httpx.AsyncClient(transport=httpx.MockTransport(handler)), seen


def _gzipped(body: bytes, *, corrupt: bool = False):
    """A route answering 200 with ``body`` gzipped, or with bytes that only claim to be."""
    data = b"this is not a gzip stream" if corrupt else gzip.compress(body)

    def route(h: BaseHTTPRequestHandler) -> None:
        h.send_response(200)
        h.send_header("Content-Type", "application/json")
        h.send_header("Content-Encoding", "gzip")
        h.send_header("Content-Length", str(len(data)))
        h.end_headers()
        h.wfile.write(data)

    return route


def _to(location: str):
    def route(h: BaseHTTPRequestHandler) -> None:
        h.send_response(302)
        h.send_header("Location", location)
        h.send_header("Content-Length", "0")
        h.end_headers()

    return route


# --- a body httpx cannot decode, and a redirect loop -------------------------------------


async def test_an_undecodable_body_is_a_typed_error_not_a_raw_httpx_one(
    waits: list[float],
) -> None:
    """A gzip-labelled body that is not gzip made httpx raise ``DecodingError`` while it
    read the answer. That is a ``RequestError`` but not a ``TransportError``, so it left
    `_http` raw: a caller's ``except DataAggregatorError`` (an enrichment, the model
    endpoints) did not catch it. It is a malformed body: retried, then an outage with
    ``down`` false, since the host did answer."""
    with listener() as srv:
        srv.routes["/bad"] = _gzipped(b"", corrupt=True)
        srv.routes["/ok"] = _gzipped(b'{"ok": 1}')
        async with httpx.AsyncClient() as c:
            assert await _http.request_json(  # positive control: real gzip still reads
                c, "GET", srv.url("/ok"), service="t", expect=dict
            ) == {"ok": 1}
            for call in (_http.request_json, _http.request_with_retry, _http.request_xml):
                kwargs = {"expect": dict} if call is _http.request_json else {}
                waits.clear()
                srv.hits.clear()
                with pytest.raises(UpstreamUnavailableError) as err:
                    await call(c, "GET", srv.url("/bad"), service="t", max_retries=2, **kwargs)
                assert "t returned an undecodable body after 2 tries: DecodingError(" in str(
                    err.value
                )
                assert err.value.down is False
                assert isinstance(err.value.__cause__, httpx.DecodingError)
                assert len(srv.hits) == 2
                assert waits == [1.0]


async def test_a_redirect_loop_is_a_typed_error_and_is_not_retried(waits: list[float]) -> None:
    """A redirect loop raised a raw ``httpx.TooManyRedirects`` out of `_http`. Retrying
    it would only walk the same loop again (every hop a request, none of them paced by
    the rate limiter), so it is raised on the first try."""
    with listener() as srv:
        srv.routes["/loop"] = _to("/loop")
        srv.routes["/hop"] = _to("/ok")
        srv.routes["/ok"] = _gzipped(b'{"ok": 1}')
        async with httpx.AsyncClient(max_redirects=2) as c:
            assert await _http.request_json(  # positive control: a redirect is followed
                c, "GET", srv.url("/hop"), service="t", expect=dict
            ) == {"ok": 1}
            srv.hits.clear()
            with pytest.raises(UpstreamUnavailableError) as err:
                await _http.request_json(c, "GET", srv.url("/loop"), service="t", expect=dict)
    assert str(err.value) == (
        "[UpstreamUnavailableError] t redirected more often than the client allows:"
        " TooManyRedirects('Exceeded maximum allowed redirects.')"
    )
    assert err.value.down is False
    assert len(srv.hits) == 3  # the request and the two redirects followed; one try
    assert waits == []


async def test_follow_redirects_false_never_meets_the_loop() -> None:
    """Positive control for the redirect fix: unfollowed, the 3xx itself comes back."""
    c, seen = _answering(httpx.Response(302, headers={"Location": _URL}))
    async with c:
        resp = await _http.request_with_retry(c, "GET", _URL, service="t", follow_redirects=False)
    assert resp.status_code == 302
    assert len(seen) == 1
