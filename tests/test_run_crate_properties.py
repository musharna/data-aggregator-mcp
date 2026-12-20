"""Property-based tests of the Run Crate's invariants (Hypothesis).

``tests/test_run_crate_observed.py`` pins whole crates for chosen pages; these generate
pages (hits with any title, DOI, licence, files, identifiers and links; any errors map;
every expansion axis on or off) and check what must hold for every one of them. The
oracles come from outside ``run_crate``: the router's own stream builder for which errors
key names which source, the hit fields for the hit entities, and the RO-Crate 1.1 graph
checks of ``tests/test_crate_conformance.py`` for the shape.

Deterministic (``derandomize=True``, no example database) and bounded, so it runs in the
ordinary suite. Pure: ``render`` does no I/O, so nothing here touches the network.
"""

from __future__ import annotations

import json
from collections import Counter
from datetime import UTC, datetime, timedelta, timezone
from typing import Any

from hypothesis import HealthCheck, example, given, settings
from hypothesis import strategies as st

from data_aggregator_mcp import _http, router, run_crate, sources
from data_aggregator_mcp.models import (
    AssayExpansion,
    ChemicalExpansion,
    Creator,
    DataResource,
    FileEntry,
    Link,
    MeshExpansion,
    SearchResult,
    TaxonExpansion,
    TissueExpansion,
)
from tests.test_crate_conformance import _dangling, _not_flat, _root_gaps, _undefined_terms

_SETTINGS = settings(
    max_examples=120,
    derandomize=True,
    database=None,
    deadline=None,
    suppress_health_check=[HealthCheck.too_slow],
)
_NOW = datetime(2026, 1, 2, 3, 4, 5, tzinfo=UTC)

_text = st.text(max_size=16)
_opt_text = st.none() | _text
# Sources a hit can carry: a real adapter or sub-database name, or any text at all.
_SOURCE_NAMES = sorted(
    {*sources.ADAPTERS}
    | {sub for a in sources.ADAPTERS.values() for sub in getattr(a, "SUBSOURCES", ())}
)
_source = st.sampled_from(_SOURCE_NAMES) | _text

_file = st.builds(
    FileEntry,
    name=_text,
    url=st.none() | st.just("") | st.sampled_from(["https://u/a", "https://u/b"]) | _text,
    mime=_opt_text,
    size=st.none() | st.integers(-1, 10**15),
)
_hit = st.builds(
    DataResource,
    id=_text,
    source=_source,
    kind=st.sampled_from(["dataset", "publication", "software", "other"]),
    title=_text,
    description=_opt_text,
    doi=st.none() | st.just("") | st.just("10.5281/zenodo.1") | _text,
    license=st.none() | st.just("") | st.sampled_from(["cc-by-4.0", "CC0-1.0"]) | _text,
    is_latest=st.none() | st.booleans(),
    superseded_by=_opt_text,
    year=st.none() | st.integers(-3000, 3000),
    files=st.lists(_file, max_size=3),
    creators=st.lists(st.builds(Creator, name=_text), max_size=2),
    identifiers=st.dictionaries(_text, _text, max_size=2),
    accessions=st.lists(_text, max_size=2),
    links=st.lists(st.builds(Link, rel=_text, target_id=_text), max_size=2),
)

# Keys the router writes into ``errors`` that are notes about the run or failed
# ontology lookups (``router.py``, ``_ontology.py``): never a data source.
_NOTE_KEYS = [
    "sources",
    "taxonomy",
    "mesh",
    "uberon",
    "chebi",
    "edam",
    "semantic",
    "page_size",
    "next_page",
    "filters",
    "query_syntax",
    "operator_limit",
    "all_words",
    "total",
    "understand",
    "unbalanced",
    "multi_query",
]

_AXES: dict[str, Any] = {
    "taxon_expansion": st.builds(
        TaxonExpansion,
        input=_text,
        taxid=st.integers(1, 10**7),
        canonical_name=_text,
        synonyms=st.lists(_text, max_size=3),
    ),
    "mesh_expansion": st.builds(
        MeshExpansion,
        input=_text,
        mesh_ui=_text,
        canonical_name=_text,
        synonyms=st.lists(_text, max_size=3),
    ),
    "tissue_expansion": st.builds(
        TissueExpansion,
        input=_text,
        uberon_id=_text,
        canonical_name=_text,
        synonyms=st.lists(_text, max_size=3),
    ),
    "chemical_expansion": st.builds(
        ChemicalExpansion,
        input=_text,
        chebi_id=_text,
        canonical_name=_text,
        synonyms=st.lists(_text, max_size=3),
    ),
    "assay_expansion": st.builds(
        AssayExpansion,
        input=_text,
        edam_id=_text,
        canonical_name=_text,
        synonyms=st.lists(_text, max_size=3),
    ),
}
# The id each axis's expansion names, by the field the model gives it.
_ID_FIELD = {
    "taxon_expansion": "taxid",
    "mesh_expansion": "mesh_ui",
    "tissue_expansion": "uberon_id",
    "chemical_expansion": "chebi_id",
    "assay_expansion": "edam_id",
}


@st.composite
def _pages(draw: st.DrawFn) -> SearchResult:
    hits = draw(st.lists(_hit, max_size=4))
    errors = draw(st.dictionaries(st.sampled_from(_NOTE_KEYS) | _text, _text, max_size=4))
    expansions = {field: draw(st.none() | strat) for field, strat in _AXES.items()}
    return SearchResult(
        query=draw(_text),
        total=draw(st.integers(0, 10**9)),
        count=len(hits),
        results=hits,
        errors=errors,
        **expansions,
    )


def _graph(crate: dict[str, Any]) -> dict[str, dict[str, Any]]:
    return {e["@id"]: e for e in crate["@graph"]}


# --- the whole crate --------------------------------------------------------


@_SETTINGS
@given(_pages())
def test_render_is_pure_deterministic_and_json(sr: SearchResult) -> None:
    before = sr.model_dump()
    crate = run_crate.render(sr, now=_NOW)
    # the page it documents is left as it was
    assert sr.model_dump() == before
    assert run_crate.render(sr, now=_NOW) == crate
    # what the server sends is JSON, and reads back the same
    assert json.loads(json.dumps(crate)) == crate


@_SETTINGS
@given(_pages())
def test_the_graph_is_a_flat_ro_crate_with_unique_ids(sr: SearchResult) -> None:
    crate = run_crate.render(sr, now=_NOW)
    ids = [e["@id"] for e in crate["@graph"]]
    assert [i for i, n in Counter(ids).items() if n > 1] == []
    assert _dangling(crate) == set()
    assert _not_flat(crate) == []
    assert _undefined_terms(crate) == []
    assert _root_gaps(crate) == []
    # conformsTo is on the metadata descriptor alone
    assert [e["@id"] for e in crate["@graph"] if "conformsTo" in e] == ["ro-crate-metadata.json"]


@_SETTINGS
@given(_pages(), st.integers(-14 * 60, 14 * 60))
def test_the_run_time_is_the_same_instant_in_any_zone(sr: SearchResult, minutes: int) -> None:
    """The crate is dated by the instant it ran, as UTC: the same instant written in
    another zone gives the same crate."""
    zone = timezone(timedelta(minutes=minutes))
    assert run_crate.render(sr, now=_NOW.astimezone(zone)) == run_crate.render(sr, now=_NOW)
    g = _graph(run_crate.render(sr, now=_NOW))
    assert g["./"]["datePublished"] == g["#search-action"]["endTime"] == "2026-01-02T03:04:05Z"


# --- hits -------------------------------------------------------------------


@_SETTINGS
@given(_pages())
@example(
    SearchResult(
        query="q",
        total=0,
        count=1,
        results=[
            DataResource(
                id="geo:1",
                source="geo",
                kind="dataset",
                title="t",
                doi="",
                files=[FileEntry(name="a", url=""), FileEntry(name="b", url="https://u/b")],
            )
        ],
    )
)
def test_one_hit_entity_per_hit_in_page_order(sr: SearchResult) -> None:
    g = _graph(run_crate.render(sr, now=_NOW))
    refs = [{"@id": f"#hit-{i}"} for i in range(len(sr.results))]
    assert g["./"]["hasPart"] == refs
    assert g["#search-action"]["result"] == refs
    assert g["#search-action"]["result_count"] == len(sr.results)
    assert g["#search-action"]["total"] == sr.total
    assert f"#hit-{len(sr.results)}" not in g
    for i, hit in enumerate(sr.results):
        ent = g[f"#hit-{i}"]
        assert ent["@type"] == "Dataset"
        assert ent["name"] == hit.title
        # a DOI (its path encoded as every DOI request's is), else the first file URL
        # there is, else the canonical id
        urls = [f.url for f in hit.files if f.url]
        doi_iri = "https://doi.org/" + _http.doi_path(hit.doi) if hit.doi else None
        expected = doi_iri or (urls[0] if urls else hit.id)
        assert ent["identifier"] == expected
        assert ent.get("license") == (hit.license or None)
        # every assessment it mentions is its own, and in the graph
        mentioned = [ref["@id"] for ref in ent["mentions"]]
        assert all(m.startswith(f"#hit-{i}-") and m in g for m in mentioned)
        # FAIR is always assessed per hit; the identifier chain is always there
        assert f"#hit-{i}-fair" in mentioned
        assert f"#hit-{i}-identifier-chain" in mentioned
        assert g[f"#hit-{i}-identifier-chain"]["canonical_id"] == hit.id
        # a signal the hit lacks is left out, never filled in
        assert (f"#hit-{i}-version-currency" in g) is (hit.is_latest is not None)
        assert (f"#hit-{i}-licence" in g) is bool(hit.license)
        assert f"#hit-{i}-retraction" not in g  # search hits carry no trust


# --- errors and sources_queried --------------------------------------------


@_SETTINGS
@given(_pages())
def test_every_error_is_disclosed_verbatim_in_key_order(sr: SearchResult) -> None:
    g = _graph(run_crate.render(sr, now=_NOW))
    action = g["#search-action"]
    refs = action.get("error", [])
    assert ("error" in action) is bool(sr.errors)
    assert refs == [{"@id": f"#error-{n}"} for n in range(len(sr.errors))]
    disclosed = [(g[r["@id"]]["name"], g[r["@id"]]["value"]) for r in refs]
    assert disclosed == sorted(sr.errors.items())
    assert all(g[r["@id"]]["@type"] == "PropertyValue" for r in refs)


@_SETTINGS
@given(
    st.lists(_hit, max_size=3),
    st.lists(st.sampled_from(_NOTE_KEYS), max_size=5),
)
def test_a_run_note_never_names_a_source(hits: list[DataResource], notes: list[str]) -> None:
    sr = SearchResult(
        query="q", total=0, count=len(hits), results=hits, errors=dict.fromkeys(notes, "x")
    )
    action = _graph(run_crate.render(sr, now=_NOW))["#search-action"]
    assert action["sources_queried"] == sorted({h.source for h in hits})


@st.composite
def _failed_streams(draw: st.DrawFn) -> list[Any]:
    """Some of the streams the router really builds for a search, whatever its flags."""
    streams = router._source_streams(
        None,  # type: ignore[arg-type]  # the calls are only built, never awaited
        sources.ADAPTERS,
        expanded="snow leopard",
        plain="snow leopard",
        filters=draw(st.sampled_from([{}, {"kind": "dataset"}, {"kind": "study"}])),
        pushdown=draw(st.booleans()),
        plurals=draw(st.booleans()),
        title_tier=draw(st.booleans()),
        deposit_tier=draw(st.booleans()),
        plural_streams=draw(st.booleans()),
        any_words=draw(st.booleans()),
        vi=draw(st.none() | st.integers(0, 12)),
    )
    return draw(st.lists(st.sampled_from(streams), max_size=6, unique_by=lambda s: s.label))


@_SETTINGS
@given(_failed_streams(), st.lists(_hit, max_size=3), st.lists(st.sampled_from(_NOTE_KEYS)))
def test_every_failed_router_stream_names_its_source(
    failed: list[Any], hits: list[DataResource], notes: list[str]
) -> None:
    """Oracle: the router's own ``_Stream.source`` (``omics/sra`` names ``sra``), not
    ``run_crate``'s reading of the key. A failed stream of any shape the router builds
    (sub-database, title or deposits split, any-word fill, plurals, multi-query
    variant) names its source; a run note beside it names none."""
    errors = {s.label: "ReadTimeout: slow" for s in failed} | dict.fromkeys(notes, "note")
    sr = SearchResult(query="q", total=0, count=len(hits), results=hits, errors=errors)
    action = _graph(run_crate.render(sr, now=_NOW))["#search-action"]
    expected = {h.source for h in hits} | {s.source.rpartition("/")[2] for s in failed}
    assert action["sources_queried"] == sorted(expected)


@settings(_SETTINGS, max_examples=400)
@given(st.sampled_from(sorted(sources.ADAPTERS)) | _text, _text)
def test_failed_source_names_only_a_real_source(head: str, tail: str) -> None:
    """Any key at all: a name the crate could list is an adapter or one of its
    sub-databases, and reading a key never raises."""
    named = run_crate._failed_source(head + tail)
    assert named is None or named in _SOURCE_NAMES


# --- ontology expansions ----------------------------------------------------


@_SETTINGS
@given(_pages())
def test_only_the_axes_that_fired_are_echoed(sr: SearchResult) -> None:
    g = _graph(run_crate.render(sr, now=_NOW))
    fired = [field for field in _AXES if getattr(sr, field) is not None]
    axes = [field.removesuffix("_expansion") for field in fired]
    action = g["#search-action"]
    assert action.get("ontology_expansions", []) == [{"@id": f"#expansion-{a}"} for a in axes]
    assert ("ontology_expansions" in action) is bool(fired)
    assert sorted(k for k in g if k.startswith("#expansion-")) == sorted(
        f"#expansion-{a}" for a in axes
    )
    for field, axis in zip(fired, axes, strict=True):
        exp = getattr(sr, field)
        assert g[f"#expansion-{axis}"] == {
            "@id": f"#expansion-{axis}",
            "@type": "DefinedTerm",
            "name": exp.canonical_name,
            "termCode": getattr(exp, _ID_FIELD[field]),
            "alternateName": exp.synonyms,
            "axis": axis,
            "matched_input": exp.input,
        }
