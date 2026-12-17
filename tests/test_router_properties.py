"""Property-based tests of the router's invariants.

The paging tests walk hand-built upstreams; here Hypothesis builds them. The walk property
is the one a caller relies on: paged to the end, a search returns no record twice, only
records that pass its filters, and every deposit that has a copy passing them, whatever
the page size, the filters, the ranking, and however copies of a deposit disagree.

Deterministic (``derandomize=True``, no example database), so a red run is reproducible.
"""

from __future__ import annotations

import asyncio
import types
from collections import Counter
from unittest import mock

import httpx
from hypothesis import HealthCheck, given, settings
from hypothesis import strategies as st

from data_aggregator_mcp import router
from data_aggregator_mcp.models import DataResource
from tests._bounded import within

_SETTINGS = settings(
    max_examples=200,
    derandomize=True,
    database=None,
    deadline=None,
    suppress_health_check=[HealthCheck.function_scoped_fixture, HealthCheck.too_slow],
)

# Sources in dedup-precedence classes: native (zenodo, dataone) beats DataCite.
_NAMES = ("zenodo", "datacite", "dataone")
_DOIS = (None, None, "10.1/a", "10.1/b", "10.1/c")
_YEARS = (None, 2019, 2020, 2021)
_KINDS = ("dataset", "publication")


@st.composite
def _worlds(draw: st.DrawFn) -> dict:
    """Upstreams holding up to 8 records each; copies of one DOI may differ in year and kind."""
    held: dict[str, list[DataResource]] = {}
    for name in _NAMES[: draw(st.integers(1, len(_NAMES)))]:
        rows = draw(
            st.lists(
                st.tuples(st.sampled_from(_DOIS), st.sampled_from(_YEARS), st.sampled_from(_KINDS)),
                max_size=8,
            )
        )
        held[name] = [
            DataResource(
                id=f"{name}:{i}",
                source=name,
                kind=kind,
                title=f"t {name} {i}",
                doi=doi,
                year=year,
            )
            for i, (doi, year, kind) in enumerate(rows)
        ]
    return {
        "held": held,
        # An upstream that reports more than it serves must not make the cursor endless.
        "overcount": draw(st.sampled_from([0, 0, 3])),
        "size": draw(st.integers(1, 5)),
        "published_after": draw(st.sampled_from([None, 2020])),
        "published_before": draw(st.sampled_from([None, 2020])),
        "kind": draw(st.sampled_from([None, "dataset"])),
        "rank": draw(st.sampled_from(["relevance", "semantic"])),
    }


def _adapter(recs: list[DataResource], overcount: int):
    async def search(client, q, *, size=10, offset=0):
        return len(recs) + overcount, recs[offset : offset + size]

    return types.SimpleNamespace(search=search, PREFIXES=frozenset())


async def _walk(w: dict) -> list[list[str]]:
    pages: list[list[str]] = []
    async with httpx.AsyncClient() as client:
        page = await router.search_page(
            client,
            query="t",
            size=w["size"],
            published_after=w["published_after"],
            published_before=w["published_before"],
            kind=w["kind"],
            rank=w["rank"],
        )
        pages.append([r.id for r in page.results])
        while page.next_cursor and len(pages) < 100:
            page = await router.search_page(client, cursor=page.next_cursor)
            pages.append([r.id for r in page.results])
    assert page.next_cursor is None, "the cursor never ended"
    return pages


def _passes(r: DataResource, w: dict) -> bool:
    pa, pb = w["published_after"], w["published_before"]
    if w["kind"] is not None and r.kind != w["kind"]:
        return False
    if pa is None and pb is None:
        return True
    return r.year is not None and (pa is None or r.year >= pa) and (pb is None or r.year <= pb)


@_SETTINGS
@given(_worlds())
def test_a_walk_returns_each_passing_deposit_and_nothing_twice(w: dict) -> None:
    adapters = {n: _adapter(v, w["overcount"]) for n, v in w["held"].items()}
    with mock.patch.object(router, "_ADAPTERS", adapters), within(10, "a cursor walk"):
        pages = asyncio.run(_walk(w))
    ids = [i for p in pages for i in p]
    records = {r.id: r for v in w["held"].values() for r in v}

    assert all(len(p) <= w["size"] for p in pages)
    assert {i: n for i, n in Counter(ids).items() if n > 1} == {}
    assert [i for i in ids if not _passes(records[i], w)] == []
    emitted_dois = {records[i].doi for i in ids}
    missing = [
        r.id
        for r in records.values()
        if _passes(r, w) and (r.id not in ids if r.doi is None else r.doi not in emitted_dois)
    ]
    assert missing == []


# --- pure helpers -----------------------------------------------------------------------

_query_text = st.text(alphabet=st.sampled_from("aAbB ẞß\t"), max_size=4)


@_SETTINGS
@given(st.lists(_query_text, min_size=1, max_size=6))
def test_dedup_ci_keeps_the_original_and_one_of_each_other_query(queries: list[str]) -> None:
    out = router._dedup_ci(queries)
    keys = [q.strip().casefold() for q in out]
    assert out[0] == queries[0]
    assert all(keys[1:]) and len(set(keys)) == len(keys)
    # Order-preserving subsequence of the input.
    it = iter(queries)
    assert all(any(q == x for x in it) for q in out)
    # Nothing non-blank is lost: every input's key is some output's key.
    assert {k for q in queries if (k := q.strip().casefold())} <= set(keys)


_DOI_TAIL = st.text(alphabet=st.sampled_from("0123456789./abcXYZ:-"), max_size=12)
_SCHEMES = (
    "doi:",
    "DOI:",
    "info:doi/",
    "https://doi.org/",
    "http://dx.doi.org/",
    "HTTPS://DOI.ORG/",
)


@_SETTINGS
@given(st.sampled_from(_SCHEMES), _DOI_TAIL)
def test_a_doi_scheme_is_stripped_once_and_only_before_a_doi(scheme: str, tail: str) -> None:
    doi = "10." + tail
    assert router._strip_doi_scheme(scheme + doi) == doi
    # Idempotent: a stripped DOI is left alone, and so is a scheme not followed by "10.".
    assert router._strip_doi_scheme(doi) == doi
    assert router._strip_doi_scheme(scheme + "x" + tail) == scheme + "x" + tail


@_SETTINGS
@given(
    st.sampled_from(_YEARS),
    st.sampled_from(_KINDS),
    st.sampled_from((None, 2019, 2020, 2022)),
    st.sampled_from((None, 2019, 2020, 2022)),
    st.sampled_from((None, *_KINDS)),
)
def test_passes_filters_is_the_documented_predicate(year, kind, pa, pb, want) -> None:
    r = DataResource(id="z:1", source="zenodo", kind=kind, title="t", year=year)
    w = {"published_after": pa, "published_before": pb, "kind": want}
    assert router._passes_filters(r, w) is _passes(r, w)


_KEY = st.text(alphabet=st.sampled_from("ab/:0"), min_size=1, max_size=6)


@_SETTINGS
@given(st.dictionaries(_KEY, st.integers(0, 9), max_size=4), _KEY)
def test_stored_offset_is_the_streams_own_else_its_sources_else_0(offsets, key) -> None:
    expected = offsets.get(key, offsets.get(key.partition("/")[0], 0))
    assert router._stored_offset(offsets, key) == expected


@_SETTINGS
@given(st.integers(0, 3), _KEY)
def test_a_composite_key_splits_back_at_its_first_colon(vi: int, name: str) -> None:
    head, _, tail = router._comp_key(vi, name).partition(":")
    assert (int(head), tail) == (vi, name)
