"""Property-based tests of the Kaggle adapter's invariants (Hypothesis).

Deterministic (``derandomize=True``, no example database) and offline: every call goes
through ``httpx.MockTransport``. The invariants are the module's own contract:

* search reads the one Kaggle page its offset falls in, returns a contiguous run of that
  page, and reports a total that is a lower bound and grows past a full page only;
* walking the offsets a search returns visits every dataset exactly once;
* resolve either refuses an id as malformed without sending anything, or asks for the
  dataset at exactly the path its ref names (no dot segment rewrites it);
* a licence name is read the same with or without space around it, and is ``None`` only
  when blank or "Unknown";
* a dataset the shape check passes is read without error, its year the least year any
  version's date gives, whatever the version order;
* any JSON answer to a search is read or reported as Kaggle failing, never a bare error.
"""

from __future__ import annotations

import asyncio
import copy
import json
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import Any
from unittest import mock
from urllib.parse import parse_qs

import httpx
import pytest
from hypothesis import HealthCheck, example, given, settings
from hypothesis import strategies as st

from data_aggregator_mcp import _http, kaggle
from data_aggregator_mcp.errors import NotFoundError, UpstreamUnavailableError
from data_aggregator_mcp.models import year_from

_FIX = Path(__file__).parent / "fixtures"
_ROW = json.loads((_FIX / "kaggle_search_varroa_p2.json").read_text())[0]
_VIEW = json.loads((_FIX / "kaggle_view_bee_hyperspectral.json").read_text())
_VIEW_PATH = "/api/v1/datasets/view/"

_FAST = settings(
    max_examples=150,
    derandomize=True,
    database=None,
    deadline=None,
    suppress_health_check=[HealthCheck.function_scoped_fixture, HealthCheck.too_slow],
)


async def _no_sleep(*_a: object, **_k: object) -> None:
    return None


@contextmanager
def _client(
    answer: Callable[[httpx.Request], httpx.Response],
) -> Iterator[tuple[httpx.AsyncClient, list[httpx.Request]]]:
    """A client whose every request is recorded and answered by ``answer``; retry
    backoff and the per-host pacing off (a walk sends up to 66 requests an example)."""
    sent: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        sent.append(request)
        return answer(request)

    with (
        mock.patch.object(_http.asyncio, "sleep", _no_sleep),
        mock.patch.object(_http._ratelimit, "acquire", _no_sleep),
    ):
        yield httpx.AsyncClient(transport=httpx.MockTransport(handler)), sent


def _rows(n: int) -> list[dict]:
    out = []
    for i in range(n):
        row = copy.deepcopy(_ROW)
        row["ref"] = f"owner/dataset-{i}"
        out.append(row)
    return out


def _paged(rows: list[dict]) -> Callable[[httpx.Request], httpx.Response]:
    """datasets/list over ``rows``, 20 a page, as Kaggle pages them."""

    def answer(request: httpx.Request) -> httpx.Response:
        page = int(parse_qs(request.url.query.decode())["page"][0])
        start = (page - 1) * kaggle.PAGE
        return httpx.Response(200, json=rows[max(start, 0) : max(start, 0) + kaggle.PAGE])

    return answer


# --- search ---------------------------------------------------------------------------


@_FAST
@given(
    n=st.integers(0, kaggle.PAGE),
    offset=st.integers(0, 5 * kaggle.PAGE),
    size=st.integers(1, 50),
)
def test_search_reads_the_page_its_offset_falls_in(n: int, offset: int, size: int) -> None:
    page_no = offset // kaggle.PAGE + 1
    page = _rows(n)

    def answer(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json=page)

    async def go() -> tuple[int, list, list[httpx.Request]]:
        with _client(answer) as (c, sent):
            async with c:
                total, got = await kaggle.search(c, "bee varroa", size=size, offset=offset)
        return total, got, sent

    total, got, sent = asyncio.run(go())
    assert len(sent) == 1
    params = parse_qs(sent[0].url.query.decode())
    assert params == {"search": ["bee varroa"], "page": [str(page_no)]}
    # A contiguous run of this page from the offset's place in it, at most size and 20.
    at = offset % kaggle.PAGE
    assert [r.id for r in got] == [f"kaggle:{d['ref']}" for d in page[at:]][: min(size, 20)]
    # The total counts every row up to this page's end; it says "more" only when full.
    seen = offset - at + n
    assert total == (seen + 1 if n == kaggle.PAGE else seen)
    if got:
        assert total >= offset + len(got)


@_FAST
@given(n=st.integers(0, 3 * kaggle.PAGE + 5), size=st.integers(1, 30))
@example(n=kaggle.PAGE, size=kaggle.PAGE)  # a full last page: the next one is empty
@example(n=2 * kaggle.PAGE, size=7)
def test_walking_the_offsets_visits_every_dataset_once(n: int, size: int) -> None:
    rows = _rows(n)

    async def walk() -> tuple[list[str], int]:
        seen: list[str] = []
        offset = 0
        with _client(_paged(rows)) as (c, sent):
            async with c:
                while True:
                    total, got = await kaggle.search(c, "bee", size=size, offset=offset)
                    seen += [r.id for r in got]
                    offset += len(got)
                    if not got or offset >= total:
                        break
        return seen, len(sent)

    seen, requests = asyncio.run(walk())
    assert seen == [f"kaggle:{d['ref']}" for d in rows]
    # One request per window, and the walk ends: no more than one per row, plus the
    # empty page that may close it.
    assert requests <= n + 1


# JSON values only: a body holding inf or nan cannot be sent, so it tests nothing here.
_FINITE = st.floats(allow_nan=False, allow_infinity=False)
_JSON = st.recursive(
    st.none() | st.booleans() | st.integers() | _FINITE | st.text(max_size=8),
    lambda inner: (
        st.lists(inner, max_size=3) | st.dictionaries(st.text(max_size=8), inner, max_size=3)
    ),
    max_leaves=8,
)


@_FAST
@given(body=_JSON | st.lists(_JSON, max_size=3))
@example(body=[_ROW])
def test_any_search_answer_is_read_or_reported_as_kaggle_failing(body: Any) -> None:
    def answer(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json=body)

    async def go() -> list:
        with _client(answer) as (c, _sent):
            async with c:
                return (await kaggle.search(c, "bee"))[1]

    try:
        got = asyncio.run(go())
    except UpstreamUnavailableError as e:
        assert "Kaggle search" in str(e)
        assert not (isinstance(body, list) and all(kaggle._is_dataset(d) for d in body))
    else:
        assert isinstance(body, list) and all(kaggle._is_dataset(d) for d in body)
        assert [r.id for r in got] == [f"kaggle:{d['ref']}" for d in body][:10]


# --- resolve --------------------------------------------------------------------------

_REF_CHARS = "abZ09-_./"


@_FAST
@given(
    ref=st.text(alphabet=_REF_CHARS, max_size=10)
    | st.builds("{}/{}".format, st.text(_REF_CHARS, max_size=5), st.text(_REF_CHARS, max_size=5))
    | st.text(max_size=10)
)
@example(ref="masuel/..")
@example(ref="masuel/.")
@example(ref="masuel/...")
@example(ref="masuel/v1.2")
@example(ref="masuel/bee-hyperspectral-dataset")
def test_resolve_asks_for_the_dataset_at_the_path_its_ref_names(ref: str) -> None:
    """Either refused as malformed with nothing sent, or one request whose path is the
    ref as written. The answer echoes the ref, so a request that was sent resolves."""

    def answer(request: httpx.Request) -> httpx.Response:
        body = copy.deepcopy(_VIEW)
        body["ref"] = request.url.path.removeprefix(_VIEW_PATH)
        return httpx.Response(200, json=body)

    async def go() -> tuple[Any, list[httpx.Request]]:
        with _client(answer) as (c, sent):
            async with c:
                try:
                    return await kaggle.resolve(c, f"kaggle:{ref}"), sent
                except NotFoundError as e:
                    return e, sent

    got, sent = asyncio.run(go())
    if isinstance(got, NotFoundError):
        assert "malformed Kaggle dataset id" in str(got)
        assert sent == []
    else:
        assert [r.url.path for r in sent] == [_VIEW_PATH + ref]
        assert got.id == f"kaggle:{ref}"
        assert got.links[0].target_id == f"https://www.kaggle.com/datasets/{ref}"


# --- licence --------------------------------------------------------------------------

_NAMES = st.sampled_from(
    [
        *kaggle._LICENSES,
        "Unknown",
        "MIT",
        "Apache 2.0",
        "CC BY-SA 4.0",
        "Attribution 4.0 International (CC BY 4.0)",
        "Attribution 3.0 IGO (CC BY 3.0 IGO)",
        "Other (specified in description)",
        "Database: Open Database, Contents: Database Contents",
    ]
)
_PAD = st.text(alphabet=" \t\n\r", max_size=3)


@_FAST
@given(name=_NAMES | st.text(max_size=40), left=_PAD, right=_PAD)
def test_a_licence_name_is_read_the_same_with_space_around_it(
    name: str, left: str, right: str
) -> None:
    got = kaggle._license(name)
    assert kaggle._license(left + name + right) == got
    if name.strip() in ("", "Unknown"):
        assert got is None
    else:
        # Nothing else is "no licence", and what is reported carries no padding.
        assert got and got == got.strip()
    for kaggle_name, spdx in kaggle._LICENSES.items():
        assert kaggle._license(left + kaggle_name + right) == spdx


def test_no_licence_is_none() -> None:
    assert kaggle._license(None) is None
    assert kaggle._license("MIT") == "MIT"  # positive control


# --- a dataset -------------------------------------------------------------------------

# Dates with no leading year include ones that sort before the digits (" ", "-",
# "/Date(...)/"): the least of those strings was once taken as the first version's date.
_DATES = (
    st.dates().map(lambda d: f"{d.isoformat()}T00:00:00Z")
    | st.sampled_from(["", " ", "-", "/Date(1552318763673)/", "n/a"])
    | st.text(max_size=8)
    | st.none()
)
_DATED = {
    "ref": "masuel/bee-hyperspectral-dataset",
    "title": "Bee",
    "versions": [{"creationDate": "2019-03-11T16:19:23Z"}, {"creationDate": " "}],
}
_TEXT = st.none() | st.text(max_size=12)
_COUNT = st.none() | st.integers(min_value=0, max_value=10**9)


def _maybe_wrong(good: st.SearchStrategy[Any]) -> st.SearchStrategy[Any]:
    """Mostly the type ``_normalize`` reads; sometimes another."""
    return good | st.sampled_from([7, "7", True, [], {}, 1.5])


_DATASET = st.fixed_dictionaries(
    {
        "ref": st.sampled_from(["masuel/bee-hyperspectral-dataset", "a/b.c", "no-slash", 7]),
        "title": _maybe_wrong(st.text(max_size=12)),
    },
    optional={
        **{
            k: _maybe_wrong(_TEXT)
            for k in (
                "subtitle",
                "description",
                "licenseName",
                "lastUpdated",
                "creatorName",
                "ownerName",
            )
        },  # fmt: skip
        **{k: _maybe_wrong(_COUNT) for k in ("downloadCount", "viewCount", "voteCount")},
        "tags": _maybe_wrong(
            st.none() | st.lists(st.fixed_dictionaries({}, optional={"name": _TEXT}), max_size=3)
        ),
        "versions": _maybe_wrong(
            st.none()
            | st.lists(st.fixed_dictionaries({}, optional={"creationDate": _DATES}), max_size=4)
        ),
    },
)


@_FAST
@given(d=_DATASET, rotate=st.integers(0, 3))
@example(d=_DATED, rotate=0)
@example(d=_DATED, rotate=1)
def test_a_dataset_the_shape_check_passes_is_read_whatever_its_versions_order(
    d: dict, rotate: int
) -> None:
    if not kaggle._is_dataset(d):
        return
    r = kaggle._normalize(d)
    assert r.id == f"kaggle:{d['ref']}" and r.title == d["title"] and r.source == "kaggle"
    years = [
        y for v in d.get("versions") or [] if (y := year_from(v.get("creationDate"))) is not None
    ]
    assert r.year == (min(years) if years else None)
    assert r.subjects == [t["name"] for t in d.get("tags") or [] if t.get("name")]
    counts = [d.get(k) for k in ("viewCount", "downloadCount", "voteCount")]
    assert (r.metrics is None) == all(c is None for c in counts)
    if versions := d.get("versions"):
        k = rotate % len(versions)
        for order in (versions[k:] + versions[:k], versions[::-1]):
            assert kaggle._normalize({**d, "versions": order}).year == r.year


def test_the_dataset_strategy_reaches_both_sides_of_the_shape_check() -> None:
    """Control on the generator above: it must produce datasets the check passes and
    ones it refuses, or the property reads nothing."""
    passed = refused = 0

    @_FAST
    @given(d=_DATASET)
    def count(d: dict) -> None:
        nonlocal passed, refused
        if kaggle._is_dataset(d):
            passed += 1
        else:
            refused += 1

    count()
    assert passed >= 10 and refused >= 10, (passed, refused)


@pytest.mark.parametrize("bad", [None, [], "x", 7, {"ref": "a/b"}])
def test_the_shape_check_refuses_what_is_not_a_dataset(bad: Any) -> None:
    assert not kaggle._is_dataset(bad)
    assert kaggle._is_dataset(_VIEW)  # positive control
