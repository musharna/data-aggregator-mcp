"""Router behaviour the nightly mutation run showed no test observed (#88).

Each test pins something a caller relies on and a surviving mutant could change
without any test failing: the settings a cursor carries past page 2, the defaults an
old cursor continues with, the client every upstream call is made with, the
understand echo, the paging accounting, and the exact text of every rejection and
advisory note.
"""

from __future__ import annotations

import json
import logging
from collections import Counter
from unittest.mock import AsyncMock

import httpx
import pytest

from data_aggregator_mcp import (
    _cursor,
    anatomy,
    assay,
    chemistry,
    embeddings,
    mesh,
    router,
    taxonomy,
)
from data_aggregator_mcp.errors import UpstreamUnavailableError, ValidationError
from data_aggregator_mcp.models import (
    SEARCH_LIST_LIMITS,
    DataResource,
    Link,
    QueryUnderstanding,
    Taxon,
    compact,
    dense,
)
from data_aggregator_mcp.query_understanding import ParsedRewrite
from tests._title_split import title_half, whole
from tests.test_query_plurals import _ncbi
from tests.test_router_operator_limit import _NOTE, _SKIN, _serve_literature
from tests.test_search_page_budget import _adapter

_FACETS = {
    "organism": "Zea mays",
    "disease": "breast cancer",
    "tissue": "liver",
    "chemical": "caffeine",
    "assay": "ChIP-seq",
}
# The OR-group each facet ANDs onto the query when its lookup resolves.
_GROUPS = (
    '("Zea mays" OR "maize")',
    '("Breast Neoplasms" OR "Breast Cancer")',
    '("liver" OR "iecur")',
    '("caffeine" OR "theine")',
    '("ChIP-seq" OR "ChIP-exo")',
)
_PLANT = taxonomy.TaxonInfo(
    taxid=4577, canonical_name="Zea mays", synonyms=("maize",), is_plant=True
)


def _client() -> httpx.AsyncClient:
    """A client that can reach nothing: an upstream a test forgot to fake fails loudly."""
    return httpx.AsyncClient(transport=httpx.MockTransport(lambda request: httpx.Response(599)))


def _resolve_every_facet(monkeypatch) -> None:
    monkeypatch.setattr(taxonomy, "resolve_taxon", AsyncMock(return_value=_PLANT))
    monkeypatch.setattr(
        mesh,
        "resolve_mesh",
        AsyncMock(
            return_value=mesh.MeshInfo(
                ui="D001943", canonical="Breast Neoplasms", synonyms=("Breast Cancer",)
            )
        ),
    )
    monkeypatch.setattr(
        anatomy,
        "resolve_uberon",
        AsyncMock(
            return_value=anatomy.UberonInfo(
                uberon_id="UBERON:0002107", canonical="liver", synonyms=("iecur",)
            )
        ),
    )
    monkeypatch.setattr(
        chemistry,
        "resolve_chebi",
        AsyncMock(
            return_value=chemistry.ChebiInfo(
                chebi_id="CHEBI:27732", canonical="caffeine", synonyms=("theine",)
            )
        ),
    )
    monkeypatch.setattr(
        assay,
        "resolve_edam",
        AsyncMock(
            return_value=assay.EdamInfo(
                edam_id="EDAM:topic_3169", canonical="ChIP-seq", synonyms=("ChIP-exo",)
            )
        ),
    )


def _rec(id_: str, **kw) -> DataResource:
    kw.setdefault("source", id_.split(":", 1)[0])
    kw.setdefault("title", id_)
    return DataResource(id=id_, kind="dataset", year=2020, **kw)


class _Upstream:
    """A fake adapter ``search`` holding ``total`` records per query, ``<name>:<query>:<i>``
    unless ``make`` builds them. Records every call, so a test sees what page 2 was sent.
    ``titled`` is how many it holds for the title half of a split search (test_title_tier.py);
    0 where the records' titles do not name the query, as a real upstream would answer."""

    def __init__(self, name: str, total: int = 100, make=None, titled: int | None = None) -> None:
        self.name, self.total, self.titled, self.calls = name, total, titled, []
        self.make = make or (lambda query, i: _rec(f"{name}:{query}:{i}"))

    async def search(self, client, query, *, size, offset=0, **kw):
        self.calls.append({"client": client, "query": query, "offset": offset, **kw})
        total = self.titled if self.titled is not None and title_half(query) else self.total
        stop = min(offset + size, total)
        return total, [self.make(query, i) for i in range(offset, stop)]


def _serve(monkeypatch, name: str, **kw) -> _Upstream:
    up = _Upstream(name, **kw)
    monkeypatch.setattr(router._ADAPTERS[name], "search", up.search)
    return up


def _settings(state: dict) -> dict:
    """A cursor's settings: everything but the position it records."""
    return {k: v for k, v in state.items() if k not in ("offsets", "ahead")}


# --- the cursor carries every setting, not only to page 2 ----------------------------


async def test_every_search_setting_survives_into_the_page_after_next(monkeypatch) -> None:
    """Page 2 reads its settings back from the cursor and writes them into page 3's. A
    setting dropped on that read changed nothing on page 2 that a test looked at, and
    was gone from page 3 on."""
    _resolve_every_facet(monkeypatch)
    up = _serve(monkeypatch, "zenodo")
    anchors: list[str] = []

    async def rerank(client, query, resources):
        anchors.append(query)
        return resources, None

    monkeypatch.setattr(embeddings, "rerank", rerank)
    async with _client() as client:
        p1 = await router.search_page(
            client,
            query="rna",
            size=2,
            sources=["zenodo"],
            published_after=2000,
            kind="dataset",
            rank="semantic",
            collapse_mirrors=True,
            **_FACETS,
        )
        p2 = await router.search_page(client, cursor=p1.next_cursor)
    title_q, rest_q = up.calls[0]["query"], up.calls[1]["query"]
    expanded = whole([title_q, rest_q])
    assert all(group in expanded for group in _GROUPS)
    c1, c2 = _cursor.decode(p1.next_cursor), _cursor.decode(p2.next_cursor)
    assert _settings(c1) == {
        "q": "rna",
        "eq": expanded,
        "sources": ["zenodo"],
        **_FACETS,
        "fg": [
            ["Zea mays", ["Zea mays", "maize"]],
            ["breast cancer", ["Breast Neoplasms", "Breast Cancer"]],
            ["liver", ["liver", "iecur"]],
            ["caffeine", ["caffeine", "theine"]],
            ["ChIP-seq", ["ChIP-seq", "ChIP-exo"]],
        ],
        "filters": {"published_after": 2000, "published_before": None, "kind": "dataset"},
        "size": 2,
        "rank": "semantic",
        "collapse_mirrors": True,
        "pd": True,
        "pl": True,
        "tt": True,
        "dt": True,
        "ps": True,
        "aw": True,
    }
    assert _settings(c2) == _settings(c1)
    # Page 2 searched the same expanded query's two halves with the same pushed filters,
    # each one hit on (page 1 took one from each), and re-ranked against the raw query
    # as page 1 did.
    pushed = {"published_after": 2000, "kind": "dataset"}
    assert [(c["query"], c["offset"], c["filters"]) for c in up.calls] == [
        (title_q, 0, pushed),
        (rest_q, 0, pushed),
        (title_q, 1, pushed),
        (rest_q, 1, pushed),
    ]
    assert anchors == ["rna", "rna"]
    assert p1.unresolved == []  # all five resolved: nothing to report


async def test_every_facet_that_matched_nothing_is_reported_in_order(monkeypatch) -> None:
    for module, name in (
        (taxonomy, "resolve_taxon"),
        (mesh, "resolve_mesh"),
        (anatomy, "resolve_uberon"),
        (chemistry, "resolve_chebi"),
        (assay, "resolve_edam"),
    ):
        monkeypatch.setattr(module, name, AsyncMock(return_value=None))
    _serve(monkeypatch, "zenodo", total=0)
    async with _client() as client:
        page = await router.search_page(client, query="rna", sources=["zenodo"], **_FACETS)
    assert [(u.field, u.input) for u in page.unresolved] == list(_FACETS.items())


async def test_the_query_syntax_note_names_every_keyword_only_source_only_when_expanded(
    monkeypatch,
) -> None:
    monkeypatch.setattr(taxonomy, "resolve_taxon", AsyncMock(return_value=_PLANT))
    monkeypatch.setattr(
        router.query_understanding_mod, "expand", AsyncMock(return_value=(["alt"], None))
    )
    _only(monkeypatch, "zenodo", "dandi", "openml")
    for name in ("zenodo", "dandi", "openml"):
        _serve(monkeypatch, name, total=0)
    kw = {"query": "rna", "sources": ["zenodo", "dandi", "openml"], "multi_query": True}
    async with _client() as client:
        plain = await router.search_page(client, **kw)
        expanded = await router.search_page(client, organism="Zea mays", **kw)
    assert "query_syntax" not in plain.errors  # nothing was expanded, so nothing was withheld
    assert expanded.errors["query_syntax"].startswith(
        "dandi, openml cannot parse boolean queries, so the ontology expansion "
    )


async def test_a_multi_query_cursor_without_the_later_keys_continues_unfolded_without_pushdown(
    monkeypatch,
) -> None:
    """A multi-query cursor minted before collapse_mirrors and pd were stored."""
    monkeypatch.delenv("EMBEDDING_API_BASE", raising=False)
    _only(monkeypatch, "zenodo")
    up = _serve(monkeypatch, "zenodo")
    old = _cursor.encode(
        {
            "q": "rna",
            "variants": ["rna", "alt"],
            "sources": ["zenodo"],
            "filters": {"published_after": 2000},
            "size": 2,
            "offsets": {"0:zenodo": 2, "1:zenodo": 2},
        }
    )
    async with _client() as client:
        page = await router.search_page(client, cursor=old)
    assert sorted((c["query"], c["offset"], "filters" in c) for c in up.calls) == [
        ("alt", 2, False),
        ("rna", 2, False),
    ]
    state = _cursor.decode(page.next_cursor)
    assert (state["collapse_mirrors"], state["pd"]) == (False, False)


async def test_a_cursor_holding_only_the_required_fields_continues_with_the_defaults(
    monkeypatch,
) -> None:
    """A cursor minted before rank, collapse_mirrors, eq and pd existed holds none of them:
    it continues by relevance, unfolded, on its raw query, without filter pushdown."""
    up = _serve(monkeypatch, "zenodo")
    monkeypatch.setattr(embeddings, "rerank", AsyncMock(side_effect=AssertionError("re-ranked")))
    old = _cursor.encode(
        {
            "q": "rna",
            "size": 2,
            "offsets": {"zenodo": 2},
            "sources": ["zenodo"],
            "filters": {"published_after": 2000},
        }
    )
    async with _client() as client:
        page = await router.search_page(client, cursor=old)
    assert [(c["query"], c["offset"], "filters" in c) for c in up.calls] == [("rna", 2, False)]
    state = _cursor.decode(page.next_cursor)
    assert (state["eq"], state["rank"], state["collapse_mirrors"], state["pd"]) == (
        "rna",
        "relevance",
        False,
        False,
    )


async def test_a_fresh_search_ranks_by_relevance_and_keeps_mirrors_by_default(
    monkeypatch,
) -> None:
    _serve(monkeypatch, "zenodo")
    async with _client() as client:
        page = await router.search_page(client, query="rna", size=2, sources=["zenodo"])
    state = _cursor.decode(page.next_cursor)
    assert (state["rank"], state["collapse_mirrors"]) == ("relevance", False)


async def test_a_multi_query_cursor_carries_every_setting_to_the_page_after_next(
    monkeypatch,
) -> None:
    """The multi-query cursor's settings, read back on page 2 and written into page 3's:
    sources, both variant lists, filters, re-rank skips ("ahead"), folding, pushdown."""
    _resolve_every_facet(monkeypatch)
    monkeypatch.setattr(
        router.query_understanding_mod, "expand", AsyncMock(return_value=(["alt"], None))
    )
    # Titles that name nothing of the search, so the match tiers tie and the re-rank
    # below sees the round-robin order it reverses.
    _only(monkeypatch, "zenodo", "dandi")
    zen = _serve(monkeypatch, "zenodo", make=lambda q, i: _rec(f"zenodo:{q}:{i}", title="t"))
    # keyword-only: sent the variant before expansion
    dandi = _serve(monkeypatch, "dandi", make=lambda q, i: _rec(f"dandi:{q}:{i}", title="t"))

    async def rerank(client, query, resources):
        return list(reversed(resources)), None  # emits a window's tail first → "ahead"

    monkeypatch.setattr(embeddings, "rerank", rerank)
    async with _client() as client:
        p1 = await router.search_page(
            client,
            query="rna",
            organism="Zea mays",
            size=2,
            sources=["zenodo", "dandi"],
            published_after=2000,
            collapse_mirrors=True,
            multi_query=True,
        )
        p2 = await router.search_page(client, cursor=p1.next_cursor)
    c1, c2 = _cursor.decode(p1.next_cursor), _cursor.decode(p2.next_cursor)
    group = '("Zea mays" OR "maize")'
    assert _settings(c1) == {
        "q": "rna",
        "sources": ["zenodo", "dandi"],
        "variants": [f"(rna) AND {group}", f"(alt) AND {group}"],
        "raw_variants": ["rna", "alt"],
        "fg": [["Zea mays", ["Zea mays", "maize"]]],
        "filters": {"published_after": 2000, "published_before": None, "kind": None},
        "size": 2,
        "collapse_mirrors": True,
        "pd": True,
        "pl": True,
        "ps": True,
    }
    assert c1["ahead"]  # the reversed window left positions returned out of order
    assert _settings(c2) == _settings(c1)
    assert {r.id for r in p1.results}.isdisjoint(r.id for r in p2.results)
    assert sorted(c["query"] for c in dandi.calls) == ["alt", "alt", "rna", "rna"]
    assert {c["query"] for c in zen.calls} == set(c1["variants"])
    assert all(c["filters"] == {"published_after": 2000} for c in zen.calls)
    note = (
        "dandi cannot parse boolean queries, so the ontology expansion "
        "(organism/disease/tissue/chemical/assay) was NOT applied there: they were "
        "searched with the plain query"
    )
    assert (p1.errors["query_syntax"], p2.errors["query_syntax"]) == (note, note)


def _only(monkeypatch, *names: str) -> None:
    """Leave the router only the adapters ``names``, so a mutant that ignores ``sources``
    reaches nothing a test did not fake. Searched over every source, each page waits
    ~6.5 s on the per-host rate limits of the adapters left unfaked, and mutmut timed out
    a mutant whose first tests were slowed that much before the one that kills it ran."""
    monkeypatch.setattr(router, "_ADAPTERS", {n: router._ADAPTERS[n] for n in names})


async def test_a_multi_query_cursor_names_facet_groups_only_when_a_facet_expanded_the_query(
    monkeypatch,
) -> None:
    """A search with no facet mints a cursor with no ``fg``: page 2 reads a missing key
    and an empty list alike, so an empty one only lengthens the token every page hands
    back. Control: with a facet, the cursor holds its group."""
    monkeypatch.setattr(
        router.query_understanding_mod, "expand", AsyncMock(return_value=(["alt"], None))
    )
    monkeypatch.setattr(taxonomy, "resolve_taxon", AsyncMock(return_value=_PLANT))
    _only(monkeypatch, "zenodo")
    _serve(monkeypatch, "zenodo")
    async with _client() as client:
        bare = await router.search_page(
            client, query="rna", size=2, sources=["zenodo"], multi_query=True
        )
        faceted = await router.search_page(
            client, query="rna", size=2, sources=["zenodo"], organism="Zea mays", multi_query=True
        )
    assert _settings(_cursor.decode(bare.next_cursor)) == {
        "q": "rna",
        "sources": ["zenodo"],
        "variants": ["rna", "alt"],
        "raw_variants": ["rna", "alt"],
        "filters": {"published_after": None, "published_before": None, "kind": None},
        "size": 2,
        "collapse_mirrors": False,
        "pd": True,
        "pl": True,
        "ps": True,
    }
    assert _cursor.decode(faceted.next_cursor)["fg"] == [["Zea mays", ["Zea mays", "maize"]]]


async def test_a_single_query_cursor_names_facet_groups_only_when_a_facet_expanded_the_query(
    monkeypatch,
) -> None:
    """The single-query twin of the test above: its cursor test searched with every facet,
    so ``fg`` was there with or without its condition (#88: ``search_page`` mutant 665
    wrote ``"fg": []`` into every cursor)."""
    monkeypatch.setattr(taxonomy, "resolve_taxon", AsyncMock(return_value=_PLANT))
    _only(monkeypatch, "zenodo")
    _serve(monkeypatch, "zenodo")
    async with _client() as client:
        bare = await router.search_page(client, query="rna", size=2, sources=["zenodo"])
        faceted = await router.search_page(
            client, query="rna", size=2, sources=["zenodo"], organism="Zea mays"
        )
    assert _settings(_cursor.decode(bare.next_cursor)) == {
        "q": "rna",
        "eq": "rna",
        "sources": ["zenodo"],
        "organism": None,
        "disease": None,
        "tissue": None,
        "chemical": None,
        "assay": None,
        "filters": {"published_after": None, "published_before": None, "kind": None},
        "size": 2,
        "rank": "relevance",
        "collapse_mirrors": False,
        "pd": True,
        "pl": True,
        "tt": True,
        "dt": True,
        "ps": True,
        "aw": True,
    }
    assert _cursor.decode(faceted.next_cursor)["fg"] == [["Zea mays", ["Zea mays", "maize"]]]


# --- the multi-query first page -------------------------------------------------------


async def test_a_multi_query_first_page_folds_mirrors_and_echoes_every_expansion(
    monkeypatch,
) -> None:
    _resolve_every_facet(monkeypatch)
    monkeypatch.setattr(
        router.query_understanding_mod, "expand", AsyncMock(return_value=(["alt"], None))
    )
    same = {"title": "Mirror Set", "creators": [{"name": "Jane Smith"}]}  # title+surname+year
    mirrors = [
        _rec("zenodo:1", doi="10.5281/zenodo.1", **same),
        _rec("datacite:10.6084/m9.figshare.2", doi="10.6084/m9.figshare.2", **same),
    ]
    seen: list[str] = []

    async def search(client, query, *, size, offset=0, **kw):
        seen.append(query)
        return 2, list(mirrors) if offset == 0 else []

    _only(monkeypatch, "zenodo")
    monkeypatch.setattr(router._ADAPTERS["zenodo"], "search", search)
    async with _client() as client:
        page = await router.search_page(
            client,
            query="rna",
            sources=["zenodo"],
            collapse_mirrors=True,
            multi_query=True,
            **_FACETS,
        )
    assert [(r.id, [m.id for m in r.mirrors]) for r in page.results] == [
        ("zenodo:1", ["datacite:10.6084/m9.figshare.2"])
    ]
    # Every variant, not only variant 0, was ANDed with every facet's group.
    assert len(seen) == 2 and all(g in q for q in seen for g in _GROUPS)
    echoes = (
        page.taxon_expansion,
        page.mesh_expansion,
        page.tissue_expansion,
        page.chemical_expansion,
        page.assay_expansion,
    )
    assert all(e is not None for e in echoes)


async def test_a_multi_query_first_page_reports_a_facet_that_matched_nothing(monkeypatch) -> None:
    monkeypatch.setattr(
        router.query_understanding_mod, "expand", AsyncMock(return_value=(["alt"], None))
    )
    monkeypatch.setattr(assay, "resolve_edam", AsyncMock(return_value=None))
    _only(monkeypatch, "zenodo")
    _serve(monkeypatch, "zenodo", total=0)
    async with _client() as client:
        page = await router.search_page(
            client, query="rna", sources=["zenodo"], assay="alignment", multi_query=True
        )
    assert [(u.field, u.input) for u in page.unresolved] == [("assay", "alignment")]


async def test_a_failed_lookup_is_recorded_for_every_multi_query_variant_not_raised(
    monkeypatch,
) -> None:
    down = AsyncMock(side_effect=httpx.ConnectError("down"))
    for module, name in (
        (taxonomy, "resolve_taxon"),
        (mesh, "resolve_mesh"),
        (anatomy, "resolve_uberon"),
        (chemistry, "resolve_chebi"),
        (assay, "resolve_edam"),
    ):
        monkeypatch.setattr(module, name, down)
    monkeypatch.setattr(
        router.query_understanding_mod, "expand", AsyncMock(return_value=(["alt"], None))
    )
    _only(monkeypatch, "zenodo")
    up = _serve(monkeypatch, "zenodo", total=0)
    async with _client() as client:
        page = await router.search_page(
            client, query="rna", sources=["zenodo"], multi_query=True, **_FACETS
        )
    assert sorted(c["query"] for c in up.calls) == ["alt", "rna"]  # both ran unexpanded
    assert down.await_count == 5  # five lookups, once: the variants reuse their outcome
    keys = ("taxonomy", "mesh", "uberon", "chebi", "edam")
    assert {k: page.errors[k] for k in keys} == dict.fromkeys(keys, "ConnectError: down")


async def test_a_multi_query_search_names_the_sources_an_archive_was_searched_through(
    monkeypatch,
) -> None:
    """``sources=["pangaea"]`` fans every variant out to DataONE and DataCite, and
    errors["sources"] says so on page 1 and on the continuation, as it does for a single
    query (test_an_archive_name_searches_every_source_that_holds_it_across_pages)."""
    monkeypatch.setattr(
        router.query_understanding_mod, "expand", AsyncMock(return_value=(["alt"], None))
    )
    _only(monkeypatch, "zenodo", "dataone", "datacite")
    zenodo = _serve(monkeypatch, "zenodo")  # holds no part of the archive: never searched
    _serve(monkeypatch, "dataone", total=2)
    _serve(monkeypatch, "datacite", total=2)
    note = (
        "archive names searched through the sources that hold them: pangaea -> dataone + "
        "datacite. Results come from the whole source, not only that archive."
    )
    async with _client() as client:
        first = await router.search_page(
            client, query="rna", size=4, sources=["pangaea"], multi_query=True
        )
        rest = await router.search_page(client, cursor=first.next_cursor)
        plain = await router.search_page(
            client, query="rna", size=4, sources=["dataone"], multi_query=True
        )
    assert (first.errors.get("sources"), rest.errors.get("sources")) == (note, note)
    assert "sources" not in plain.errors  # control: a source's own name adds no note
    # The search itself succeeded: both sources for both variants, every record once.
    assert sorted(r.id for r in first.results + rest.results) == [
        f"{src}:{q}:{i}" for src in ("datacite", "dataone") for q in ("alt", "rna") for i in (0, 1)
    ]
    assert rest.next_cursor is None
    assert zenodo.calls == []


async def test_a_multi_query_total_note_splits_the_sum_over_every_variant_by_source(
    monkeypatch,
) -> None:
    """``total`` adds one count per variant per source, and errors["total"] splits it by
    source as it does for a single query (test_router_total.py)."""
    monkeypatch.setattr(
        router.query_understanding_mod, "expand", AsyncMock(return_value=(["water bear"], None))
    )
    _only(monkeypatch, "zenodo", "datacite")
    _serve(monkeypatch, "zenodo", total=7)  # may count records holding any one word
    _serve(monkeypatch, "datacite", total=2)  # counts only records holding every word
    async with _client() as client:
        page = await router.search_page(
            client, query="tardigrade tun", sources=["zenodo", "datacite"], multi_query=True
        )
    assert (page.total, len(page.results)) == (7 + 7 + 2 + 2, 10)  # a full page of 10
    assert page.errors.get("total") == (
        "`total` adds up the count each source reports, so it is not a count of distinct "
        "hits: zenodo 14, datacite 4. zenodo may count records holding any one of the "
        "query words, not all; datacite counts only records holding every word"
    )


# --- one client for every upstream call ----------------------------------------------


async def test_the_callers_client_reaches_every_upstream_call(monkeypatch) -> None:
    """The client carries the caller's transport, timeouts and connection limits. A call
    made with any other client (or None) skips them, and no fake upstream noticed."""
    router._RESOLVE_CACHE.clear()
    seen: list[tuple[str, object]] = []

    def recording(what: str, value):
        async def call(client, *args, **kwargs):
            seen.append((what, client))
            return value

        return call

    monkeypatch.setattr(taxonomy, "resolve_taxon", recording("taxonomy", _PLANT))
    monkeypatch.setattr(
        mesh, "resolve_mesh", recording("mesh", mesh.MeshInfo(ui="D1", canonical="x", synonyms=()))
    )
    monkeypatch.setattr(
        anatomy,
        "resolve_uberon",
        recording("uberon", anatomy.UberonInfo(uberon_id="U:1", canonical="x", synonyms=())),
    )
    monkeypatch.setattr(
        chemistry,
        "resolve_chebi",
        recording("chebi", chemistry.ChebiInfo(chebi_id="C:1", canonical="x", synonyms=())),
    )
    monkeypatch.setattr(
        assay,
        "resolve_edam",
        recording("edam", assay.EdamInfo(edam_id="E:1", canonical="x", synonyms=())),
    )
    rewrite = recording("rewrite", (ParsedRewrite(keyword_core="rna core"), None))
    monkeypatch.setattr(router.query_understanding_mod, "rewrite", rewrite)
    monkeypatch.setattr(
        router.query_understanding_mod, "expand", recording("expand", (["alt"], None))
    )

    async def rerank(client, query, resources):
        seen.append(("rerank", client))
        return resources, None

    monkeypatch.setattr(embeddings, "rerank", rerank)
    _only(monkeypatch, "zenodo", "dandi")
    for name in ("zenodo", "dandi"):
        up = _Upstream(name, make=lambda q, i, n=name: _rec(f"{n}:{i}", organism=["Zea mays"]))

        async def search(client, query, *, size, offset=0, _up=up, **kw):
            seen.append((_up.name, client))
            return await _up.search(client, query, size=size, offset=offset, **kw)

        monkeypatch.setattr(router._ADAPTERS[name], "search", search)
    monkeypatch.setattr(
        router.zenodo,
        "resolve",
        recording("zenodo.resolve", _rec("zenodo:7", organism=["Zea mays"])),
    )

    async with _client() as client:
        kw = {"query": "rna", "size": 2, "sources": ["zenodo", "dandi"], "understand": True}
        single = await router.search_page(client, rank="semantic", **kw, **_FACETS)
        multi = await router.search_page(client, multi_query=True, **kw, **_FACETS)
        await router.search_page(client, cursor=single.next_cursor)
        await router.search_page(client, cursor=multi.next_cursor)
        await router.resolve(client, "zenodo:7")
        router._RESOLVE_CACHE.clear()
        await router.relate(client, ["zenodo:7", "zenodo:8"])
    router._RESOLVE_CACHE.clear()
    whats = Counter(what for what, _ in seen)
    assert set(whats) == {
        "taxonomy",
        "mesh",
        "uberon",
        "chebi",
        "edam",
        "rewrite",
        "expand",
        "rerank",
        "zenodo",
        "dandi",
        "zenodo.resolve",
    }
    # The single and the multi-query search each ran every lookup, with the same client.
    assert all(whats[k] >= 2 for k in ("mesh", "uberon", "chebi", "edam"))
    assert [what for what, c in seen if c is not client] == []


# --- understand -----------------------------------------------------------------------


async def test_understand_echoes_every_extracted_field_and_which_year_the_caller_won(
    monkeypatch,
) -> None:
    parsed = ParsedRewrite(
        keyword_core="maize rna",
        organism="Zea mays",
        disease="blight",
        tissue="leaf",
        chemical="auxin",
        assay="RNA-seq",
        kind="dataset",
        year_min=2010,
        year_max=2020,
        confidence=0.7,
    )
    rewrite = AsyncMock(return_value=(parsed, None))
    monkeypatch.setattr(router.query_understanding_mod, "rewrite", rewrite)
    up = _serve(monkeypatch, "zenodo", total=0)
    async with _client() as client:
        after = await router.search_page(
            client,
            query="find maize rna",
            sources=["zenodo"],
            understand=True,
            published_after=2015,
        )
        before = await router.search_page(
            client,
            query="find maize rna",
            sources=["zenodo"],
            understand=True,
            published_before=2018,
        )
    assert [c.args for c in rewrite.await_args_list] == [(client, "find maize rna")] * 2
    extracted = {
        "keyword_core": "maize rna",
        "organism": "Zea mays",
        "disease": "blight",
        "tissue": "leaf",
        "chemical": "auxin",
        "assay": "RNA-seq",
        "kind": "dataset",
        "year_min": 2010,
        "year_max": 2020,
    }
    echo = {"input": "find maize rna", "keyword_core": "maize rna", "extracted": extracted}
    assert after.query_understanding == QueryUnderstanding(
        **echo,
        applied={"keyword_core": "maize rna", "year_max": 2020},
        overridden=["year_min"],
        confidence=0.7,
    )
    assert before.query_understanding == QueryUnderstanding(
        **echo,
        applied={"keyword_core": "maize rna", "year_min": 2010},
        overridden=["year_max"],
        confidence=0.7,
    )
    # The year each search applied is the one sent upstream, to all three parts of the
    # keyword core; the caller's always wins.
    after_years = {"published_after": 2015, "published_before": 2020}
    before_years = {"published_after": 2010, "published_before": 2018}
    assert [c["filters"] for c in up.calls] == [after_years] * 3 + [before_years] * 3
    sent = [c["query"] for c in up.calls]
    assert whole(sent[:3]) == whole(sent[3:]) == "maize rna"


async def test_an_unavailable_llm_is_named_in_errors_for_understand_and_multi_query(
    monkeypatch,
) -> None:
    monkeypatch.setattr(
        router.query_understanding_mod, "rewrite", AsyncMock(return_value=(None, "HTTP 503"))
    )
    expand = AsyncMock(return_value=(None, "timed out"))
    monkeypatch.setattr(router.query_understanding_mod, "expand", expand)
    up = _serve(monkeypatch, "zenodo", total=0)
    async with _client() as client:
        page = await router.search_page(
            client, query="rna", sources=["zenodo"], understand=True, multi_query=True
        )
    assert page.errors == {
        "understand": "query understanding unavailable: HTTP 503",
        "multi_query": "multi-query expansion unavailable: timed out",
    }
    assert expand.await_args.args[1:] == ("rna",)
    assert expand.await_args.kwargs == {"n": router.MAX_QUERY_VARIANTS} == {"n": 4}
    assert whole([c["query"] for c in up.calls]) == "rna"  # fell back to the single query


_LLM = "https://llm.test/v1"


@pytest.mark.parametrize(
    ("env", "answer", "why"),
    [
        ({}, None, "no LLM endpoint configured (LLM_API_BASE is unset)"),
        ({"LLM_API_BASE": "ftp://llm.test/v1"}, None, "LLM_API_BASE is not an http(s) URL"),
        (
            {"LLM_API_BASE": _LLM, "LLM_API_KEY": "sk x"},
            None,
            "LLM_API_KEY is not a bearer token",
        ),
        (
            {"LLM_API_BASE": _LLM, "LLM_API_KEY": "sk-secret"},
            httpx.Response(401, text="bad key sk-secret"),
            # The endpoint echoed the key; the caller sees it redacted.
            "[UpstreamUnavailableError] llm → HTTP 401: bad key <LLM_API_KEY>",
        ),
        (
            {"LLM_API_BASE": _LLM},
            httpx.Response(200, json={"choices": [{"message": {"content": "maize"}}]}),
            "the message content is not a JSON object: 'maize'",
        ),
        (
            {"LLM_API_BASE": _LLM},
            httpx.Response(200, json={"choices": [{"message": {"content": "{}"}}]}),
            None,  # answered, but with nothing usable: said per step below
        ),
    ],
)
async def test_understand_and_multi_query_say_which_cause_kept_the_llm_out(
    env, answer, why, monkeypatch
) -> None:
    """``errors.understand`` and ``errors.multi_query`` read "no LLM endpoint configured
    or rewrite/expansion failed" whatever the cause, so an endpoint refusing its key
    looked the same as none set; the cause was in the server log alone. Driven through
    the real ``llm`` and ``query_understanding``, with only the endpoint faked."""
    for name, value in env.items():
        monkeypatch.setenv(name, value)
    up = _serve(monkeypatch, "zenodo", total=0)

    def handler(request: httpx.Request) -> httpx.Response:
        assert str(request.url) == f"{_LLM}/chat/completions", request.url
        return answer

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        page = await router.search_page(
            client, query="rna", sources=["zenodo"], understand=True, multi_query=True
        )
    if why is None:
        assert page.errors == {
            "understand": "query understanding unavailable: the rewrite held nothing usable",
            "multi_query": "multi-query expansion unavailable: "
            "the expansion held no variants list: None",
        }
    else:
        assert page.errors == {
            "understand": f"query understanding unavailable: {why}",
            "multi_query": f"multi-query expansion unavailable: {why}",
        }
    assert whole([c["query"] for c in up.calls]) == "rna"  # fell back to the single query


# --- paging accounting ----------------------------------------------------------------


async def test_a_failed_stream_adds_nothing_to_total_and_does_not_keep_the_walk_open(
    monkeypatch,
) -> None:
    _serve(monkeypatch, "zenodo", total=2, titled=0)

    async def down(client, query, *, size, offset=0, **kw):
        raise UpstreamUnavailableError("DataCite HTTP 503")

    monkeypatch.setattr(router._ADAPTERS["datacite"], "search", down)
    async with _client() as client:
        page = await router.search_page(client, query="q", size=10, sources=["zenodo", "datacite"])
    assert (page.total, page.count, page.next_cursor) == (2, 2, None)
    # All three parts of DataCite's split search failed, each named.
    failed = "UpstreamUnavailableError: [UpstreamUnavailableError] DataCite HTTP 503"
    assert page.errors == {
        "datacite/deposits": failed,
        "datacite/title": failed,
        "datacite": failed,
    }


async def test_a_record_two_variants_both_return_is_emitted_once_and_advances_both(
    monkeypatch,
) -> None:
    monkeypatch.setattr(
        router.query_understanding_mod, "expand", AsyncMock(return_value=(["alt"], None))
    )
    monkeypatch.delenv("EMBEDDING_API_BASE", raising=False)  # no re-rank
    _only(monkeypatch, "zenodo")
    # Titles that name nothing of the search: the match tiers tie, so round-robin order.
    _serve(
        monkeypatch,
        "zenodo",
        make=lambda q, i: (
            _rec("zenodo:shared", title="t") if i == 0 else _rec(f"zenodo:{q}:{i}", title="t")
        ),
    )
    async with _client() as client:
        page = await router.search_page(
            client, query="rna", size=3, sources=["zenodo"], multi_query=True
        )
    assert [r.id for r in page.results] == ["zenodo:shared", "zenodo:rna:1", "zenodo:alt:1"]
    # Variant 1's copy of the shared record was not emitted but was handled: both
    # streams move past position 0 and 1, with nothing left to skip.
    state = _cursor.decode(page.next_cursor)
    assert (state["offsets"], state.get("ahead")) == ({"0:zenodo": 2, "1:zenodo": 2}, {})


async def test_a_doi_loser_waits_for_its_winner_so_a_failed_winner_stream_loses_nothing(
    monkeypatch,
) -> None:
    """A record that lost DOI dedup is only passed over once its winner is returned. If
    the winner's stream then fails, the loser is the only copy left and is returned."""
    # Titles that name nothing of the search: the match tiers tie, so round-robin order.
    zen = {0: _rec("zenodo:a", title="t"), 1: _rec("zenodo:p", doi="10.1/d", title="t")}
    dc = {0: _rec("datacite:b", title="t"), 1: _rec("datacite:q", doi="10.1/d", title="t")}
    _serve(monkeypatch, "datacite", total=2, make=lambda q, i: dc[i], titled=0)

    async def zenodo(client, query, *, size, offset=0, **kw):
        if title_half(query):
            return 0, []  # no title names "q"
        if offset:
            raise UpstreamUnavailableError("Zenodo HTTP 503")
        return 2, [zen[0], zen[1]][:size]

    monkeypatch.setattr(router._ADAPTERS["zenodo"], "search", zenodo)
    async with _client() as client:
        p1 = await router.search_page(client, query="q", size=2, sources=["zenodo", "datacite"])
        # The empty title parts stay at 0.
        assert _cursor.decode(p1.next_cursor)["offsets"] == {
            "zenodo/deposits": 0,
            "zenodo/title": 0,
            "zenodo": 1,
            "datacite/deposits": 0,
            "datacite/title": 0,
            "datacite": 1,
        }
        p2 = await router.search_page(client, cursor=p1.next_cursor)
    assert [r.id for r in p1.results] == ["zenodo:a", "datacite:b"]
    assert [r.id for r in p2.results] == ["datacite:q"]
    assert "zenodo" in p2.errors


async def test_a_reranked_walk_skips_exactly_the_positions_it_already_returned(
    monkeypatch,
) -> None:
    """Re-ranking returns zenodo's third record before its second: the offset stops at
    the second, and the third is kept as a skip one position past the new offset."""
    zen = _serve(monkeypatch, "zenodo", total=5, make=lambda q, i: _rec(f"zenodo:{i}"), titled=0)
    _serve(monkeypatch, "datacite", total=3, make=lambda q, i: _rec(f"datacite:{i}"), titled=0)
    first = {"zenodo:0": 0, "zenodo:2": 1, "datacite:0": 2}

    async def rerank(client, query, resources):
        return sorted(resources, key=lambda r: first.get(r.id, 9)), None

    monkeypatch.setattr(embeddings, "rerank", rerank)
    ids: list[str] = []
    async with _client() as client:
        page = await router.search_page(
            client, query="q", size=3, sources=["zenodo", "datacite"], rank="semantic"
        )
        state = _cursor.decode(page.next_cursor)
        assert [r.id for r in page.results] == ["zenodo:0", "zenodo:2", "datacite:0"]
        offsets = {
            "zenodo/deposits": 0,
            "zenodo/title": 0,
            "zenodo": 1,
            "datacite/deposits": 0,
            "datacite/title": 0,
            "datacite": 1,
        }
        assert (state["offsets"], state["ahead"]) == (offsets, {"zenodo": [1]})
        ids += [r.id for r in page.results]
        for _ in range(10):
            if page.next_cursor is None:
                break
            page = await router.search_page(client, cursor=page.next_cursor)
            ids += [r.id for r in page.results]
    assert page.next_cursor is None
    assert sorted(ids) == sorted(
        [f"zenodo:{i}" for i in range(5)] + [f"datacite:{i}" for i in range(3)]
    )
    rest = [c for c in zen.calls if not title_half(c["query"])]
    assert rest[1]["offset"] == 1


def test_a_stream_offset_falls_back_to_the_composite_offset_an_old_cursor_stored() -> None:
    """Before omics was split into sub-streams a cursor stored one ``omics`` offset."""
    offsets = {"omics": 7, "omics/sra": 3, "0:omics": 4}
    assert router._stored_offset(offsets, "omics/sra") == 3  # its own offset wins
    assert router._stored_offset(offsets, "omics/geo") == 7
    assert router._stored_offset(offsets, "0:omics/geo") == 4  # multi-query key
    assert router._stored_offset(offsets, "zenodo") == 0
    assert router._stored_offset(offsets, "literature/pubmed") == 0


# --- notes and messages ---------------------------------------------------------------


def test_the_filters_note_names_each_post_filtered_source_once_with_its_summed_count() -> None:
    def stream(key: str, source: str, post_filtered: bool = True) -> router._Stream:
        return router._Stream(
            key=key, label=key, call=AsyncMock(), source=source, post_filtered=post_filtered
        )

    streams = [
        stream("0:gbif", "gbif"),
        stream("1:gbif", "gbif"),
        stream("0:dandi", "dandi"),
        stream("0:zenodo", "zenodo", post_filtered=False),
    ]
    removed = {"0:gbif": 2, "1:gbif": 3, "0:dandi": 1, "0:zenodo": 4}
    filters = {"published_after": 2000, "published_before": None, "kind": "dataset"}
    head = (
        "filters (published_after=2000, kind=dataset) could not be sent upstream to gbif, "
        "dandi, so they were applied after fetch and removed 6 fetched record(s) from this "
        "page (gbif: 5, dandi: 1). `total` counts gbif, dandi UNFILTERED; "
    )
    assert router._filters_note(streams, removed, filters, more=True) == head + (
        "a short or empty page does not mean no matches: next_cursor continues past the "
        "removed records"
    )
    assert router._filters_note(streams, removed, filters, more=False) == (
        head + "this is the last page"
    )
    # A stream that pushed every filter upstream has a filtered total: nothing to say.
    assert router._filters_note(streams, {"0:zenodo": 4}, filters, more=True) is None


async def test_rejections_say_what_was_wrong(monkeypatch) -> None:
    _serve(monkeypatch, "zenodo", total=0)

    async def resolve(client, rid):
        return _rec(rid)

    monkeypatch.setattr(router, "resolve", resolve)
    async with _client() as client:
        with pytest.raises(ValidationError) as kind:
            await router.search_page(client, query="q", kind="nonsense")
        with pytest.raises(ValidationError) as neither:
            await router.search_page(client)
        with pytest.raises(ValidationError) as no_sources:
            await router.search_page(client, query="q", sources=[])
        with pytest.raises(ValueError) as unknown_source:
            await router.search_page(client, query="q", sources=["zenodo", "nope"])
        with pytest.raises(ValidationError) as one:
            await router.relate(client, ["zenodo:1"])
        with pytest.raises(ValidationError) as eleven:
            await router.relate(client, [f"zenodo:{i}" for i in range(11)])
        # Positive controls: the same calls within bounds go through.
        ok = await router.search_page(client, query="q", kind="dataset", sources=["zenodo"])
        ten = await router.relate(client, [f"zenodo:{i}" for i in range(10)])
    names = ", ".join(router._ADAPTERS)
    assert str(kind.value) == (
        "[ValidationError] unknown kind 'nonsense'; valid: "
        "['dataset', 'publication', 'sequencing_run', 'software', 'study']"
    )
    assert str(neither.value) == "[ValidationError] search requires either 'query' or 'cursor'"
    assert str(no_sources.value) == (
        f"[ValidationError] sources must name at least one source (or be omitted for all): {names}"
    )
    assert str(unknown_source.value) == f"unknown source 'nope'; available: {names}"
    assert str(one.value) == "[ValidationError] relate needs at least 2 ids"
    assert str(eleven.value) == "[ValidationError] relate accepts at most 10 ids; got 11"
    assert ok.errors == {}
    assert len(ten.resolved) == 10


async def test_an_unroutable_id_lists_every_accepted_form() -> None:
    async with _client() as client:
        with pytest.raises(ValueError) as unroutable:
            await router.resolve(client, "  nope  ")
    assert str(unroutable.value) == (
        "cannot route id '  nope  ': expected 'zenodo:<id>', 'datacite:<doi>', "
        "'geo:/sra:/bioproject:<acc>', 'pubmed:/openaire:<id>', 'dataone:<pid>', "
        "'gbif:<dataset-key>', 'datagov:<name-slug>', 'nasacmr:<concept-id>', "
        "'omicsdi:<source>:<acc>', 'dandi:<id>', 'cellxgene:<id>', 'openml:<id>', "
        "'pdb:<id>', 'uniprot:<acc>', 'gwas:<acc>', 'biostudies:<acc>', 'ngdc:<PRJCA acc>', "
        "'mwb:<ST acc>', 'massive:<MSV acc>', 'kaggle:<owner>/<slug>', 'osf:<guid>', "
        "'neurovault:<collection id or private key>', a bare Zenodo id, or a DOI"
    )


async def test_relate_names_each_failure_by_type_and_says_when_nothing_links(monkeypatch) -> None:
    async def resolve(client, rid):
        if rid == "bad:1":
            raise LookupError("not found")
        return _rec(rid)

    monkeypatch.setattr(router, "resolve", resolve)
    async with _client() as client:
        out = await router.relate(client, ["zenodo:1", "zenodo:2", "bad:1"])
    assert out.errors == {"bad:1": "LookupError: not found"}
    assert out.resolved == ["zenodo:1", "zenodo:2"]
    assert (out.hints, out.note) == ([], "no structural relationships detected among 2 resources")


# --- enrichment -----------------------------------------------------------------------


async def test_an_enrichment_failure_is_named_by_type_on_search_and_logged_on_resolve(
    monkeypatch, caplog
) -> None:
    router._RESOLVE_CACHE.clear()
    monkeypatch.setattr(taxonomy, "resolve_taxon", AsyncMock(side_effect=RuntimeError("ncbi down")))
    _serve(
        monkeypatch, "zenodo", total=1, make=lambda q, i: _rec("zenodo:5", organism=["Zea mays"])
    )
    monkeypatch.setattr(
        router.zenodo, "resolve", AsyncMock(return_value=_rec("zenodo:5", organism=["Zea mays"]))
    )
    async with _client() as client:
        page = await router.search_page(client, query="q", sources=["zenodo"])
        with caplog.at_level(logging.WARNING, logger=router.__name__):
            resolved = await router.resolve(client, "zenodo:5")
    router._RESOLVE_CACHE.clear()
    assert page.errors == {"taxonomy": "RuntimeError: ncbi down"}
    assert [r.id for r in page.results] == ["zenodo:5"]  # returned un-enriched
    assert resolved.errors == {"taxonomy": "RuntimeError: ncbi down"}
    assert [r.getMessage() for r in caplog.records if r.name == router.__name__] == [
        "resolve enrichment failed for zenodo:5: RuntimeError('ncbi down')"
    ]


async def test_enrichment_skips_a_name_that_resolves_to_nothing_and_leaves_a_known_record_as_is(
    monkeypatch,
) -> None:
    known = {"Zea mays": _PLANT, "nonsense": None}

    async def resolve_taxon(client, name):
        return known[name]

    monkeypatch.setattr(taxonomy, "resolve_taxon", resolve_taxon)
    link = Link(rel="described_in", target_id="plant-genomics:taxid:4577")
    mixed = _rec("zenodo:1", organism=["nonsense", "Zea mays"])
    out = await router._enrich_resource(None, mixed)
    assert [(t.taxid, t.name) for t in out.taxa] == [(4577, "Zea mays")]
    assert out.links == [link]
    unknown = _rec("zenodo:2", organism=["nonsense"])
    assert await router._enrich_resource(None, unknown) is unknown
    done = _rec(
        "zenodo:3", organism=["Zea mays"], taxa=[Taxon(taxid=4577, name="Zea mays")], links=[link]
    )
    assert await router._enrich_resource(None, done) is done


def test_version_status_marks_a_superseded_record_and_keeps_an_adapters_latest_flag() -> None:
    latest = _rec("zenodo:1", is_latest=True)
    assert router._with_version_status(latest) is latest
    old = _rec(
        "zenodo:1",
        is_latest=True,
        links=[Link(rel="is_previous_version_of", target_id="zenodo:2")],
    )
    out = router._with_version_status(old)
    assert (out.is_latest, out.superseded_by) == (False, "zenodo:2")


def test_cache_ttl_reads_the_environment_and_falls_back_to_an_hour(monkeypatch) -> None:
    monkeypatch.delenv("CACHE_TTL_SECONDS", raising=False)
    assert router._cache_ttl() == 3600.0
    monkeypatch.setenv("CACHE_TTL_SECONDS", "12.5")
    assert router._cache_ttl() == 12.5
    monkeypatch.setenv("CACHE_TTL_SECONDS", "soon")
    assert router._cache_ttl() == 3600.0


def test_a_nan_cache_ttl_falls_back_and_the_fallback_is_logged(monkeypatch, caplog) -> None:
    """float() parses "nan", and a nan lifetime never expires an entry (every comparison
    with nan is False), so CACHE_TTL_SECONDS=nan silently cached resolves for the life of
    the process. inf (cache for good) and a value <= 0 (no cache) are settings, and kept."""
    monkeypatch.setenv("CACHE_TTL_SECONDS", "nan")
    with caplog.at_level(logging.WARNING, logger=router.__name__):
        assert router._cache_ttl() == 3600.0
    assert caplog.messages == ["CACHE_TTL_SECONDS='nan' is not a number of seconds; using 3600"]
    for kept in ("inf", "-1", "0"):
        monkeypatch.setenv("CACHE_TTL_SECONDS", kept)
        assert router._cache_ttl() == float(kept)


# --- #88 burn-down of router (0.71.0): the page budget, operator limits, plural streams ---


def _dated(i: int, year: int) -> DataResource:
    return DataResource(
        id=f"zenodo:{i}", source="zenodo", kind="dataset", title=f"survey {i}", year=year
    )


async def test_a_page_fills_its_budget_exactly_and_a_filtered_hit_costs_nothing(
    monkeypatch,
) -> None:
    """Two hits that make up the budget to the character both fit; a hit the filter drops
    takes no room, so it is handled even with the budget spent; the next hit is cut and
    the cursor starts at it."""
    first, second, old, cut = _dated(1, 2020), _dated(2, 2021), _dated(3, 1990), _dated(4, 2022)
    monkeypatch.setattr(router, "_ADAPTERS", {"zenodo": _adapter([first, second, old, cut])})
    budget = router._hit_chars(first) + router._hit_chars(second)
    monkeypatch.setattr(router, "SEARCH_PAGE_CHARS", budget)
    async with _client() as client:
        page = await router.search_page(
            client, query="q", size=10, sources=["zenodo"], published_after=2000
        )
        nxt = await router.search_page(client, cursor=page.next_cursor)
    assert [r.id for r in page.results] == ["zenodo:1", "zenodo:2"]
    assert page.errors["page_size"] == (
        f"2 of the 10 hits asked for fit in one tool result (~{budget:,} characters); "
        "next_cursor continues with the rest"
    )
    # zenodo:3 was handled (filtered out), so the next page starts at zenodo:4
    assert _cursor.decode(page.next_cursor)["offsets"] == {"zenodo": 3}
    assert [r.id for r in nxt.results] == ["zenodo:4"] and nxt.next_cursor is None


def test_a_hit_s_budget_is_its_sent_form_plus_room_for_each_organism_enriched() -> None:
    cap = SEARCH_LIST_LIMITS["organism"]
    bare = _rec("zenodo:1")
    named = _rec("zenodo:1", organism=[f"Species {i}" for i in range(cap + 2)])
    sent = len(json.dumps(dense(compact(named).model_dump()), separators=(",", ":")))
    assert router._hit_chars(named) == sent + 130 * cap  # the organisms past the cap are cut
    assert router._hit_chars(bare) == len(
        json.dumps(dense(compact(bare).model_dump()), separators=(",", ":"))
    )


async def test_an_expansion_using_exactly_the_operator_limit_is_sent_whole(monkeypatch) -> None:
    """OpenAIRE accepts four AND/OR/NOT words: a query with four is sent as it is, with
    no note; one more and it is shortened."""
    calls = _serve_literature(monkeypatch)
    pages = []
    for synonyms in [("iecur", "hepar", "jecur"), ("iecur", "hepar", "jecur", "foie")]:
        liver = anatomy.UberonInfo(uberon_id="UBERON:0002107", canonical="liver", synonyms=synonyms)
        monkeypatch.setattr(anatomy, "resolve_uberon", AsyncMock(return_value=liver))
        async with _client() as client:
            pages.append(
                await router.search_page(
                    client, query="rna", tissue="liver", sources=["literature"]
                )
            )
    four = '(rna) AND ("liver" OR "iecur" OR "hepar" OR "jecur")'
    assert calls["openaire"][0] == calls["pubmed"][0] == (four, 0)
    assert pages[0].errors == {}
    # positive control: five are shortened, and the note says so
    assert calls["pubmed"][1] == (
        '(rna) AND ("liver" OR "iecur" OR "hepar" OR "jecur" OR "foie")',
        0,
    )
    assert calls["openaire"][1] == (four, 0)
    assert pages[1].errors == {
        "operator_limit": "literature/openaire accepts at most 4 AND/OR/NOT operators, so it "
        "was searched with a shorter expansion that left out 'foie'"
    }


async def test_operator_limit_notes_of_two_variants_are_joined_once_each(monkeypatch) -> None:
    monkeypatch.setattr(anatomy, "resolve_uberon", AsyncMock(return_value=_SKIN))
    monkeypatch.setattr(
        router.query_understanding_mod,
        "expand",
        AsyncMock(return_value=(["scRNA-seq", "droplet AND scRNA-seq"], None)),
    )
    _only(monkeypatch, "literature")
    _serve_literature(monkeypatch)
    async with _client() as client:
        page = await router.search_page(
            client,
            query="single-cell",
            tissue="skin",
            sources=["literature"],
            multi_query=True,
            size=4,
        )
    # variants 0 and 1 leave out the same names: one note; variant 2 has an AND of its own
    assert page.errors["operator_limit"] == (
        f"{_NOTE}; literature/openaire accepts at most 4 AND/OR/NOT operators, so it was "
        "searched with a shorter expansion that left out 'region of skin', 'skin region', "
        "'skin zone'"
    )


async def test_every_multi_query_variant_gets_its_own_plural_stream(monkeypatch) -> None:
    """The plural stream (test_query_plurals.py) is sent for each variant of a multi-query
    search too, and its cursor keeps it."""
    sent: list[str] = []
    monkeypatch.setattr(router, "_ADAPTERS", {"ncbi": _ncbi(sent)})
    monkeypatch.setattr(
        router.query_understanding_mod, "expand", AsyncMock(return_value=(["Panthera uncia"], None))
    )
    async with _client() as client:
        page = await router.search_page(client, query="snow leopard", size=3, multi_query=True)
        first = sorted(set(sent))
        sent.clear()
        await router.search_page(client, cursor=page.next_cursor)
    assert first == [
        "((Panthera OR Pantheras) (uncia OR uncias)) NOT (Panthera uncia)",
        "((snow OR snows) (leopard OR leopards)) NOT (snow leopard)",
        "Panthera uncia",
        "snow leopard",
    ]
    assert sorted(set(sent)) == first


async def test_an_archive_name_searches_every_source_that_holds_it_across_pages(
    monkeypatch,
) -> None:
    """`sources=["pangaea"]` failed the whole search ("unknown source") in benchmark runs;
    it now searches DataONE and DataCite, says so in errors.sources, and the cursor keeps
    doing both."""
    dataone_hits = [_dated(i, 2020).model_copy(update={"id": f"dataone:{i}"}) for i in range(3)]
    datacite_hits = [_dated(i, 2020).model_copy(update={"id": f"datacite:{i}"}) for i in range(3)]
    monkeypatch.setattr(
        router,
        "_ADAPTERS",
        {
            "zenodo": _adapter([_dated(9, 2020)]),
            "dataone": _adapter(dataone_hits),
            "datacite": _adapter(datacite_hits),
        },
    )
    note = (
        "archive names searched through the sources that hold them: pangaea -> dataone + "
        "datacite. Results come from the whole source, not only that archive."
    )
    async with _client() as client:
        first = await router.search_page(client, query="q", size=4, sources=["pangaea"])
        rest = await router.search_page(client, cursor=first.next_cursor)
        plain = await router.search_page(client, query="q", size=4, sources=["dataone"])
        with pytest.raises(ValueError, match=r"^unknown source 'nope'"):
            await router.search_page(client, query="q", sources=["pangaea", "nope"])
    ids = [r.id for r in first.results + rest.results]
    assert sorted(ids) == sorted(r.id for r in dataone_hits + datacite_hits)
    assert first.errors["sources"] == rest.errors["sources"] == note
    assert "sources" not in plain.errors  # control: a source name adds no note
    assert {r.id for r in plain.results} == {r.id for r in dataone_hits}


def test_two_archive_names_are_each_named_in_the_note_in_the_order_given() -> None:
    """Every alias test named one archive, so nothing read how two are joined (#88:
    ``_select`` mutant 27 rewrote the separator). A source name between them selects
    itself and is not named; the note keeps the order the names were given in, the
    selection the registry's (its dedup precedence)."""
    errors: dict[str, str] = {}
    picked = router._select(["geo", "zenodo", "figshare"], errors)
    assert list(picked) == ["zenodo", "datacite", "omics"]
    assert errors == {
        "sources": "archive names searched through the sources that hold them: geo -> omics; "
        "figshare -> datacite. Results come from the whole source, not only that archive."
    }
    # Controls: source names alone select themselves with no note, and an empty list is
    # refused, naming every source a caller could have picked.
    errors = {}
    assert list(router._select(["zenodo", "omics"], errors)) == ["zenodo", "omics"]
    assert errors == {}
    with pytest.raises(ValidationError) as refused:
        router._select([])
    assert str(refused.value) == (
        "[ValidationError] sources must name at least one source (or be omitted for all): "
        + ", ".join(router.available_sources())
    )
