"""Edge inputs to the router's search path that once gave a wrong page.

Found by a correctness review of ``router.py`` (2026-12-15). Each test pairs the bad input
with the valid one beside it, so a fix that refuses or reorders too much fails here too.
"""

from __future__ import annotations

import types
from unittest.mock import AsyncMock

import httpx
import pytest

from data_aggregator_mcp import router
from data_aggregator_mcp.errors import ValidationError
from data_aggregator_mcp.models import DataResource, Link


def _adapter(recs: list[DataResource], seen: list[str] | None = None):
    async def search(client, q, *, size=10, offset=0):
        if seen is not None:
            seen.append(q)
        return len(recs), recs[offset : offset + size]

    return types.SimpleNamespace(search=search, PREFIXES=frozenset())


def _rec(src: str, i: int, **kw) -> DataResource:
    return DataResource(id=f"{src}:{i}", source=src, kind="dataset", title=f"{src} {i}", **kw)


# --- multi-query: the original query is variant 0, even blank -------------------------


@pytest.mark.parametrize("query", ["", "  ", "orig"])
async def test_the_original_query_is_variant_0_even_when_blank(monkeypatch, query) -> None:
    """``_dedup_ci`` dropped a blank original, so the LLM's first variant became variant 0
    of the plain list while variant 0 of the expanded list stayed the original: keyword-only
    sources searched "alpha" where the others searched the blank query, "alpha" reached no
    boolean source at all, and the echo listed variants that were not the ones searched."""
    monkeypatch.delenv("EMBEDDING_API_BASE", raising=False)
    monkeypatch.setattr(
        router.query_understanding_mod, "expand", AsyncMock(return_value=(["alpha", "beta"], None))
    )
    seen: dict[str, list[str]] = {"zenodo": [], "huggingface": []}
    monkeypatch.setattr(router, "_ADAPTERS", {n: _adapter([_rec(n, 0)], seen[n]) for n in seen})
    async with httpx.AsyncClient() as client:
        page = await router.search_page(client, query=query, multi_query=True)
    # huggingface is keyword-only (sent the plain variant), zenodo is not: with no facet
    # the two strings are the same, so both sources searched the same three variants.
    assert seen == {"zenodo": [query, "alpha", "beta"], "huggingface": [query, "alpha", "beta"]}
    assert page.query_expansion is not None
    assert page.query_expansion.variants == [query, "alpha", "beta"]


def test_dedup_ci_keeps_the_first_query_and_drops_blank_and_repeated_variants() -> None:
    assert router._dedup_ci(["", "a", " ", "A ", "b"]) == ["", "a", "b"]
    assert router._dedup_ci(["Q", "q", "r", "R"]) == ["Q", "r"]


# --- size: a page asks for at least one hit ----------------------------------------------


@pytest.mark.parametrize("size", [0, -1])
async def test_a_size_below_one_is_refused_before_any_source_is_asked(monkeypatch, size) -> None:
    """``size=-1`` emitted every record of the window (58 of two 30-record sources: the
    stop at ``len(emitted) == size`` never came), and ``size=0`` returned an empty page
    beside a ``total`` of 30, "no data" for "you asked for none". The tool schema refuses
    both; the search CLI and direct callers reached the router with them."""
    seen: list[str] = []
    monkeypatch.setattr(
        router, "_ADAPTERS", {"zenodo": _adapter([_rec("zenodo", i) for i in range(30)], seen)}
    )
    async with httpx.AsyncClient() as client:
        with pytest.raises(ValidationError) as refused:
            await router.search_page(client, query="x", size=size)
        assert str(refused.value) == (
            f"[ValidationError] size must be a positive integer; got {size!r}"
        )
        assert seen == []
        # Positive control: the smallest valid page is one hit and a cursor to the rest.
        page = await router.search_page(client, query="x", size=1)
    assert [r.id for r in page.results] == ["zenodo:0"]
    assert page.next_cursor is not None


# --- dedup vs filters: a copy the filters keep stands for its deposit -------------------

_CONCEPT = "10.5281/zenodo.100"


def _version(i: int, year: int | None) -> DataResource:
    return DataResource(
        id=f"datacite:10.5281/zenodo.{i}",
        source="datacite",
        kind="dataset",
        title=f"v{i}",
        doi=f"10.5281/zenodo.{i}",
        year=year,
        links=[Link(rel="is_version_of", target_id=_CONCEPT)],
    )


@pytest.mark.parametrize(
    ("held", "kept"),
    [
        # Two versions of one deposit: the first seen wins the tie, and was dated too early.
        (
            {"datacite": [_version(101, 2019), _version(102, 2022)]},
            "datacite:10.5281/zenodo.102",
        ),
        # The native copy wins on fetchability, and has no year to prove the bound with.
        (
            {
                "dataone": [_rec("dataone", 0, doi="10.1/a")],
                "datacite": [
                    DataResource(
                        id="datacite:10.1/a",
                        source="datacite",
                        kind="dataset",
                        title="a",
                        doi="10.1/a",
                        year=2021,
                    )
                ],
            },
            "datacite:10.1/a",
        ),
    ],
)
async def test_a_deposit_is_kept_by_a_copy_that_passes_the_filters(monkeypatch, held, kept) -> None:
    """The deposit dedup picked its copy before the filters ran, so when that copy failed a
    year bound the deposit was gone, though another fetched copy of it met the bound."""
    monkeypatch.setattr(router, "_ADAPTERS", {n: _adapter(v) for n, v in held.items()})
    async with httpx.AsyncClient() as client:
        filtered = await router.search_page(client, query="x", published_after=2021)
        unfiltered = await router.search_page(client, query="x")
    assert [r.id for r in filtered.results] == [kept]
    assert filtered.next_cursor is None
    # Positive control: unfiltered, the copies are still one hit (the usual winner).
    assert len(unfiltered.results) == 1
    assert unfiltered.results[0].id != kept


# --- branches the walk tests do not reach ------------------------------------------------


def test_within_limit_rebuilds_or_falls_back_without_a_notes_list() -> None:
    """``notes`` is optional: with None the query is still fitted, and nothing is noted."""
    groups = [router.FacetGroup(input="maize", terms=("Zea mays", "maize", "corn"))]
    full = '(x) AND ("Zea mays" OR maize OR corn)'
    # Fits as is: unchanged.
    assert router._within_limit("s", full, "x", groups, 3, None) == full
    # One OR too many: shortened, the typed name first.
    shortened = router._within_limit("s", full, "x", groups, 2, None)
    assert shortened == '(x) AND ("maize" OR "Zea mays")'
    # Not even one name fits beside the AND: the plain query.
    assert router._within_limit("s", full, "x", groups, 0, None) == "x"
    # Positive control: given a list, each change is described in it.
    notes: list[str] = []
    router._within_limit("s", full, "x", groups, 2, notes)
    router._within_limit("s", full, "x", groups, 0, notes)
    assert notes == [
        "s accepts at most 2 AND/OR/NOT operators, so it was searched with a shorter "
        "expansion that left out 'corn'",
        "s accepts at most 0 AND/OR/NOT operators, too few for one name per facet, so it "
        "was searched with the plain query",
    ]


async def test_understand_without_a_keyword_core_searches_the_query_as_written(
    monkeypatch,
) -> None:
    """A rewrite that only found a year keeps the caller's query and applies the year."""
    from data_aggregator_mcp.query_understanding import ParsedRewrite

    monkeypatch.setattr(
        router.query_understanding_mod,
        "rewrite",
        AsyncMock(return_value=(ParsedRewrite(year_min=2020, confidence=0.5), None)),
    )
    seen: list[str] = []
    recs = [_rec("zenodo", 0, year=2019), _rec("zenodo", 1, year=2021)]
    monkeypatch.setattr(router, "_ADAPTERS", {"zenodo": _adapter(recs, seen)})
    async with httpx.AsyncClient() as client:
        page = await router.search_page(client, query="snow leopard", understand=True)
    assert seen == ["snow leopard"]
    assert page.query == "snow leopard"
    assert [r.id for r in page.results] == ["zenodo:1"]
    qu = page.query_understanding
    assert qu is not None
    assert (qu.input, qu.keyword_core, qu.extracted, qu.applied, qu.overridden) == (
        "snow leopard",
        None,
        {"year_min": 2020},
        {"year_min": 2020},
        [],
    )
