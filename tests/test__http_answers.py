"""Answers `_http` must classify that its other tests never sent (review of `_http`).

Each test pairs the broken answer with the valid one beside it (the positive control),
and the ones about what httpx raises while it reads an answer drive a real HTTP server
on 127.0.0.1 as well as ``httpx.MockTransport``: what httpx does with a corrupt gzip
stream or a redirect loop is a property of httpx, which a fixture cannot vouch for.
"""

from __future__ import annotations

import asyncio
import gzip
import json
import threading
from collections.abc import Callable
from http.server import BaseHTTPRequestHandler
from typing import Any

import httpx
import pytest

from data_aggregator_mcp import _http
from data_aggregator_mcp.errors import DataAggregatorError, UpstreamUnavailableError
from tests._listeners import listener

_URL = "https://x.test/r"
_KEY = "sk-live-0123456789abcdef"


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


# --- a JSON body the parser cannot read -------------------------------------------------


async def test_a_body_that_is_not_utf8_is_quoted_by_position_not_whole(
    waits: list[float],
) -> None:
    """A 200 body that is neither UTF-8 nor labelled with a charset raised
    ``UnicodeDecodeError``, and `_http` quoted its ``repr``, which holds EVERY byte of
    the body: an endpoint echoing the API key put the key, unredacted, into the error
    the model endpoints log, along with the rest of a body of any length."""
    body = b'{"echo": "\xe9 ' + _KEY.encode() + b'", "pad": "' + b"y" * 5000 + b'"}'
    c, seen = _answering(httpx.Response(200, content=body))
    async with c:
        with pytest.raises(UpstreamUnavailableError) as err:
            await _http.request_json(
                c, "GET", _URL, service="llm", expect=dict, redact={_KEY: "<KEY>"}
            )
    message = str(err.value)
    assert _KEY not in message
    assert "yyyy" not in message
    assert message == (
        "[UpstreamUnavailableError] llm returned an unparseable 200 body after 3 tries:"
        " ValueError(\"body is not UTF-8 and names no charset: 'utf-8' codec can't decode"
        ' byte 0xe9 in position 10: invalid continuation byte")'
    )
    assert len(seen) == 3
    # Positive control: the same bytes, labelled with the charset they are in, are read.
    c, _ = _answering(
        httpx.Response(200, content=body, headers={"Content-Type": "text/json; charset=latin-1"})
    )
    async with c:
        got = await _http.request_json(c, "GET", _URL, service="llm", expect=dict)
    assert got["echo"] == f"é {_KEY}"


def _on_a_thread_with_stack(stack_bytes: int, fn: Callable[[], Any]) -> Any:
    """``fn()`` run on a new thread whose C stack is exactly ``stack_bytes``; its value,
    or the exception it raised, re-raised here."""
    box: dict[str, Any] = {}

    def run() -> None:
        try:
            box["value"] = fn()
        except BaseException as exc:  # handed back to the test thread as it was
            box["error"] = exc

    previous = threading.stack_size(stack_bytes)
    try:
        thread = threading.Thread(target=run)
        thread.start()
        thread.join()
    finally:
        threading.stack_size(previous)
    if "error" in box:
        raise box["error"]
    return box["value"]


def _nested(opener: str, depth: int) -> bytes:
    closer = "]" if opener == "[" else "}"
    return (opener * depth + "1" + closer * depth).encode()


_PARSER_STACK = 8 * 1024 * 1024
_PAST_THE_PARSER = 1_000_000


@pytest.mark.parametrize("opener", ["[", '{"a":'])
def test_json_nested_past_the_parser_is_a_malformed_body(waits: list[float], opener: str) -> None:
    """JSON nested deeper than the parser reads raised ``RecursionError`` out of `_http`:
    not a ``DataAggregatorError``, so no caller's fail-soft catch saw it, and the model
    endpoints' "skip on any upstream failure" sank the search instead.

    How deep that is depends on the interpreter: a fixed count up to 3.13, the C stack
    from 3.14, which read 100,000 levels on a CI runner with no stack limit and not on
    an 8 MB one. So the parse runs on a thread whose stack is 8 MB, and a million levels
    are past the parser on every supported Python."""
    deep = _nested(opener, _PAST_THE_PARSER)

    async def go() -> tuple[Any, list[httpx.Request]]:
        c, seen = _answering(httpx.Response(200, content=deep))
        async with c:
            with pytest.raises(UpstreamUnavailableError) as err:
                await _http.request_json(c, "GET", _URL, service="t", expect=object)
        return err.value, seen

    error, seen = _on_a_thread_with_stack(_PARSER_STACK, lambda: asyncio.run(go()))
    assert "t returned an unparseable 200 body after 3 tries: UnexpectedShapeError(" in str(error)
    assert "nested deeper than the JSON parser reads" in str(error)
    assert len(str(error)) < 400
    assert len(seen) == 3

    # Positive control: deep but readable nesting is returned as it is.
    ok = _nested(opener, 50)

    async def read() -> Any:
        c, _ = _answering(httpx.Response(200, content=ok))
        async with c:
            return await _http.request_json(c, "GET", _URL, service="t", expect=object)

    got = _on_a_thread_with_stack(_PARSER_STACK, lambda: asyncio.run(read()))
    assert json.dumps(got, separators=(",", ":")) == ok.decode()


async def test_deep_json_on_this_thread_is_read_whole_or_a_typed_error(
    waits: list[float],
) -> None:
    """On the test's own thread, whatever its stack, 100,000 levels are either read
    whole (3.14 with a large stack) or a malformed body; never a raw exception."""
    deep = _nested("[", 100_000)
    c, _ = _answering(httpx.Response(200, content=deep))
    async with c:
        try:
            got = await _http.request_json(c, "GET", _URL, service="t", expect=object)
        except UpstreamUnavailableError as exc:
            assert "nested deeper than the JSON parser reads" in str(exc)
        else:
            for _ in range(100_000):
                (got,) = got
            assert got == 1


async def test_each_unreadable_json_body_is_a_data_aggregator_error(waits: list[float]) -> None:
    """Each is caught by ``except DataAggregatorError`` (what the enrichments and model
    endpoints catch), so one bad answer is one source's error, not an exception out of
    the whole call: bytes in no encoding, and an array that never closes."""
    bad = [
        httpx.Response(200, content=b"\xff\xfe\xfa"),
        httpx.Response(200, content=b"[" * 100_000),
    ]
    for answer in bad:
        c, _ = _answering(answer)
        async with c:
            with pytest.raises(DataAggregatorError):
                await _http.request_json(c, "GET", _URL, service="t", expect=object)


# --- a DOI whose segments are dot segments ----------------------------------------------


@pytest.mark.parametrize(
    ("doi", "path"),
    [
        ("10.1234/../../admin", "/dois/10.1234/%2E%2E/%2E%2E/admin"),
        ("10.1234/./x", "/dois/10.1234/%2E/x"),
        ("10.1234/..", "/dois/10.1234/%2E%2E"),
        # Positive controls: dots inside a segment are ordinary DOI characters.
        ("10.5281/zenodo.123", "/dois/10.5281/zenodo.123"),
        ("10.1234/a..b/.c/d.", "/dois/10.1234/a..b/.c/d."),
        ("10.1234/...", "/dois/10.1234/..."),
    ],
)
async def test_a_dot_segment_in_a_doi_reaches_the_server_as_written(doi: str, path: str) -> None:
    """``quote`` leaves ``.`` alone, and httpx removes ``.`` and ``..`` path segments
    (RFC 3986 §5.2.4) before it sends, so ``/dois/10.1234/../../admin`` was sent as
    ``/admin``: the upstream was asked about a different resource, the class
    ``doi_path`` exists to stop. Driven at a real server to see what goes on the wire."""
    with listener() as srv:
        async with httpx.AsyncClient() as c:
            await _http.request_with_retry(
                c,
                "GET",
                srv.url("/dois/" + _http.doi_path(doi)),
                service="t",
                not_found_returns=None,
            )
    assert [hit[1] for hit in srv.hits] == [path]


# --- empty_answer and refused, table-driven -----------------------------------------------

_EMPTY = object()


@pytest.mark.parametrize(
    ("status", "empty", "refusal", "declared", "outcome", "tries"),
    [
        # empty_answer names "zero hits" as the declared no-content value, before refused.
        (412, True, "never asked", True, _EMPTY, 1),
        # ... but only where the caller declared what no content is: else classified.
        (412, True, False, False, "t → HTTP 412: body", 1),
        (412, False, False, True, "t → HTTP 412: body", 1),
        # refused: an outage of this client, at once, even on a status otherwise retried.
        (403, False, True, False, "t refused this client (HTTP 403)", 1),
        (503, False, True, False, "t refused this client (HTTP 503)", 1),
        (
            403,
            False,
            "blocked tonight",
            False,
            "t refused this client (HTTP 403): blocked tonight",
            1,
        ),
        # Positive controls: a predicate that answers no leaves the usual classification.
        (403, False, False, False, "t → HTTP 403: body", 1),
        (503, False, "", False, "t exhausted 2 retries (last HTTP 503)", 2),
    ],
)
async def test_empty_answer_and_refused_classify_an_error_status(
    waits: list[float],
    status: int,
    empty: bool,
    refusal: bool | str,
    declared: bool,
    outcome: object,
    tries: int,
) -> None:
    def refused(_r: httpx.Response) -> bool | str:
        if refusal == "never asked":
            raise AssertionError("refused() asked after empty_answer() matched")
        return refusal

    c, seen = _answering(httpx.Response(status, text="body"))
    extra = {"no_content_returns": _EMPTY} if declared else {}
    async with c:
        call = _http.request_json(
            c,
            "GET",
            _URL,
            service="t",
            expect=dict,
            max_retries=2,
            empty_answer=lambda r: empty and r.status_code == status,
            refused=refused,
            **extra,
        )
        if outcome is _EMPTY:
            assert await call is _EMPTY
        else:
            with pytest.raises(UpstreamUnavailableError) as err:
                await call
            assert str(err.value) == f"[UpstreamUnavailableError] {outcome}"
            assert err.value.down is ("refused" in str(outcome) or "exhausted" in str(outcome))
    assert len(seen) == tries
