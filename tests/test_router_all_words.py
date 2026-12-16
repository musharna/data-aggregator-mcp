"""A source that needs every query word, and matched nothing, is named in errors.

Head-to-head round 2 (2026-10-05): NCBI omics and OmicsDI AND every word, so a long query
came back from them empty with nothing in errors{}, and the agent read the 0 as "no such
data". GEO: "tardigrade" 221, "tun" 464, "tardigrade dehydration tun" 0.
"""

from __future__ import annotations

import os
import types
from unittest.mock import AsyncMock

import httpx
import pytest

from data_aggregator_mcp import router
from data_aggregator_mcp.models import DataResource

LIVE = os.environ.get("DATA_AGGREGATOR_MCP_LIVE") == "1"


def _hit(src: str, i: int = 0) -> DataResource:
    return DataResource(id=f"{src}:{i}", source=src, kind="dataset", title=f"{src} {i}")


def _adapter(n: int, *, every_word: bool, fail: bool = False):
    async def search(client, q, *, size=10, offset=0):
        if fail:
            raise RuntimeError("upstream down")
        return n, [_hit("x", i) for i in range(offset, min(n, offset + size))]

    return types.SimpleNamespace(
        search=search, PREFIXES=frozenset(), REQUIRES_EVERY_WORD=every_word
    )


def _composite(counts: dict[str, int]):
    async def search_subsource(client, sub, q, *, size=10, offset=0):
        return counts[sub], [_hit(sub, i) for i in range(counts[sub])][offset : offset + size]

    return types.SimpleNamespace(
        SUBSOURCES=tuple(counts),
        search_subsource=search_subsource,
        PREFIXES=frozenset(),
        REQUIRES_EVERY_WORD=True,
    )


async def _errors(monkeypatch, adapters, query="tardigrade dehydration tun", **kw) -> dict:
    monkeypatch.setattr(router, "_ADAPTERS", adapters)
    async with httpx.AsyncClient() as client:
        page = await router.search_page(client, query=query, sources=list(adapters), **kw)
    return page.errors


async def test_an_empty_every_word_source_is_named_and_others_are_not(monkeypatch) -> None:
    errors = await _errors(
        monkeypatch,
        {
            "omicsdi": _adapter(0, every_word=True),
            "zenodo": _adapter(0, every_word=False),  # empty, but matches any word
            "gbif": _adapter(3, every_word=False),
        },
    )
    assert errors["all_words"] == (
        "omicsdi matched nothing: it returns only records holding every word of the query, "
        "so a search with fewer words may find some"
    )


async def test_no_note_when_the_every_word_source_found_something(monkeypatch) -> None:
    """Positive control: same query and sources, but the every-word source has hits."""
    errors = await _errors(
        monkeypatch,
        {"omicsdi": _adapter(2, every_word=True), "zenodo": _adapter(0, every_word=False)},
    )
    assert "all_words" not in errors


async def test_no_note_for_a_one_word_query(monkeypatch) -> None:
    errors = await _errors(monkeypatch, {"omicsdi": _adapter(0, every_word=True)}, query="tun")
    assert "all_words" not in errors
    # positive control: two words are the fewest that can be cut to one
    errors = await _errors(
        monkeypatch, {"omicsdi": _adapter(0, every_word=True)}, query="tardigrade tun"
    )
    assert errors["all_words"].startswith("omicsdi matched nothing: it returns ")


@pytest.mark.parametrize("query", [None, "", "tun"])
def test_no_note_without_two_words_even_with_no_query(query: str | None) -> None:
    """``query`` may be None (its type says so; ``search_page`` always passes a string),
    and no test passed it, so a mutant reading ``None.split()`` survived (#88:
    ``_all_words_note`` mutant 3)."""
    assert router._all_words_note(["omics"], query, []) is None
    # Positive control: two words, with the same empty source, give the whole note.
    assert router._all_words_note(["omics"], "tardigrade tun", []) == (
        "omics matched nothing: it returns only records holding every word of the query, "
        "so a search with fewer words may find some"
    )


async def test_a_failed_stream_is_an_error_not_an_empty_match(monkeypatch) -> None:
    errors = await _errors(
        monkeypatch,
        {
            "omicsdi": _adapter(0, every_word=True, fail=True),
            "omics": _composite({"geo": 0, "sra": 4}),
        },
    )
    assert errors["omicsdi"] == "RuntimeError: upstream down"
    # each NCBI db is its own stream: only the empty one is named
    assert errors["all_words"].startswith("omics/geo matched nothing: it returns ")


async def test_a_source_one_of_whose_streams_failed_is_not_called_empty(monkeypatch) -> None:
    """GEO's query as written failed and its plurals stream answered 0, and the note
    said GEO matched nothing (live, 2026-10-17): the records it would have sent are
    unknown, not absent."""
    sent: list[str] = []

    def plural_split(*, main_fails: bool):
        async def search_subsource(client, sub, q, *, size=10, offset=0):
            sent.append(q)
            if main_fails and " NOT " not in q:
                raise RuntimeError("upstream down")
            return 0, []

        return types.SimpleNamespace(
            SUBSOURCES=("geo",),
            search_subsource=search_subsource,
            PREFIXES=frozenset(),
            REQUIRES_EVERY_WORD=True,
            PLURAL_STREAM=True,
        )

    errors = await _errors(monkeypatch, {"omics": plural_split(main_fails=True)})
    assert len(sent) == 2 and any(" NOT " in q for q in sent), sent  # both streams ran
    assert errors["omics/geo"] == "RuntimeError: upstream down"
    assert "all_words" not in errors
    # Positive control: both streams answered with nothing, so GEO is named.
    errors = await _errors(monkeypatch, {"omics": plural_split(main_fails=False)})
    assert errors["all_words"].startswith("omics/geo matched nothing: it returns ")


async def test_several_empty_sources_are_named_together(monkeypatch) -> None:
    errors = await _errors(
        monkeypatch,
        {"omicsdi": _adapter(0, every_word=True), "omics": _composite({"geo": 0, "sra": 0})},
    )
    assert errors["all_words"].startswith("omicsdi, omics/geo, omics/sra matched nothing: they ")
    errors = await _errors(monkeypatch, {"omics": _composite({"geo": 0, "sra": 0})})
    assert errors["all_words"].startswith("omics/geo, omics/sra matched nothing: they return ")


async def test_multi_query_names_a_source_only_if_every_variant_was_empty(monkeypatch) -> None:
    calls: list[str] = []

    async def search(client, q, *, size=10, offset=0):
        calls.append(q)
        n = 2 if q == "tardigrade" else 0
        return n, [_hit("omicsdi", i) for i in range(n)]

    every_word = types.SimpleNamespace(
        search=search, PREFIXES=frozenset(), REQUIRES_EVERY_WORD=True
    )
    monkeypatch.setattr(
        router.query_understanding_mod, "expand", AsyncMock(return_value=(["tardigrade"], None))
    )
    errors = await _errors(monkeypatch, {"omicsdi": every_word}, multi_query=True)
    assert sorted(calls) == ["tardigrade", "tardigrade dehydration tun"]  # both variants ran
    assert "all_words" not in errors
    # and when the second variant is empty too, the source is named once
    monkeypatch.setattr(
        router.query_understanding_mod, "expand", AsyncMock(return_value=(["tardigrade tun"], None))
    )
    errors = await _errors(monkeypatch, {"omicsdi": every_word}, multi_query=True)
    assert errors["all_words"].startswith("omicsdi matched nothing: it returns ")


@pytest.mark.skipif(not LIVE, reason="set DATA_AGGREGATOR_MCP_LIVE=1 to run")
async def test_live_an_over_long_geo_query_says_why_it_is_empty() -> None:
    async with httpx.AsyncClient(timeout=60) as client:
        long = await router.search_page(
            client, query="tardigrade dehydration tun", sources=["omics"]
        )
        short = await router.search_page(client, query="tardigrade", sources=["omics"])
    assert "omics/geo" in long.errors["all_words"]
    # positive control: one word of the same query finds GEO records
    assert any(r.id.startswith("geo:") for r in short.results)
    assert "all_words" not in short.errors


async def test_cellxgene_is_named_when_every_word_empties_it(monkeypatch) -> None:
    """Round 3 (2026-10-11): CELLxGENE filters on every word too, but did not say so, so
    "tendon scRNA-seq" came back 0 from the one single-cell archive with nothing in errors."""
    from data_aggregator_mcp import cellxgene

    async def collections(client):
        return [
            {"collection_id": "af893e86-8e9f-41f1-a474-ef05359b1fb7", "name": "Hamstring tendon"}
        ]

    monkeypatch.setattr(cellxgene, "_collections", collections)
    errors = await _errors(monkeypatch, {"cellxgene": cellxgene}, query="kidney scRNA-seq")
    assert errors["all_words"].startswith("cellxgene matched nothing: it returns ")
    # The collection holds "tendon", so it is shown as holding only some of the words.
    errors = await _errors(monkeypatch, {"cellxgene": cellxgene}, query="tendon scRNA-seq")
    assert errors["all_words"].startswith("cellxgene held no record with every word")
    # positive control: the same source, a query the record holds every word of
    errors = await _errors(monkeypatch, {"cellxgene": cellxgene}, query="hamstring tendon")
    assert "all_words" not in errors
