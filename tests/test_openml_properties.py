"""Property-based tests of the OpenML adapter's invariants (Hypothesis).

What each function promises, for every input of its type rather than the few a fixture
holds: a search query reaches OpenML as exactly one ``data_name`` path segment that
decodes back to the query; a dataset id reaches it as its digits without leading zeros,
however long; any other id is refused without a request; a list answer becomes one hit
per entry, in order; ``creator`` / ``tag`` become whole text values only.

Deterministic (``derandomize=True``, no example database), no network: every request
goes to ``httpx.MockTransport``.
"""

from __future__ import annotations

import asyncio
import re
from urllib.parse import unquote

import httpx
import pytest
from hypothesis import HealthCheck, example, given, settings
from hypothesis import strategies as st

from data_aggregator_mcp import _ratelimit, openml
from data_aggregator_mcp.errors import NotFoundError

_SETTINGS = settings(
    max_examples=200,
    derandomize=True,
    database=None,
    deadline=None,
    suppress_health_check=[HealthCheck.too_slow],
)
_LIST_PREFIX = b"/api/v1/json/data/list/data_name/"
# Text a JSON query can carry and UTF-8 can encode: a lone surrogate cannot be sent by
# any adapter (httpx refuses it for query parameters too), so it is not this module's.
_query = st.text(st.characters(exclude_categories=("Cs",)), max_size=40)
_RECORD = {"data_set_description": {"name": "iris", "url": "https://h/d/1/iris.arff"}}
_UNKNOWN = httpx.Response(412, json={"error": {"code": "111", "message": "Unknown dataset"}})


def _run(answer: httpx.Response, call):
    """``call(client)`` against a client that answers every request with ``answer``;
    returns ``(result or exception, requests)``. The courtesy rate limiter starts each
    example with a full bucket, as each search or resolve call does in use."""
    _ratelimit.reset()
    seen: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return answer

    async def go():
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as c:
            try:
                return await call(c)
            except Exception as exc:  # noqa: BLE001 - returned for the property to check
                return exc

    return asyncio.run(go()), seen


@_SETTINGS
@given(query=_query, size=st.integers(min_value=1, max_value=500))
@example(query=".", size=10)
@example(query="..", size=10)
@example(query="a/b?c#d%e", size=50)
def test_a_query_is_sent_as_one_name_segment_that_decodes_to_it(query, size):
    empty = httpx.Response(200, json={"data": {"dataset": []}})
    result, seen = _run(empty, lambda c: openml.search(c, query, size=size))
    assert result == (0, [])
    [req] = seen
    path = req.url.raw_path
    assert path.startswith(_LIST_PREFIX)
    segment, sep, limit = path[len(_LIST_PREFIX) :].rpartition(b"/limit/")
    assert sep and limit == str(min(size, openml.MAX_SIZE)).encode()
    assert b"/" not in segment and segment not in (b".", b"..")
    assert unquote(segment.decode("ascii")) == query


@_SETTINGS
@given(
    entries=st.lists(
        st.fixed_dictionaries(
            {"did": st.integers(min_value=1, max_value=10**9), "name": st.text(max_size=20)}
        ),
        max_size=12,
    )
)
def test_a_list_answer_is_one_hit_per_entry_in_order(entries):
    answer = httpx.Response(200, json={"data": {"dataset": entries}})
    result, _ = _run(answer, lambda c: openml.search(c, "q", size=50))
    total, hits = result
    assert total == len(entries)
    assert [h.id for h in hits] == [f"openml:{e['did']}" for e in entries]
    assert [h.title for h in hits] == [e["name"] for e in entries]
    assert all(h.source == "openml" and h.kind == "dataset" and h.files == [] for h in hits)


@_SETTINGS
@given(
    zeros=st.integers(min_value=0, max_value=5),
    lead=st.sampled_from("123456789"),
    rest=st.text("0123456789", max_size=40),
)
@example(zeros=2, lead="1", rest="1" * 4999)  # past int()'s 4300-digit limit
def test_a_positive_id_is_requested_as_its_digits_without_leading_zeros(zeros, lead, rest):
    digits = lead + rest
    ok, seen = _run(
        httpx.Response(200, json=_RECORD),
        lambda c: openml.resolve(c, f"openml: {'0' * zeros}{digits} "),
    )
    assert [r.url.path for r in seen] == [f"/api/v1/json/data/{digits}"]
    assert ok.id == f"openml:{digits}"
    assert ok.links[0].target_id == f"https://www.openml.org/d/{digits}"
    missing, _ = _run(_UNKNOWN, lambda c: openml.resolve(c, f"openml:{'0' * zeros}{digits}"))
    assert isinstance(missing, NotFoundError)
    assert str(missing) == f"[NotFoundError] OpenML has no dataset {digits}"


_WELL_FORMED = re.compile(r"0*[1-9][0-9]*")


@_SETTINGS
@given(local=st.text(max_size=30))
@example(local="0")
@example(local="")
@example(local="../../evil?x=1")
@example(local="６１")  # full-width "61": str.isdigit() is True for it
def test_any_other_id_is_refused_without_a_request(local):
    if _WELL_FORMED.fullmatch(local.strip()):
        return
    result, seen = _run(
        httpx.Response(200, json=_RECORD), lambda c: openml.resolve(c, f"openml:{local}")
    )
    assert seen == []
    assert isinstance(result, NotFoundError) and "malformed OpenML id" in str(result)


_item = st.one_of(
    st.text(max_size=8),
    st.none(),
    st.integers(),
    st.booleans(),
    st.dictionaries(st.text(max_size=3), st.text(max_size=3), max_size=2),
)


@_SETTINGS
@given(raw=st.one_of(st.text(max_size=12), st.lists(_item, max_size=8), _item))
def test_str_list_keeps_whole_text_values_only(raw):
    out = openml._str_list(raw)
    assert all(isinstance(v, str) and v for v in out)
    if isinstance(raw, str):
        assert out == ([raw] if raw else [])
    elif isinstance(raw, list):
        assert out == [v for v in raw if isinstance(v, str) and v]
    else:
        assert out == []
    assert openml._str_list(out) == out


@_SETTINGS
@given(url=st.text(max_size=40), did=st.from_regex(r"[1-9][0-9]{0,8}", fullmatch=True))
@example(url="https://h/a/x.pq", did="61")
@example(url="https://h/a/", did="61")
def test_parquet_name_is_one_segment_with_a_parquet_suffix(url, did):
    name = openml._parquet_name(url, did)
    assert "/" not in name and name.endswith((".pq", ".parquet"))
    tail = url.rpartition("/")[2]
    assert name == (tail if tail.endswith((".pq", ".parquet")) else f"dataset_{did}.pq")


@pytest.mark.parametrize("status", [200, 400, 404, 410, 500, 503])
@pytest.mark.parametrize(
    "body", [{"error": {"code": "372"}}, {"error": {"code": "111"}}, {"error": "x"}, [1]]
)
def test_only_a_412_carries_an_error_code(status, body):
    resp = httpx.Response(status, json=body)
    assert openml._error_code(resp) is None
    coded = httpx.Response(412, json={"error": {"code": 372}})  # positive control
    assert openml._error_code(coded) == "372" and openml._is_no_results(coded)
