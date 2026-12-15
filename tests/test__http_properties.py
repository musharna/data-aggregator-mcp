"""Property-based tests of `_http`'s invariants (Hypothesis).

The example tests pin answers someone thought of; these generate the rest. Each
property is the module's own contract: every status, body and header an upstream can
send ends as the parsed value or one of the package's typed errors, never a raw
exception; a retry never waits less than nothing or more than the cap; an error
excerpt is bounded and never quotes a secret; a DOI reaches the server as written.

Deterministic (``derandomize=True``, no example database) and bounded, so it is part
of the ordinary suite. No network: every request goes to ``httpx.MockTransport``.
"""

from __future__ import annotations

import asyncio
import json
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from datetime import UTC, datetime, timedelta
from email.utils import format_datetime
from typing import Any
from unittest import mock
from urllib.parse import unquote

import httpx
import pytest
from hypothesis import HealthCheck, example, given, settings
from hypothesis import strategies as st

from data_aggregator_mcp import _http
from data_aggregator_mcp.errors import (
    DataAggregatorError,
    NotFoundError,
    RateLimitError,
    UpstreamUnavailableError,
)

_FAST = settings(
    max_examples=200,
    derandomize=True,
    database=None,
    deadline=None,
    suppress_health_check=[HealthCheck.function_scoped_fixture, HealthCheck.too_slow],
)
_NOW = datetime(2026, 1, 2, 3, 4, 5, tzinfo=UTC)
_URL = "https://x.test/r"

_json = st.recursive(
    st.none()
    | st.booleans()
    | st.integers()
    | st.floats(allow_nan=False, allow_infinity=False)
    | st.text(max_size=8),
    lambda inner: st.lists(inner, max_size=3) | st.dictionaries(st.text(max_size=4), inner),
    max_leaves=12,
)
# A header value httpx will send: Latin-1, no line break or other control character.
_header_value = st.text(
    alphabet=st.characters(min_codepoint=0x20, max_codepoint=0xFF, blacklist_characters="\x7f"),
    max_size=40,
)
_SHAPES: list[type | tuple[type, ...]] = [dict, list, (dict, list), str, object]


@contextmanager
def _upstream(
    reply: Callable[[httpx.Request], httpx.Response],
) -> Iterator[tuple[httpx.AsyncClient, list[httpx.Request], list[float]]]:
    """A client answered by ``reply``, the requests it sent and every wait `_http` slept
    (none really sleeps, and the rate limiter is out of the way)."""
    sent: list[httpx.Request] = []
    waits: list[float] = []

    def handler(request: httpx.Request) -> httpx.Response:
        sent.append(request)
        return reply(request)

    async def _sleep(d: float, *_a: object) -> None:
        waits.append(d)

    async def _acquire(*_a: object) -> None:
        return None

    with (
        mock.patch.object(_http.asyncio, "sleep", _sleep),
        mock.patch.object(_http._ratelimit, "acquire", _acquire),
    ):
        yield httpx.AsyncClient(transport=httpx.MockTransport(handler)), sent, waits


def _run(coro_fn: Callable[[], Any]) -> Any:
    return asyncio.run(coro_fn())


# --- excerpt ------------------------------------------------------------------------------

_key = st.text(alphabet="abcdefghijklmnopqrstuvwxyz0123456789-_", min_size=8, max_size=80)


@_FAST
@given(text=st.text(max_size=400) | st.text(min_size=150, max_size=400))
@example(text="x" * 201)
def test_an_excerpt_without_secrets_is_the_first_200_characters(text: str) -> None:
    assert _http.excerpt(text) == text[:200]
    assert _http.excerpt(text, {}) == _http.excerpt(text, {"": "<KEY>"}) == text[:200]


@_FAST
@given(
    before=st.text(max_size=300),
    after=st.text(max_size=300),
    key=_key,
    copies=st.integers(1, 3),
)
@example(before="a" * 199, after="", key="k" * 50, copies=1)  # straddles the cut
def test_an_excerpt_never_quotes_any_part_of_a_key_that_crosses_the_cut(
    before: str, after: str, key: str, copies: int
) -> None:
    """Wherever the key falls, before, across or after the 200-character cut, no copy
    of it is quoted, and what is quoted is the start of the redacted text."""
    text = before + (key + after) * copies
    redacted = text.replace(key, "<KEY>")
    got = _http.excerpt(text, {key: "<KEY>"})
    assert key not in got
    assert len(got) <= 200
    assert got == redacted[:200]


# --- Retry-After --------------------------------------------------------------------------


@_FAST
@given(value=st.one_of(st.none(), st.text(max_size=40), _header_value))
def test_retry_after_is_none_or_a_wait_of_zero_or_more(value: str | None) -> None:
    """Whatever the header holds, the answer is None (use the backoff) or a wait that is
    not negative and not NaN; never an exception."""
    got = _http._retry_after(value, _NOW)
    assert got is None or got >= 0.0


@_FAST
@given(seconds=st.integers(0, 10**12), pad=st.sampled_from(["", " ", "\t"]))
def test_retry_after_reads_a_delay_in_seconds_exactly(seconds: int, pad: str) -> None:
    assert _http._retry_after(f"{pad}{seconds}{pad}", _NOW) == float(seconds)


@_FAST
@given(offset=st.integers(-(10**8), 10**8))
def test_retry_after_reads_an_http_date_as_the_seconds_until_it(offset: int) -> None:
    when = _NOW + timedelta(seconds=offset)
    got = _http._retry_after(format_datetime(when, usegmt=True), _NOW)
    assert got == max(0.0, float(offset))


@_FAST
@given(value=_header_value | st.integers(0, 10**6).map(str))
@example(value="3600")
@example(value=format_datetime(_NOW + timedelta(hours=1), usegmt=True))
def test_every_retry_waits_between_zero_and_the_cap(value: str) -> None:
    """A 503 with any Retry-After the transport can carry: each wait is in [0, 60] s,
    there is one fewer wait than tries, and the outage is typed."""
    reply = httpx.Response(503, headers={"Retry-After": value.encode("latin-1")})
    with _upstream(lambda _r: reply) as (client, sent, waits):

        async def go() -> None:
            async with client:
                await _http.request_with_retry(client, "GET", _URL, service="t")

        with pytest.raises(UpstreamUnavailableError):
            _run(go)
    assert len(sent) == 3
    assert len(waits) == 2
    assert all(0.0 <= w <= 60.0 for w in waits)


# --- status classification ----------------------------------------------------------------


@_FAST
@given(
    status=st.integers(200, 599) | st.sampled_from([204, 404, 429, 500, 502, 503, 504]),
    tries=st.integers(1, 4),
)
def test_every_status_ends_as_a_response_or_its_typed_error(status: int, tries: int) -> None:
    """The status table, generated: 2xx returns; 404 is NotFound; 429 and the
    retryable 5xx are tried ``tries`` times, then a rate limit or an outage the host
    caused; anything else is one try and an outage the host answered."""
    with _upstream(lambda _r: httpx.Response(status, text="x" * 300)) as (client, sent, waits):

        async def go() -> httpx.Response:
            async with client:
                return await _http.request_with_retry(
                    client, "GET", _URL, service="t", max_retries=tries
                )

        if 200 <= status < 300:
            assert _run(go).status_code == status
            assert len(sent) == 1
            return
        with pytest.raises(DataAggregatorError) as err:
            _run(go)
    retried = status in (429, 500, 502, 503, 504)
    assert len(sent) == (tries if retried else 1)
    assert waits == ([2.0**i for i in range(tries - 1)] if retried else [])
    if status == 404:
        assert type(err.value) is NotFoundError
    elif status == 429:
        assert type(err.value) is RateLimitError
    else:
        assert type(err.value) is UpstreamUnavailableError
        assert err.value.down is retried
    assert len(str(err.value)) < 300  # a 300-character body is quoted cut, if at all


# --- JSON bodies --------------------------------------------------------------------------


@_FAST
@given(value=_json, expect=st.sampled_from(_SHAPES))
def test_a_json_body_is_returned_when_its_shape_is_promised_else_an_outage(
    value: Any, expect: type | tuple[type, ...]
) -> None:
    body = json.dumps(value).encode()
    with _upstream(lambda _r: httpx.Response(200, content=body)) as (client, sent, _w):

        async def go() -> Any:
            async with client:
                return await _http.request_json(client, "GET", _URL, service="t", expect=expect)

        if isinstance(value, expect):
            assert _run(go) == value
            assert len(sent) == 1
        else:
            with pytest.raises(UpstreamUnavailableError, match="unparseable 200 body"):
                _run(go)
            assert len(sent) == 3


@_FAST
@given(
    body=st.binary(max_size=64) | _json.map(lambda v: json.dumps(v).encode()),
    charset=st.sampled_from([None, "utf-8", "latin-1", "utf-16", "bogus"]),
    status=st.sampled_from([200, 201, 204, 205]),
)
@example(body=b"\xe9" + b"y" * 2000, charset=None, status=200)  # quoted whole before 2026-12-15
@example(body=b"[" * 100_000, charset=None, status=200)  # RecursionError before 2026-12-15
def test_any_body_is_a_value_or_an_outage_never_a_raw_exception(
    body: bytes, charset: str | None, status: int
) -> None:
    """Bytes in any encoding, under any charset label, as any success status: the
    answer is a parsed value or ``UpstreamUnavailableError``; nothing else escapes."""
    headers = {"Content-Type": f"application/json; charset={charset}"} if charset else {}
    with _upstream(lambda _r: httpx.Response(status, content=body, headers=headers)) as (
        client,
        _s,
        _w,
    ):

        async def go() -> Any:
            async with client:
                return await _http.request_json(client, "GET", _URL, service="t", expect=object)

        try:
            _run(go)
        except UpstreamUnavailableError as exc:
            assert len(str(exc)) < 600


@_FAST
@given(body=st.dictionaries(st.sampled_from(["data", "errors", "x"]), _json, max_size=3))
@example(body={"errors": [{"message": "no"}], "data": {"a": 1}})
@example(body={"errors": ["no"]})
def test_graphql_returns_a_data_object_or_raises_typed(body: dict[str, Any]) -> None:
    payload = json.dumps(body).encode()
    with _upstream(lambda _r: httpx.Response(200, content=payload)) as (client, sent, _w):

        async def go() -> dict:
            async with client:
                return await _http.graphql(client, _URL, "{ q }", service="t")

        if not body.get("errors") and isinstance(body.get("data"), dict):
            assert _run(go) == body["data"]
            assert len(sent) == 1
            return
        with pytest.raises(UpstreamUnavailableError) as err:
            _run(go)
    # ``errors`` is the server's answer to this query: quoted, never retried. A body with
    # neither errors nor a data object is malformed: retried, then raised.
    if body.get("errors"):
        assert "answered GraphQL errors" in str(err.value)
        assert len(sent) == 1
    else:
        assert "unparseable 200 body" in str(err.value)
        assert len(sent) == 3


# --- doi_path -----------------------------------------------------------------------------

_doi = st.text(alphabet=st.characters(blacklist_categories=("Cs",)), max_size=30) | st.lists(
    st.sampled_from(["10.1234", ".", "..", "...", "a.b", "#", "?", "%2E", ""]), max_size=6
).map("/".join)


@_FAST
@given(doi=_doi)
@example(doi="10.1234/../../admin")
def test_a_doi_reaches_the_server_as_written(doi: str) -> None:
    """Whatever the DOI holds, the path the request carries decodes back to it: no
    character ends the path, starts a query, or is resolved away as a dot segment."""
    path = _http.doi_path(doi)
    assert unquote(path) == doi
    assert all(s not in (".", "..") for s in path.split("/"))
    sent = httpx.Request("GET", f"https://x.test/dois/{path}").url
    assert sent.query == b""
    assert sent.fragment == ""
    assert unquote(sent.raw_path.decode()) == f"/dois/{doi}"
