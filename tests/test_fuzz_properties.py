"""Property-based fuzz of the public entry points (Hypothesis).

What an MCP client, the CLI or another adapter calls directly, driven with generated
input. The oracle is the package's own contract: a refusal is one of its own errors,
worded for the model (``DataAggregatorError`` and its leaves, the router's
"cannot route id" / "unknown source" ``ValueError``s, the licence check's "unknown use
intent"), never a bare ``KeyError``, ``TypeError`` or ``AttributeError`` from
whatever the input reached; and each documented invariant (round-trips, partitions,
order, bounds) holds.

Deterministic (``derandomize=True``, no example database) and bounded, so it is part of
the ordinary suite. No network: every adapter is driven through ``httpx.MockTransport``.

The upstream-body properties found four adapters whose readers read a body no ``check=``
had looked at: UniProt, DANDI and BioStudies (search and resolve) and CELLxGENE (search,
and resolve past its id). Each crash is pinned by name in that adapter's own
``_observed`` tests too, and ``test_expect_required`` now requires the ``check=``.
"""

from __future__ import annotations

import asyncio
import json
import logging
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from datetime import UTC, datetime
from typing import Any
from unittest import mock

import httpx
import pytest
from hypothesis import HealthCheck, example, given, settings
from hypothesis import strategies as st
from mcp import types

from data_aggregator_mcp import (
    _cursor,
    _http,
    _merge,
    _mirror,
    _ratelimit,
    biostudies,
    cellxgene,
    croissant,
    dandi,
    dossier,
    fair,
    license_compat,
    models,
    resources,
    ro_crate,
    router,
    server,
    uniprot,
)
from data_aggregator_mcp.errors import DataAggregatorError, NotFoundError, UpstreamUnavailableError
from data_aggregator_mcp.models import DataResource

# derandomize: the same examples every run, so a red run is a reproducible one and a green
# run on CI is the run a developer gets. The upstream-body tests carry a function-scoped
# fixture (the conftest's env isolation), which is the same for every example.
_FAST = settings(
    max_examples=150,
    derandomize=True,
    database=None,
    deadline=None,
    suppress_health_check=[HealthCheck.function_scoped_fixture, HealthCheck.too_slow],
)
_NOW = datetime(2026, 1, 2, 3, 4, 5, tzinfo=UTC)
_text = st.text(max_size=24)


async def _no_sleep(*_a: object, **_k: object) -> None:
    return None


@contextmanager
def _answering(status: int, body: bytes) -> Iterator[httpx.AsyncClient]:
    """A client every request of which gets ``status`` and ``body``; retry backoff off."""
    transport = httpx.MockTransport(
        lambda _r: httpx.Response(
            status, content=body, headers={"content-type": "application/json"}
        )
    )
    with mock.patch.object(_http.asyncio, "sleep", _no_sleep):
        _ratelimit.reset()
        router._RESOLVE_CACHE.clear()
        yield httpx.AsyncClient(transport=transport)


# --- upstream bodies ------------------------------------------------------------------
#
# A JSON body built from the keys the adapter reads, at any depth and of any JSON type,
# so the generator reaches the fields `_normalize` reads (and the types it does not).


def _bodies(keys: list[str], texts: list[str]) -> st.SearchStrategy[Any]:
    leaf = (
        st.none()
        | st.booleans()
        | st.integers(-2, 3)
        | st.sampled_from(texts)
        | st.text(max_size=6)
    )
    return st.recursive(
        leaf,
        lambda inner: (
            st.lists(inner, max_size=3)
            | st.dictionaries(st.sampled_from(keys), inner, max_size=len(keys))
        ),
        max_leaves=20,
    )


_CXG = "af893e86-8e9f-41f1-a474-ef05359b1fb7"

# Per adapter: the keys its search and resolve readers read, at every level, and text
# values its ids and dates take (so a generated body names the record it was asked for).
_VOCAB: dict[Any, tuple[list[str], list[str]]] = {
    uniprot: (
        [
            *("results", "primaryAccession", "uniProtkbId", "entryType"),
            *("proteinDescription", "recommendedName", "submissionNames", "fullName", "value"),
            *("organism", "scientificName", "taxonId", "genes", "geneName"),
            *("entryAudit", "lastAnnotationUpdateDate"),
            *("inactiveReason", "inactiveReasonType", "deletedReason", "mergeDemergeTo"),
        ],
        ["P01308", "Inactive", "UniProtKB reviewed (Swiss-Prot)", "2026-06-10"],
    ),
    dandi: (
        [
            *("count", "results", "identifier", "created", "modified"),
            *("most_recent_published_version", "draft_version", "name", "version"),
            *("metadata", "doi", "license", "url", "contributor", "roleName"),
            *("asset_id", "path", "size", "digest", "dandi:sha2-256"),
        ],
        ["000004", "2020-03-16T21:48:04Z", "draft", "dcite:Author"],
    ),
    biostudies: (
        [
            *("hits", "totalHits", "accession", "title", "release_date", "views"),
            *("accno", "attributes", "name", "value", "section", "subsections"),
            *("type", "files", "links", "url", "path", "size"),
        ],
        ["S-BSST1", "Title", "Publication", "File List", "a.tif", "2021-01-02"],
    ),
    cellxgene: (
        [
            *("collection_id", "name", "description", "doi", "consortia", "collection_url"),
            *("published_at", "revised_at", "publisher_metadata", "authors", "family"),
            *("given", "published_year", "links", "link_url", "link_type", "datasets"),
            *("title", "dataset_id", "organism", "tissue", "disease", "assay", "label"),
            *("assets", "url", "filetype", "filesize"),
        ],
        [_CXG, "coral reef", "H5AD", "https://d/a.h5ad", "2021-05-06T16:41:21+00:00"],
    ),
}
# The key a search page lists its rows under (CELLxGENE answers the list itself), and
# the key and value a record names itself by.
_ROWS = {uniprot: "results", dandi: "results", biostudies: "hits"}
_NAMED = {
    uniprot: ("primaryAccession", "P01308"),
    dandi: ("identifier", "000004"),
    biostudies: ("accno", "S-BSST1"),
    cellxgene: ("collection_id", _CXG),
}


def _named(module: Any, values: st.SearchStrategy[Any]) -> st.SearchStrategy[dict]:
    """An object naming the record (so the reader goes past its first test), with any
    of the other keys the adapter reads."""
    keys = _VOCAB[module][0]
    key, value = _NAMED[module]
    fixed = {key: st.just(value)}
    if module is cellxgene:
        fixed["name"] = st.just("coral reef")  # what the search query matches
    return st.fixed_dictionaries(fixed, optional={k: values for k in keys if k not in fixed})


def _search_case(module: Any) -> st.SearchStrategy[tuple[Any, Any]]:
    """Mostly a well-shaped page (rows that are objects, as the reader expects), so the
    rows reach ``_normalize``; sometimes any body at all."""
    keys, texts = _VOCAB[module]
    values = _bodies(keys, texts)
    rows = st.lists(_named(module, values) | values, max_size=3)
    if module is cellxgene:
        page: st.SearchStrategy[Any] = rows
    else:
        page = st.fixed_dictionaries(
            {_ROWS[module]: rows}, optional={k: values for k in keys if k != _ROWS[module]}
        )
    return st.tuples(st.just(module), page | values)


def _resolve_case(module: Any) -> st.SearchStrategy[tuple[Any, Any]]:
    values = _bodies(*_VOCAB[module])
    return st.tuples(st.just(module), _named(module, values) | values)


_SEARCH_CASES = st.one_of([_search_case(m) for m in _VOCAB])
_RESOLVE_CASES = st.one_of([_resolve_case(m) for m in _VOCAB])
_RESOLVE_ID = {m: f"{m.__name__.rpartition('.')[2]}:{v}" for m, (_k, v) in _NAMED.items()}


def _source(module: Any) -> str:
    return module.__name__.rpartition(".")[2]


def _names_a_record(r: object, module: Any) -> bool:
    """A record of this source whose id names one: ``<source>:<local id>``, the local id
    not empty (``DataResource.id`` is "source-prefixed canonical"; ``biostudies:``
    can be neither resolved nor cited). Not the id asked for: upstreams canonicalise."""
    prefix = f"{_source(module)}:"
    return (
        isinstance(r, DataResource)
        and r.source == _source(module)
        and r.id.startswith(prefix)
        and bool(r.id.removeprefix(prefix).strip())
    )


@_FAST
@given(_SEARCH_CASES, st.integers(0, 30))
# The crashes this property found, pinned: one shape per adapter.
@example(case=(uniprot, {"results": [{}]}), offset=0)
@example(case=(dandi, {"count": 1, "results": [1]}), offset=0)
@example(case=(biostudies, {"hits": {"x": 1}}), offset=0)
@example(case=(biostudies, {"hits": [{"title": "t"}]}), offset=0)  # read as "biostudies:"
@example(
    case=(cellxgene, [{"collection_id": _CXG, "name": "coral reef", "consortia": 1}]), offset=0
)
def test_a_search_page_is_records_or_an_outage(case: tuple[Any, Any], offset: int) -> None:
    """Whatever a 200 holds, ``search`` answers ``(int, [DataResource])`` of its own source,
    or raises ``UpstreamUnavailableError`` (retried, then named), never a bare error out
    of ``_normalize``."""
    module, body = case
    with _answering(200, json.dumps(body).encode()) as client:

        async def go() -> tuple[int, list[DataResource]]:
            async with client:
                return await module.search(client, "coral reef", size=10, offset=offset)

        try:
            total, recs = asyncio.run(go())
        except UpstreamUnavailableError as err:
            assert "returned an unparseable 200 body" in str(err), err
            return
    assert type(total) is int
    assert all(_names_a_record(r, module) for r in recs), recs
    assert len(recs) <= 10


@_FAST
@given(_RESOLVE_CASES)
@example(case=(uniprot, {}))
@example(case=(dandi, {"identifier": "000004", "most_recent_published_version": ["v"]}))
@example(case=(biostudies, {"accno": "S-BSST1", "section": 1}))
@example(case=(biostudies, {}))  # read as the record "biostudies:"
@example(case=(cellxgene, {"collection_id": _CXG, "publisher_metadata": [1]}))
def test_a_resolved_body_is_a_record_a_refusal_or_an_outage(case: tuple[Any, Any]) -> None:
    """``resolve`` of a well-formed id, whatever every 200 holds (the detail and, for
    DANDI and BioStudies, the calls that follow it): the record, the adapter's own
    ``NotFoundError`` (a UniProt inactive stub, a DANDI detail naming no dandiset), or an
    ``UpstreamUnavailableError``; never a bare error out of a reader."""
    module, body = case
    with _answering(200, json.dumps(body).encode()) as client:

        async def go() -> DataResource:
            async with client:
                return await module.resolve(client, _RESOLVE_ID[module])

        try:
            rec = asyncio.run(go())
        except (NotFoundError, UpstreamUnavailableError):
            return
    assert _names_a_record(rec, module), rec


def test_the_upstream_body_properties_accept_a_real_record() -> None:
    """Positive control for the two properties above: a well-formed page and record of
    each source are read as records, so "an outage" is not the only answer they see."""
    pages = {
        uniprot: {"results": [{"primaryAccession": "P01308", "organism": {"taxonId": 9606}}]},
        dandi: {"count": 1, "results": [{"identifier": "000004", "draft_version": {"name": "n"}}]},
        biostudies: {"hits": [{"accession": "S-BSST1", "title": "t"}], "totalHits": 1},
        cellxgene: [{"collection_id": _CXG, "name": "coral reef", "datasets": []}],
    }
    # One body answers every call a resolve makes (DANDI's detail, info and assets).
    records = {
        uniprot: {"primaryAccession": "P01308"},
        dandi: {"identifier": "000004", "results": []},
        biostudies: {"accno": "S-BSST1", "section": {"attributes": [{"name": "Title"}]}},
        cellxgene: {"collection_id": _CXG, "datasets": [{"assets": [{"url": "https://d/a"}]}]},
    }
    for module in _VOCAB:
        with _answering(200, json.dumps(pages[module]).encode()) as client:

            async def search(m: Any = module, c: httpx.AsyncClient = client) -> Any:
                async with c:
                    return await m.search(c, "coral reef", size=10)

            total, recs = asyncio.run(search())
        assert (total, len(recs)) == (1, 1), _source(module)
        with _answering(200, json.dumps(records[module]).encode()) as client:

            async def resolve(m: Any = module, c: httpx.AsyncClient = client) -> Any:
                async with c:
                    return await m.resolve(c, _RESOLVE_ID[m])

            assert asyncio.run(resolve()).id == _RESOLVE_ID[module]


# --- the MCP tool layer -----------------------------------------------------------------

_OWN_VALUE_ERRORS = ("cannot route id ", "unknown source ", "unknown use intent ")
_ID = st.one_of(
    _text,
    # no NCBI id (geo:, pubmed:): its pacing costs ~0.4 s a resolve
    st.sampled_from(["zenodo:1", "datacite:10.1/x", "hf:a/b", "uniprot:P01308", "dandi:000004"]),
)
_RECORDS = st.builds(
    DataResource,
    id=_ID,
    source=st.sampled_from(["zenodo", "datacite", "omics", "uniprot", "dryad", ""]),
    kind=st.sampled_from(["dataset", "study", "publication", "other"]),
    title=_text,
    creators=st.lists(st.builds(models.Creator, name=_text), max_size=2),
    year=st.none() | st.integers(-5, 3000),
    doi=st.none() | _text | st.just("10.5281/zenodo.1"),
    license=st.none() | _text | st.sampled_from(["CC-BY-4.0", "cc0", "MIT", "CC-BY-NC-4.0"]),
    access=st.none() | st.sampled_from(["open", "restricted", "embargoed"]),
    files=st.lists(
        st.builds(
            models.FileEntry,
            name=_text,
            size=st.none() | st.integers(-1, 10**10),
            url=st.none() | _text | st.just("https://example.org/a.csv"),
            checksum=st.none() | _text | st.just("md5:0cc175b9c0f1b6a831c399e269772661"),
        ),
        max_size=3,
    ),
    links=st.lists(
        st.builds(
            models.Link,
            rel=st.sampled_from(["is_new_version_of", "has_version", "is_supplement_to"]),
            target_id=_text,
        ),
        max_size=2,
    ),
    accessions=st.lists(_text, max_size=2),
    identifiers=st.dictionaries(st.sampled_from(["doi", "pmid", "pmcid"]), _text, max_size=2),
    last_updated=st.none() | _text,
)
_INTENTS = sorted(license_compat.INTENTS)
_CALLS = st.one_of(
    # sources is always given: a search of every source paces NCBI (~1.6 s a call).
    st.fixed_dictionaries(
        {
            "query": _text,
            "sources": st.lists(
                st.sampled_from(["uniprot", "dandi", "biostudies", "x"]), min_size=1, max_size=3
            ),
        },
        optional={
            "size": st.integers(1, 50),
            "published_after": st.integers(-(10**6), 10**6),
            "published_before": st.integers(-(10**6), 10**6),
            "cursor": _text,
        },
    ).map(lambda a: ("search", a)),
    st.fixed_dictionaries(
        {"id": _ID},
        optional={
            "cite": _text | st.sampled_from(["apa", "bibtex", "csl-json"]),
            "format": st.sampled_from(["croissant", "ro-crate", "provenance"]),
            "trust": st.booleans(),
            "fair": st.booleans(),
            "use": _text | st.sampled_from(_INTENTS),
        },
    ).map(lambda a: ("resolve", a)),
    st.fixed_dictionaries(
        {"id": _ID},
        optional={"files": _text, "max_bytes": st.integers(-1, 10**10), "force": st.booleans()},
    ).map(lambda a: ("fetch", a)),
    st.fixed_dictionaries(
        {"op": st.sampled_from(["schema", "preview", "head", "sql", "peek"]), "id": _ID},
        optional={"file": _text, "query": _text, "n": st.integers(1, 10**6)},
    ).map(lambda a: ("operate", a)),
    st.fixed_dictionaries({"ids": st.lists(_ID, min_size=2, max_size=10)}).map(
        lambda a: ("relate", a)
    ),
)


# What every upstream answers in one example: not found, or a 200 that is no record of
# any source (an empty object; rows that are not records, under the keys the UniProt,
# DANDI and BioStudies searches read).
_NO_RECORD = (200, b'{"results": [1, {}], "hits": {"x": 1}, "count": 1}')
_UPSTREAM = st.sampled_from([(404, b"{}"), (200, b"{}"), _NO_RECORD])
_OWN_ERRORS = {c.__name__ for c in (DataAggregatorError, *DataAggregatorError.__subclasses__())}


_ANY_RECORD = DataResource(id="zenodo:1", source="zenodo", kind="dataset", title="t")


@_FAST
@given(_CALLS, _RECORDS, st.booleans(), _UPSTREAM)
# The crashes this property found, pinned: generated calls reach them only by chance.
@example(
    call=("search", {"query": "coral", "sources": ["uniprot", "dandi", "biostudies"]}),
    record=_ANY_RECORD,
    fake_resolve=False,
    upstream=_NO_RECORD,
)
@example(
    call=("resolve", {"id": "uniprot:P01308"}),
    record=_ANY_RECORD,
    fake_resolve=False,
    upstream=(200, b"{}"),
)
def test_every_tool_refusal_is_the_packages_own(
    tmp_path: Any,
    call: tuple[str, dict[str, Any]],
    record: DataResource,
    fake_resolve: bool,
    upstream: tuple[int, bytes],
) -> None:
    """``_call_tool`` with schema-valid arguments, against an upstream that answers
    ``upstream``, and (half the time) a resolver that hands back a generated record:
    every failure that reaches the wire is one of the package's own refusals, and so is
    every source a search reports as failed. A leaked ``KeyError`` reaches the model as
    nothing but the key."""
    name, args = call
    if name == "fetch":
        args = {**args, "dest": str(tmp_path)}  # never let generated input pick a path
    if name == "operate":
        args = {k: v for k, v in args.items() if k != "query"} | (
            {"query": "SELECT 1"} if args["op"] == "sql" else {}
        )
    failures: list[logging.LogRecord] = []

    async def resolved(_client: object, _rid: str) -> DataResource:
        return record

    class _Collect(logging.Handler):
        def emit(self, rec: logging.LogRecord) -> None:
            failures.append(rec)

    collect = _Collect(level=logging.WARNING)
    server.logger.addHandler(collect)
    try:
        with _answering(*upstream) as client, _patched_io(fake_resolve, resolved):

            async def go() -> types.CallToolResult:
                async with client:
                    server._SHARED_CLIENT = client
                    try:
                        return await server._call_tool(
                            None, types.CallToolRequestParams(name=name, arguments=args)
                        )
                    finally:
                        server._SHARED_CLIENT = None

            out = asyncio.run(go())
    finally:
        server.logger.removeHandler(collect)
    assert isinstance(out, types.CallToolResult)
    for rec in failures:
        if not rec.getMessage().startswith(f"tool {name} failed: "):
            continue
        kind, exc = rec.args[1], rec.args[2]  # ("tool %s failed: %s: %s", name, kind, exc)
        if kind == "ValueError":
            assert str(exc).startswith(_OWN_VALUE_ERRORS), rec.getMessage()
        else:
            assert isinstance(exc, DataAggregatorError) or kind == "MCPError", rec.getMessage()
    if out.is_error:
        assert out.content[0].text, "an error result carries its reason"
    elif name == "search":
        # The router records a failed source as "<ExceptionType>: <message>".
        for label, note in out.structured_content["errors"].items():
            kind = note.partition(": ")[0]
            if kind.isidentifier() and kind.endswith("Error"):
                assert kind in _OWN_ERRORS, (label, note)


@contextmanager
def _patched_io(on: bool, resolved: Callable[..., Any]) -> Iterator[None]:
    """Replace ``router.resolve`` with ``resolved`` when ``on``; operate's own I/O is a
    stub either way (DuckDB downloads its httpfs extension, which is network)."""

    async def table(*_a: object, **_k: object) -> dict:
        return {"columns": [], "rows": []}

    from data_aggregator_mcp import duckquery, operate, tabular

    with (
        mock.patch.object(router, "resolve", resolved) if on else _nothing(),
        mock.patch.object(operate, "_source_size", lambda _url: 10),
        mock.patch.object(duckquery, "run_head", table),
        mock.patch.object(duckquery, "run_sql", table),
        mock.patch.object(duckquery, "run_peek", table),
        mock.patch.object(tabular, "schema", table),
        mock.patch.object(tabular, "preview", table),
    ):
        yield


@contextmanager
def _nothing() -> Iterator[None]:
    yield


# --- pure entry points ------------------------------------------------------------------


@_FAST
@given(_RECORDS)
def test_every_export_renders_any_record_as_json(record: DataResource) -> None:
    """resolve's ``fair``, ``format=croissant|ro-crate|provenance`` on any record: a JSON
    document, and FAIR scores inside 0..100."""
    scores = fair.assess(record)
    for value in (
        scores.score,
        scores.findable,
        scores.accessible,
        scores.interoperable,
        scores.reusable,
    ):
        assert 0 <= value <= 100
    for doc in (
        croissant.render(record),
        ro_crate.render(record, created=_NOW),
        dossier.render(record, now=_NOW),
    ):
        assert isinstance(doc, dict)
        json.dumps(doc)


@_FAST
@given(st.none() | _text, st.sampled_from(_INTENTS), st.none() | _text)
def test_a_licence_verdict_for_any_licence_text(
    licence: str | None, use: str, default: str | None
) -> None:
    """``check`` is pure and total over licence text: a verdict, the stated licence
    verbatim, and the same verdict twice."""
    verdict = license_compat.check(licence, use, source_default=default)
    assert verdict.verdict in ("ALLOW", "REVIEW", "DENY")
    assert verdict.use == use
    if licence and licence.strip():
        assert verdict.license_raw == licence
    assert license_compat.check(licence, use, source_default=default) == verdict


@_FAST
@given(_text.filter(lambda u: u not in license_compat.INTENTS))
def test_an_unknown_intent_is_refused_by_name(use: str) -> None:
    with pytest.raises(ValueError, match=r"^unknown use intent ") as err:
        license_compat.check("CC-BY-4.0", use)
    assert repr(use) in str(err.value)
    assert license_compat.check("CC-BY-4.0", "commercial").verdict == "ALLOW"  # control


@_FAST
@given(st.text(min_size=1, max_size=40))
def test_a_record_uri_round_trips_any_id(rid: str) -> None:
    """``dataresource://record/{id}``: ``parse_record_id(record_uri(id)) == id`` for every
    non-empty id, and no record URI is the catalog."""
    uri = resources.record_uri(rid)
    assert resources.parse_record_id(uri) == rid
    assert resources.is_catalog(uri) is False
    assert resources.is_catalog(resources.CATALOG_URI) is True  # control


_CURSOR_KEYS = ["q", "size", "offsets", "ahead", "eq", "sources", "filters", "variants", "fg"]
_JSON = st.recursive(
    st.none() | st.booleans() | st.integers(-3, 3) | _text,
    lambda inner: st.lists(inner, max_size=3) | st.dictionaries(_text, inner, max_size=3),
    max_leaves=10,
)


@_FAST
@given(st.dictionaries(st.sampled_from(_CURSOR_KEYS), _JSON, max_size=len(_CURSOR_KEYS)))
def test_a_cursor_decodes_to_what_was_encoded_or_is_refused(state: dict[str, Any]) -> None:
    """``decode(encode(state))`` is ``state`` or a ``ValidationError``; never another error."""
    token = _cursor.encode(state)
    try:
        assert _cursor.decode(token) == state
    except DataAggregatorError as err:
        assert str(err).startswith("[ValidationError] invalid or corrupt cursor: ")


@_FAST
@given(st.text(max_size=60))
def test_any_cursor_text_is_decoded_or_refused(token: str) -> None:
    try:
        _cursor.decode(token)
    except DataAggregatorError as err:
        assert str(err).startswith("[ValidationError] invalid or corrupt cursor: ")
    good = _cursor.encode({"q": "x", "size": 1, "offsets": {}})
    assert _cursor.decode(good) == {"q": "x", "size": 1, "offsets": {}}  # control


@_FAST
@given(st.lists(st.lists(st.integers(), max_size=5), max_size=5))
def test_interleave_keeps_every_item_and_each_lists_order(lists: list[list[int]]) -> None:
    tagged = [[(n, i, v) for i, v in enumerate(lst)] for n, lst in enumerate(lists)]
    out = _merge.interleave(tagged)
    assert sorted(out) == sorted(x for lst in tagged for x in lst)
    for n, lst in enumerate(tagged):
        assert [x for x in out if x[0] == n] == lst


def _mirror_rows() -> st.SearchStrategy[list[DataResource]]:
    row = st.tuples(
        st.sampled_from(["zenodo", "datacite", "dataone", "figshare"]),
        st.sampled_from(["A study", "a  STUDY", "Other"]),
        st.sampled_from([None, "Smith, J", "Doe"]),
        st.sampled_from([None, 2020, 2021]),
        st.lists(st.sampled_from(["md5:aa", "md5:bb", "sha256:cc"]), max_size=2),
        st.sampled_from([None, "10.1/x", "10.1/y"]),
    )

    def build(rows: list[tuple]) -> list[DataResource]:
        return [
            DataResource(
                id=f"{src}:{i}",
                source=src,
                kind="dataset",
                title=title,
                creators=[models.Creator(name=a)] if a else [],
                year=year,
                doi=doi,
                files=[models.FileEntry(name=f"f{k}", checksum=c) for k, c in enumerate(sums)],
            )
            for i, (src, title, a, year, sums, doi) in enumerate(rows)
        ]

    return st.lists(row, max_size=7).map(build)


def _groups(out: list[DataResource]) -> set[frozenset[str]]:
    return {frozenset([o.id, *(m.id for m in o.mirrors)]) for o in out}


@_FAST
@given(_mirror_rows(), st.randoms(use_true_random=False))
def test_collapse_mirrors_partitions_its_input(rows: list[DataResource], rnd: Any) -> None:
    """Its docstring, as properties: every record comes out once (a survivor or one of its
    mirrors), a group holds at most one record per source, survivors come in the order of
    their group's earliest record, and the groups do not depend on the input order."""
    out = _mirror.collapse_mirrors(rows)
    members = [[o.id, *(m.id for m in o.mirrors)] for o in out]
    assert sorted(i for g in members for i in g) == sorted(r.id for r in rows)
    for o in out:
        sources = [o.source, *(m.source for m in o.mirrors)]
        assert len(sources) == len(set(sources))
    position = {r.id: n for n, r in enumerate(rows)}
    firsts = [min(position[i] for i in g) for g in members]
    assert firsts == sorted(firsts)
    shuffled = list(rows)
    rnd.shuffle(shuffled)
    assert _groups(_mirror.collapse_mirrors(shuffled)) == _groups(out)
