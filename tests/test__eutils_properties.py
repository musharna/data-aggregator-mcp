"""Property-based tests of the E-utilities helpers' invariants (Hypothesis).

The oracle is the module's own contract:

- every 200 answer is either read or refused as ``UpstreamUnavailableError``; what a
  check passes, its reader reads (no bare ``ValueError``/``KeyError``/``TypeError``);
- esearch returns the count as the integer NCBI wrote and the idlist as sent;
- esummary returns the listed summaries in ``uids`` order, less each per-uid error;
- elink returns the union of every linkset's links, each once, in first-seen order;
- the request carries the ids comma-joined and ``api_key`` exactly when a key is set;
- no error quotes the key, wherever in the answer NCBI echoes it.

Deterministic (``derandomize=True``, no example database), bounded and offline: every
call goes through ``httpx.MockTransport``.
"""

from __future__ import annotations

import asyncio
import json
import os
from collections.abc import Callable, Coroutine
from typing import Any
from unittest import mock

import httpx
from hypothesis import HealthCheck, example, given, settings
from hypothesis import strategies as st

from data_aggregator_mcp import _eutils, _http, _ratelimit
from data_aggregator_mcp.errors import UpstreamUnavailableError

_FAST = settings(
    max_examples=150,
    derandomize=True,
    database=None,
    deadline=None,
    suppress_health_check=[HealthCheck.function_scoped_fixture, HealthCheck.too_slow],
)

_JSON: st.SearchStrategy[Any] = st.recursive(
    st.none() | st.booleans() | st.integers() | st.floats(allow_nan=False) | st.text(max_size=8),
    lambda inner: (
        st.lists(inner, max_size=3) | st.dictionaries(st.text(max_size=6), inner, max_size=3)
    ),
    max_leaves=8,
)
_UID = st.text(alphabet="0123456789", min_size=1, max_size=9)
_UIDS = st.lists(_UID, min_size=1, max_size=6)
_COUNT = st.one_of(
    st.integers(min_value=0, max_value=10**30).map(str),
    st.text(max_size=6),  # mostly not a count
    _JSON,
)


async def _no_sleep(*_a: object, **_k: object) -> None:
    return None


def _call(
    call: Callable[[httpx.AsyncClient], Coroutine[Any, Any, Any]],
    status: int,
    body: object,
    key: str | None = None,
) -> tuple[list[httpx.Request], Any]:
    """Run ``call`` against a server answering ``status``/``body`` to every request:
    the requests sent, and the result or the exception raised."""
    sent: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        sent.append(request)
        return httpx.Response(status, content=json.dumps(body).encode())

    async def go() -> Any:
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
            try:
                return await call(client)
            except Exception as exc:  # noqa: BLE001 - the property reads the type
                return exc

    with (
        mock.patch.object(_http.asyncio, "sleep", _no_sleep),
        mock.patch.object(_ratelimit, "acquire", _no_sleep),
        mock.patch.dict(os.environ),  # restored on exit
    ):
        os.environ.pop("NCBI_API_KEY", None)
        if key is not None:
            os.environ["NCBI_API_KEY"] = key
        return sent, asyncio.run(go())


def _esearch(c: httpx.AsyncClient) -> Coroutine[Any, Any, Any]:
    return _eutils.esearch(c, "pubmed", "cancer", retmax=2)


def _esummary(c: httpx.AsyncClient) -> Coroutine[Any, Any, Any]:
    return _eutils.esummary(c, "pubmed", ["1"])


def _elink(c: httpx.AsyncClient) -> Coroutine[Any, Any, Any]:
    return _eutils.elink(c, dbfrom="pubmed", db="gds", ids=["1"])


def _read_or_refused(out: object) -> None:
    assert not isinstance(out, BaseException) or isinstance(out, UpstreamUnavailableError), out


# --- what a check passes, its reader reads ---


@_FAST
@given(
    result=st.one_of(
        _JSON,
        st.fixed_dictionaries(
            {"count": _COUNT, "idlist": st.one_of(st.lists(_UID, max_size=3), _JSON)},
            optional={"ERROR": _JSON},
        ),
    ),
    error=st.one_of(st.none(), _JSON),
)
@example(result={"count": "9" * 4301, "idlist": []}, error=None)  # past int()'s digit limit
def test_esearch_reads_or_refuses_every_answer(result: object, error: object) -> None:
    body: dict[str, Any] = {"esearchresult": result}
    if error is not None:
        body["error"] = error
    _sent, out = _call(_esearch, 200, body)
    _read_or_refused(out)
    if not isinstance(out, BaseException):
        assert isinstance(result, dict)
        assert out == (int(result["count"]), result["idlist"])


@_FAST
@given(
    uids=st.one_of(_UIDS, _JSON),
    docs=st.dictionaries(_UID, st.one_of(_JSON, st.just({"uid": "1"}))),
    error=st.one_of(st.none(), _JSON),
)
def test_esummary_reads_or_refuses_every_answer(uids: object, docs: dict, error: object) -> None:
    body: dict[str, Any] = {"result": {"uids": uids, **docs}}
    if error is not None:
        body["error"] = error
    _sent, out = _call(_esummary, 200, body)
    _read_or_refused(out)


@_FAST
@given(
    linksets=st.one_of(
        _JSON,
        st.lists(
            st.one_of(
                _JSON,
                st.fixed_dictionaries(
                    {},
                    optional={
                        "linksetdbs": st.one_of(
                            _JSON,
                            st.lists(
                                st.fixed_dictionaries(
                                    {}, optional={"links": st.one_of(st.lists(_UID), _JSON)}
                                )
                            ),
                        )
                    },
                ),
            ),
            max_size=3,
        ),
    ),
    error=st.one_of(st.none(), _JSON),
)
def test_elink_reads_or_refuses_every_answer(linksets: object, error: object) -> None:
    body: dict[str, Any] = {"linksets": linksets}
    if error is not None:
        body["ERROR"] = error
    _sent, out = _call(_elink, 200, body)
    _read_or_refused(out)


# --- what each reader returns ---


@_FAST
@given(count=st.integers(min_value=0, max_value=10**40), ids=st.lists(_UID, max_size=20))
def test_esearch_returns_the_count_and_ids_as_sent(count: int, ids: list[str]) -> None:
    body = {"esearchresult": {"count": str(count), "idlist": ids}}
    _sent, out = _call(_esearch, 200, body)
    assert out == (count, ids)


@_FAST
@given(
    entries=st.lists(
        st.tuples(_UID, st.one_of(st.none(), st.just(""), st.text(min_size=1, max_size=8))),
        unique_by=lambda e: e[0],
        min_size=1,
        max_size=8,
    )
)
def test_esummary_returns_the_listed_docs_in_order_less_each_error(
    entries: list[tuple[str, str | None]],
) -> None:
    result: dict[str, Any] = {"uids": [u for u, _ in entries]}
    for u, err in entries:
        result[u] = {"uid": u} if err is None else {"uid": u, "error": err}
    _sent, out = _call(_esummary, 200, {"result": result})
    assert out == [result[u] for u, err in entries if not err]


@_FAST
@given(
    linksets=st.lists(
        st.lists(st.lists(_UID, max_size=5), max_size=3),  # linksets -> linksetdbs -> links
        max_size=3,
    )
)
def test_elink_returns_the_union_of_links_once_each_in_first_seen_order(
    linksets: list[list[list[str]]],
) -> None:
    body = {"linksets": [{"linksetdbs": [{"links": links} for links in dbs]} for dbs in linksets]}
    _sent, out = _call(_elink, 200, body)
    flat = [u for dbs in linksets for links in dbs for u in links]
    assert out == list(dict.fromkeys(flat))
    assert len(out) == len(set(out))
    assert set(out) == set(flat)


# --- what each call sends ---

_KEYS = st.one_of(st.none(), st.just(""), st.text(alphabet="0123456789abcdef", min_size=1))


def _calls_with(ids: list[str]) -> list[tuple[str, Callable[[httpx.AsyncClient], Any], Any]]:
    return [
        ("esummary.fcgi", lambda c: _eutils.esummary(c, "sra", ids), {"result": {"uids": []}}),
        (
            "elink.fcgi",
            lambda c: _eutils.elink(c, dbfrom="pubmed", db="sra", ids=ids),
            {"linksets": []},
        ),
    ]


@_FAST
@given(ids=st.lists(_UID, max_size=6), key=_KEYS)
def test_each_call_sends_the_ids_comma_joined_and_the_key_only_when_set(
    ids: list[str], key: str | None
) -> None:
    for path, call, answer in _calls_with(ids):
        sent, out = _call(call, 200, answer, key)
        if not ids:
            assert sent == [] and not out  # no ids: no request, an empty answer
            continue
        (req,) = sent
        assert req.url.path.endswith(path)
        assert req.url.params["id"] == ",".join(ids)
        assert req.url.params.get("api_key") == (key or None)


# --- no error quotes the key ---

# NCBI keys are hex; a fixed head makes a surviving prefix findable in any message.
_KEY = st.text(alphabet="0123456789abcdef", min_size=30, max_size=30).map(lambda t: "c0ffee" + t)


@_FAST
@given(
    key=_KEY,
    pad=st.integers(min_value=0, max_value=260),
    status=st.sampled_from([200, 400]),
    where=st.sampled_from(["api-key", "error", "ERROR", "esearchresult.ERROR"]),
    call=st.sampled_from([_esearch, _esummary, _elink]),
)
def test_no_error_quotes_the_api_key(
    key: str, pad: int, status: int, where: str, call: Callable[..., Any]
) -> None:
    echo = "x" * pad + key
    body: dict[str, Any] = {"api-key": key} if where == "api-key" else {}
    if where == "esearchresult.ERROR":
        body["esearchresult"] = {"ERROR": echo}
    elif where != "api-key":
        body[where] = echo
    else:
        body = {"pad": "x" * pad, **body}
    _sent, out = _call(call, status, body, key)
    assert isinstance(out, UpstreamUnavailableError), out
    assert "c0ff" not in str(out)
