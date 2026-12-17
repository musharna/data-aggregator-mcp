"""Property-based tests of ``hf_datasets_server`` (Hypothesis), against its own contract.

- A well-formed list maps one to one: every file, in order, its URL as sent, its name the
  file's path on the conversion branch, whatever query or fragment the URL carries.
- One malformed file anywhere fails the whole answer as an outage, never a shorter list.
- Every status is read as the docstring says: 401, 404, 501 and no content are "no
  readable view"; a retryable status is retried once; anything else is an outage.
- The readers are total: no URL or JSON value escapes them as anything but an answer.
- The dataset id reaches datasets-server as sent, whatever it holds.

Deterministic (``derandomize=True``, no example database) and bounded, like
``test_fuzz_properties.py``. No network: every request goes to ``httpx.MockTransport``.
"""

from __future__ import annotations

import asyncio
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from typing import Any
from unittest import mock

import httpx
import pytest
from hypothesis import HealthCheck, given, settings
from hypothesis import strategies as st

from data_aggregator_mcp import _http, _ratelimit, hf_datasets_server
from data_aggregator_mcp.errors import NotFoundError, RateLimitError, UpstreamUnavailableError

_FAST = settings(
    max_examples=150,
    derandomize=True,
    database=None,
    deadline=None,
    suppress_health_check=[HealthCheck.function_scoped_fixture, HealthCheck.too_slow],
)

_ON_BRANCH = "/resolve/refs%2Fconvert%2Fparquet/"
_ENVELOPE = (
    r"^\[UpstreamUnavailableError\] HF datasets-server returned an unparseable 200 body "
    r"after 2 tries: UpstreamEnvelopeError\(['\"]no datasets-server parquet list in \{"
)


async def _no_sleep(*_a: object, **_k: object) -> None:
    return None


@contextmanager
def _client(handler: Callable[[httpx.Request], httpx.Response]) -> Iterator[httpx.AsyncClient]:
    # Each example is a fresh run: without the reset the host's 10/s pacing holds every
    # example after the first burst for a real 100 ms.
    with mock.patch.object(_http.asyncio, "sleep", _no_sleep):
        _ratelimit.reset()
        yield httpx.AsyncClient(transport=httpx.MockTransport(handler))


def _parquet_files(handler: Callable[[httpx.Request], httpx.Response], ds_id: str = "o/n") -> Any:
    async def go() -> Any:
        with _client(handler) as c:
            async with c:
                return await hf_datasets_server.parquet_files(c, ds_id)

    return asyncio.run(go())


def _answer(body: Any) -> Callable[[httpx.Request], httpx.Response]:
    return lambda _r: httpx.Response(200, json=body)


# --- strategies -----------------------------------------------------------------------

# A path segment: any character but the three that end one ("/") or end the path ("?",
# "#"), surrogates excluded since JSON cannot carry them.
_segment = st.text(
    st.characters(blacklist_characters="/?#", blacklist_categories=("Cs",)),
    min_size=1,
    max_size=10,
)
# What may follow a path: nothing, a query, a fragment or both, holding anything at all,
# the branch marker included.
_after_path = st.one_of(
    st.just(""),
    st.builds(lambda q: "?" + q, st.text(max_size=12)),
    st.builds(lambda f: "#" + f, st.text(max_size=12)),
    st.builds(lambda q, f: f"?{q}#{f}", st.text(max_size=8), st.text(max_size=8)),
    st.sampled_from([f"?r={_ON_BRANCH}a/b/c", f"#{_ON_BRANCH}a/b/c", "?download=true"]),
)
_json_floats = st.floats(allow_nan=False, allow_infinity=False)  # what JSON can carry
_json_leaf = st.none() | st.booleans() | st.integers() | _json_floats | st.text(max_size=6)
_json = st.recursive(
    _json_leaf,
    lambda inner: st.lists(inner, max_size=3) | st.dictionaries(st.text(max_size=5), inner),
    max_leaves=8,
)


@st.composite
def _good_file(draw: st.DrawFn) -> tuple[dict, str]:
    """A well-formed converted file and the name it must be listed under."""
    owner, name, config, directory, filename = (draw(_segment) for _ in range(5))
    path = f"{config}/{directory}/{filename}"
    url = f"https://huggingface.co/datasets/{owner}/{name}{_ON_BRANCH}{path}"
    entry: dict[str, Any] = draw(
        st.dictionaries(st.sampled_from(["dataset", "config", "split", "filename"]), _json)
    )
    entry["url"] = url + draw(_after_path)
    size = draw(st.none() | st.integers() | st.just("absent"))
    if size != "absent":
        entry["size"] = size
    return entry, path


def _off_branch_url(draw: st.DrawFn) -> str:
    segments = draw(st.lists(_segment, max_size=5))
    base = "https://huggingface.co/datasets/o/n"
    shape = draw(st.sampled_from(["wrong-count", "empty-segment", "no-branch", "marker-after"]))
    if shape == "wrong-count":
        segments = [s for s in segments if s][:5]
        if len(segments) == 3:
            segments.append("x")
        return f"{base}{_ON_BRANCH}" + "/".join(segments)
    if shape == "empty-segment":
        three = (segments + ["a", "b", "c"])[:3]
        three[draw(st.integers(0, 2))] = ""
        return f"{base}{_ON_BRANCH}" + "/".join(three)
    if shape == "no-branch":
        return f"{base}/resolve/main/" + "/".join(segments)
    # The marker only in the query or the fragment: the path is not on the branch.
    sep = draw(st.sampled_from("?#"))
    return f"{base}/raw{sep}{_ON_BRANCH}a/b/c.parquet"


@st.composite
def _bad_file(draw: st.DrawFn) -> Any:
    """A file the mapping cannot read: wrong shape, wrong-typed field, or off the branch."""
    good, _ = draw(_good_file())
    kind = draw(st.sampled_from(["not-a-dict", "url-type", "no-url", "size-type", "url-path"]))
    if kind == "not-a-dict":
        return draw(_json.filter(lambda v: not isinstance(v, dict)))
    if kind == "url-type":
        return good | {"url": draw(_json.filter(lambda v: not isinstance(v, str)))}
    if kind == "no-url":
        return {k: v for k, v in good.items() if k != "url"}
    if kind == "size-type":
        wrong = st.booleans() | _json_floats | st.text(max_size=4) | st.lists(st.integers())
        return good | {"size": draw(wrong)}
    return good | {"url": _off_branch_url(draw)}


# --- properties -----------------------------------------------------------------------


@_FAST
@given(st.lists(_good_file(), max_size=8))
def test_a_well_formed_list_maps_one_to_one_in_order(files):
    body = {"parquet_files": [e for e, _ in files], "partial": False}
    got = _parquet_files(_answer(body))
    assert [(f.name, f.url, f.size, f.source) for f in got] == [
        (path, e["url"], e.get("size"), "hf-datasets-server") for e, path in files
    ]
    assert all(f.mime is None and f.checksum is None for f in got)


@_FAST
@given(st.lists(_good_file(), max_size=6), _bad_file(), st.data())
def test_one_bad_file_anywhere_fails_the_answer_never_fewer_files(files, bad, data):
    entries = [e for e, _ in files]
    at = data.draw(st.integers(0, len(entries)))
    sent: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        sent.append(request.url.params["dataset"])
        if request.url.params["dataset"] == "o/ok":
            return httpx.Response(200, json={"parquet_files": entries})
        return httpx.Response(200, json={"parquet_files": [*entries[:at], bad, *entries[at:]]})

    with pytest.raises(UpstreamUnavailableError, match=_ENVELOPE):
        _parquet_files(handler, "o/bad")
    assert sent == ["o/bad", "o/bad"]  # retried once: a malformed 200 may be transient
    # Positive control: the same list without the bad file is read whole.
    assert [f.url for f in _parquet_files(handler, "o/ok")] == [e["url"] for e in entries]


@_FAST
@given(st.integers(400, 599) | st.sampled_from([204, 205]), st.text(max_size=20))
def test_every_status_is_read_as_the_docstring_says(status, text):
    sent: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        sent.append(request)
        return httpx.Response(status, text=text)

    if status in (204, 205, 401, 501):
        with pytest.raises(NotFoundError, match=r"has no readable converted view of 'o/n'$"):
            _parquet_files(handler)
        assert len(sent) == 1
    elif status == 404:
        with pytest.raises(
            NotFoundError, match=r"^\[NotFoundError\] HF datasets-server → HTTP 404"
        ):
            _parquet_files(handler)
        assert len(sent) == 1
    elif status == 429:
        with pytest.raises(RateLimitError):
            _parquet_files(handler)
        assert len(sent) == hf_datasets_server.MAX_RETRIES
    elif status in (500, 502, 503, 504):
        with pytest.raises(UpstreamUnavailableError, match=rf"\(last HTTP {status}\)$"):
            _parquet_files(handler)
        assert len(sent) == hf_datasets_server.MAX_RETRIES
    else:
        with pytest.raises(UpstreamUnavailableError, match=rf"→ HTTP {status}"):
            _parquet_files(handler)
        assert len(sent) == 1


@_FAST
@given(st.text(max_size=60) | st.builds(lambda a, b: a + _ON_BRANCH + b, st.text(), st.text()))
def test_the_branch_path_is_a_tail_of_the_urls_path(url):
    path = hf_datasets_server._branch_path(url)
    before_query = url.partition("#")[0].partition("?")[0]
    assert "?" not in path and "#" not in path
    assert before_query.endswith(path)
    assert (path != "") <= (_ON_BRANCH in before_query)


@_FAST
@given(_json)
def test_is_file_reads_any_json_value_without_raising(value):
    assert hf_datasets_server._is_file(value) in (True, False)
    # Positive control: the same value under a well-formed file's keys is a file.
    url = f"https://huggingface.co/datasets/o/n{_ON_BRANCH}c/s/0.parquet"
    assert hf_datasets_server._is_file({"x": value, "url": url, "size": None})


@_FAST
@given(st.text(st.characters(blacklist_categories=("Cs",)), min_size=1, max_size=30))
def test_the_dataset_id_reaches_datasets_server_as_sent(ds_id):
    asked: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        asked.append(request.url.params["dataset"])
        assert (request.url.host, request.url.path) == (
            "datasets-server.huggingface.co",
            "/parquet",
        )
        assert list(request.url.params) == ["dataset"]  # nothing smuggled in beside it
        return httpx.Response(200, json={"parquet_files": []})

    assert _parquet_files(handler, ds_id) == []
    assert asked == [ds_id]
