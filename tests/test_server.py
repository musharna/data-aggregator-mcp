from __future__ import annotations

import httpx
import pytest
from mcp import types
from pytest_httpx import HTTPXMock

from data_aggregator_mcp import fair as fair_mod
from data_aggregator_mcp import server
from data_aggregator_mcp.errors import FetchNotSupportedError
from data_aggregator_mcp.models import Creator, DataResource, FileEntry, Link, TrustSignals
from tests._title_split import half_urls, mock_halves


def test_catalog_exposes_core_tools() -> None:
    names = {t.name for t in server.TOOLS}
    assert names == {"search", "resolve", "fetch", "list_sources", "operate", "relate"}


def test_list_sources_reports_zenodo() -> None:
    out = server._SOURCES
    assert any(s["name"] == "zenodo" and s["layer"] == "archives" for s in out)


def test_list_sources_reports_datacite() -> None:
    out = server._SOURCES
    assert any(s["name"] == "datacite" and s["layer"] == "archives" for s in out)


def test_hf_is_fetchable() -> None:
    assert server._is_fetchable("hf:owner/name") is True


async def test_list_sources_includes_huggingface() -> None:
    out = await server._dispatch("list_sources", {})
    names = {s["name"] for s in out["sources"]}
    assert "huggingface" in names


def test_search_tool_exposes_sources_param() -> None:
    tool = next(t for t in server.TOOLS if t.name == "search")
    assert "sources" in tool.input_schema["properties"]


async def test_dispatch_search_routes_to_zenodo(httpx_mock: HTTPXMock) -> None:
    mock_halves(httpx_mock, "zenodo", "rice")
    mock_halves(httpx_mock, "datacite", "rice")
    out = await server._dispatch("search", {"query": "rice", "sources": ["zenodo", "datacite"]})
    assert out["query"] == "rice"
    assert out["total"] == 0
    assert out["results"] == []


async def test_dispatch_search_merges_and_surfaces_errors(httpx_mock: HTTPXMock) -> None:
    mock_halves(
        httpx_mock,
        "zenodo",
        "rice",
        json={
            "hits": {
                "total": 1,
                "hits": [
                    {
                        "id": 9,
                        "doi": "10.5281/zenodo.9",
                        "metadata": {
                            "title": "z",
                            "resource_type": {"type": "dataset"},
                            "publication_date": "2024-01-01",
                        },
                        "files": [],
                    }
                ],
            }
        },
    )
    for url in half_urls("datacite", "rice"):
        httpx_mock.add_response(url=url, status_code=500, is_reusable=True)
    out = await server._dispatch("search", {"query": "rice", "sources": ["zenodo", "datacite"]})
    assert out["count"] == 1
    assert "datacite" in out["errors"]


async def test_dispatch_fetch_fails_loud_for_unsupported_datacite_repo(monkeypatch) -> None:

    async def fake_resolve(client, fid):
        return DataResource(id=fid, source="mendeley", kind="dataset", title="t", doi="10.x/y")

    monkeypatch.setattr("data_aggregator_mcp.router.resolve", fake_resolve)
    with pytest.raises(FetchNotSupportedError):
        await server._dispatch("fetch", {"id": "datacite:10.17632/abc"})


async def test_dispatch_list_sources() -> None:
    out = await server._dispatch("list_sources", {})
    assert "sources" in out


async def test_list_sources_reports_semantic_rank_available(monkeypatch) -> None:
    # E1: agents can learn whether rank=semantic is live before spending a search call.
    monkeypatch.delenv("EMBEDDING_API_BASE", raising=False)
    out = await server._dispatch("list_sources", {})
    assert out["semantic_rank_available"] is False
    monkeypatch.setenv("EMBEDDING_API_BASE", "https://emb.example/v1")
    out2 = await server._dispatch("list_sources", {})
    assert out2["semantic_rank_available"] is True


def test_list_sources_includes_dataone_and_omicsdi():
    by_name = {s["name"]: s for s in server._SOURCES}
    assert "dataone" in by_name and "omicsdi" in by_name
    d1 = by_name["dataone"]
    assert d1["layer"] == "archives" and d1["fetchable"] is True
    assert "md5" in d1["fetchable_notes"].lower() or "sha" in d1["fetchable_notes"].lower()
    od = by_name["omicsdi"]
    assert od["layer"] == "omics" and od["fetchable"] == "per-repo"
    assert "id_example" in d1 and "id_example" in od


async def _representative_tool_outputs(monkeypatch, tmp_path) -> dict[str, dict]:
    """Drive every tool through ``server._dispatch`` (the real handler, not a model
    constructor) with its upstreams faked, and return the dicts the wire would carry."""
    import types as pytypes

    from data_aggregator_mcp import router
    from data_aggregator_mcp.models import FetchResult

    rec = DataResource(
        id="zenodo:1",
        source="zenodo",
        kind="dataset",
        title="t",
        year=2024,
        doi="10.5281/zenodo.1",
        creators=[Creator(name="A. Author")],
        license="cc-by-4.0",
        files=[FileEntry(name="a.csv", url="https://x.example/a.csv", checksum="md5:00")],
        links=[Link(rel="is_supplement_to", target_id="datacite:10.1/y")],
    )

    async def fake_search(client, q, *, size=10, offset=0):
        return 1, [rec][offset : offset + size]

    async def fake_resolve(client, rid):
        return rec.model_copy(update={"id": rid})

    monkeypatch.setattr(
        router,
        "_ADAPTERS",
        {"zenodo": pytypes.SimpleNamespace(search=fake_search, PREFIXES=frozenset({"zenodo"}))},
    )
    monkeypatch.setattr(router, "resolve", fake_resolve)

    async def fake_fetch(client, resource, **kw):
        return FetchResult(paths=[str(tmp_path / "a.csv")], bytes=1)

    monkeypatch.setattr("data_aggregator_mcp.fetch.fetch_files", fake_fetch)
    return {
        "search": await server._dispatch("search", {"query": "q", "sources": ["zenodo"]}),
        "resolve": await server._dispatch("resolve", {"id": "zenodo:1"}),
        "fetch": await server._dispatch("fetch", {"id": "zenodo:1"}),
        "list_sources": await server._dispatch("list_sources", {}),
        "relate": await server._dispatch("relate", {"ids": ["zenodo:1", "zenodo:2"]}),
    }


async def test_all_tool_outputs_validate_against_schemas(monkeypatch, tmp_path) -> None:
    """Every tool that DECLARES an outputSchema: its real handler output validates
    against that declared schema — the same check ``_call_tool`` runs on the wire.

    The previous version only constructed the pydantic models, so it could not fail
    on a schema/output mismatch (it never looked at a schema)."""
    import jsonschema

    outputs = await _representative_tool_outputs(monkeypatch, tmp_path)
    declared = {t.name: t.output_schema for t in server.TOOLS if t.output_schema is not None}
    # A tool that grows an outputSchema without a representative output here fails.
    assert set(declared) == set(outputs), (set(declared), set(outputs))
    for name, schema in declared.items():
        jsonschema.validate(instance=outputs[name], schema=schema)

    # Negative control: the same validator rejects a planted type mismatch in a real
    # output, so the loop above is capable of failing.
    planted = {**outputs["search"], "total": "not-an-int"}
    with pytest.raises(jsonschema.ValidationError):
        jsonschema.validate(instance=planted, schema=declared["search"])


def test_list_sources_reports_omics() -> None:
    out = server._SOURCES
    assert any(s["name"] == "omics" and s["layer"] == "omics" for s in out)


async def test_dispatch_fetch_fails_loud_for_bioproject_id() -> None:
    # BioProject stays files=[] and is NOT allowlisted (discovery-only). SRA is now
    # fetchable, so the gate coverage moves to a still-non-fetchable omics id.
    with pytest.raises(FetchNotSupportedError, match="no wired fetch backend"):
        await server._dispatch("fetch", {"id": "bioproject:PRJNA111"})


async def test_list_sources_reports_literature() -> None:
    out = await server._dispatch("list_sources", {})
    names = {s["name"] for s in out["sources"]}
    assert "literature" in names
    lit = next(s for s in out["sources"] if s["name"] == "literature")
    assert lit["layer"] == "literature"
    assert lit["kinds"] == ["publication"]


async def test_dispatch_fetch_fails_loud_for_paywalled_literature_id(monkeypatch) -> None:
    # Literature ids now pass the cheap pre-gate (OA full text is fetchable), so the
    # fail-loud moves post-resolve: a paywalled / non-OA paper resolves with files=[]
    # and is rejected by _ensure_fulltext_available rather than silently empty.

    async def fake_resolve(client, fid):
        return DataResource(id=fid, source="pubmed", kind="publication", title="t")

    monkeypatch.setattr("data_aggregator_mcp.router.resolve", fake_resolve)
    with pytest.raises(FetchNotSupportedError, match="open-access full text"):
        await server._dispatch("fetch", {"id": "pubmed:34320281"})


async def test_list_sources_exposes_fetchable_and_examples() -> None:
    from data_aggregator_mcp import server

    out = await server._dispatch("list_sources", {})
    by_name = {s["name"]: s for s in out["sources"]}
    assert by_name["zenodo"]["fetchable"] is True
    assert "id_example" in by_name["omics"]
    assert "organism" in by_name["omics"]["filters_supported"]
    # sub-source fetchability is described for the multiplexed sources
    assert "dryad" in by_name["datacite"]["fetchable_notes"].lower()


def test_search_tool_exposes_organism_param() -> None:
    tool = next(t for t in server.TOOLS if t.name == "search")
    assert "organism" in tool.input_schema["properties"]


def test_search_tool_exposes_disease_param() -> None:
    tool = next(t for t in server.TOOLS if t.name == "search")
    assert "disease" in tool.input_schema["properties"]


def test_search_tool_exposes_tissue_param() -> None:
    tool = next(t for t in server.TOOLS if t.name == "search")
    assert "tissue" in tool.input_schema["properties"]


def test_search_tool_exposes_chemical_param() -> None:
    tool = next(t for t in server.TOOLS if t.name == "search")
    prop = tool.input_schema["properties"]
    assert "chemical" in prop
    assert prop["chemical"]["type"] == "string"


def test_search_tool_exposes_assay_param() -> None:
    tool = next(t for t in server.TOOLS if t.name == "search")
    prop = tool.input_schema["properties"]
    assert "assay" in prop
    assert prop["assay"]["type"] == "string"


async def test_dispatch_search_passes_tissue_to_router(monkeypatch) -> None:
    from data_aggregator_mcp.models import SearchResult, TissueExpansion

    captured = {}

    async def fake_search_page(client, **kwargs):
        captured.update(kwargs)
        return SearchResult(
            query=kwargs.get("query"),
            total=0,
            count=0,
            results=[],
            errors={},
            tissue_expansion=TissueExpansion(
                input="liver",
                uberon_id="UBERON:0002107",
                canonical_name="liver",
                synonyms=["iecur", "jecur"],
            ),
        )

    monkeypatch.setattr("data_aggregator_mcp.router.search_page", fake_search_page)
    out = await server._dispatch("search", {"query": "rna", "tissue": "liver"})
    assert captured["tissue"] == "liver"
    assert out["tissue_expansion"]["uberon_id"] == "UBERON:0002107"


async def test_dispatch_search_passes_chemical_to_router(monkeypatch) -> None:
    from data_aggregator_mcp.models import ChemicalExpansion, SearchResult

    captured = {}

    async def fake_search_page(client, **kwargs):
        captured.update(kwargs)
        return SearchResult(
            query=kwargs.get("query"),
            total=0,
            count=0,
            results=[],
            errors={},
            chemical_expansion=ChemicalExpansion(
                input="caffeine",
                chebi_id="CHEBI:27732",
                canonical_name="caffeine",
                synonyms=["theine"],
            ),
        )

    monkeypatch.setattr("data_aggregator_mcp.router.search_page", fake_search_page)
    out = await server._dispatch("search", {"query": "rna", "chemical": "caffeine"})
    assert captured["chemical"] == "caffeine"
    assert out["chemical_expansion"]["chebi_id"] == "CHEBI:27732"


async def test_dispatch_search_passes_assay_to_router(monkeypatch) -> None:
    from data_aggregator_mcp.models import AssayExpansion, SearchResult

    captured = {}

    async def fake_search_page(client, **kwargs):
        captured.update(kwargs)
        return SearchResult(
            query=kwargs.get("query"),
            total=0,
            count=0,
            results=[],
            errors={},
            assay_expansion=AssayExpansion(
                input="ChIP-seq",
                edam_id="EDAM:topic_3169",
                canonical_name="ChIP-seq",
                synonyms=["ChIP-exo"],
            ),
        )

    monkeypatch.setattr("data_aggregator_mcp.router.search_page", fake_search_page)
    out = await server._dispatch("search", {"query": "rna", "assay": "ChIP-seq"})
    assert captured["assay"] == "ChIP-seq"
    assert out["assay_expansion"]["edam_id"] == "EDAM:topic_3169"


async def test_dispatch_search_passes_disease_to_router(monkeypatch) -> None:
    from data_aggregator_mcp.models import MeshExpansion, SearchResult

    captured = {}

    async def fake_search_page(client, **kwargs):
        captured.update(kwargs)
        return SearchResult(
            query=kwargs.get("query"),
            total=0,
            count=0,
            results=[],
            errors={},
            mesh_expansion=MeshExpansion(
                input="breast cancer",
                mesh_ui="D001943",
                canonical_name="Breast Neoplasms",
                synonyms=["Breast Cancer"],
            ),
        )

    monkeypatch.setattr("data_aggregator_mcp.router.search_page", fake_search_page)
    out = await server._dispatch("search", {"query": "rna", "disease": "breast cancer"})
    assert captured["disease"] == "breast cancer"
    assert out["mesh_expansion"]["mesh_ui"] == "D001943"


async def test_dispatch_search_passes_organism_to_router(monkeypatch) -> None:
    from data_aggregator_mcp.models import SearchResult

    captured = {}

    async def fake_search_page(client, **kwargs):
        captured.update(kwargs)
        return SearchResult(query=kwargs.get("query"), total=0, count=0, results=[], errors={})

    monkeypatch.setattr("data_aggregator_mcp.router.search_page", fake_search_page)
    out = await server._dispatch("search", {"query": "rna", "organism": "Zea mays"})
    assert captured["organism"] == "Zea mays"
    assert out["taxon_expansion"] is None


async def test_dispatch_resolve_renders_citation_when_cite_given(httpx_mock, monkeypatch) -> None:

    async def fake_resolve(client, fid):
        return DataResource(
            id="datacite:10.1038/x",
            source="datacite",
            kind="publication",
            title="t",
            doi="10.1038/x",
        )

    monkeypatch.setattr("data_aggregator_mcp.router.resolve", fake_resolve)
    httpx_mock.add_response(
        url="https://doi.org/10.1038/x",
        headers={"content-type": "application/x-bibtex"},
        text="@article{x}",
    )
    out = await server._dispatch("resolve", {"id": "datacite:10.1038/x", "cite": "bibtex"})
    assert out["citation"] == "@article{x}"
    assert out["errors"] == {}  # rendered: nothing to report


async def test_dispatch_resolve_names_a_citation_it_could_not_render(monkeypatch) -> None:
    """``citation: null`` read the same for a doi.org outage as for a format the DOI's
    agency does not serve; the reason now reaches the caller in ``errors["citation"]``,
    beside any the resolve itself recorded."""

    async def fake_resolve(client, fid):
        return DataResource(
            id="zenodo:1",
            source="zenodo",
            kind="dataset",
            title="t",
            errors={"superseded_by": "earlier"},
        )

    monkeypatch.setattr("data_aggregator_mcp.router.resolve", fake_resolve)
    out = await server._dispatch("resolve", {"id": "zenodo:1", "cite": "bibtex"})
    assert out["citation"] is None
    assert out["errors"] == {
        "superseded_by": "earlier",
        "citation": "format 'bibtex' needs a DOI; zenodo:1 has none",
    }


async def test_dispatch_resolve_no_cite_leaves_citation_none(monkeypatch) -> None:

    async def fake_resolve(client, fid):
        return DataResource(id="zenodo:1", source="zenodo", kind="dataset", title="t")

    monkeypatch.setattr("data_aggregator_mcp.router.resolve", fake_resolve)
    out = await server._dispatch("resolve", {"id": "zenodo:1"})
    assert out["citation"] is None


def test_resolve_tool_exposes_cite_param() -> None:
    tool = next(t for t in server.TOOLS if t.name == "resolve")
    assert "cite" in tool.input_schema["properties"]


def test_list_sources_advertises_filters_and_cursor() -> None:
    # Sources that support the full temporal+kind+cursor filter set.
    # Only zenodo and datacite filter years and kind upstream (derived from the adapters,
    # checked in test_sources). huggingface listed them and cursor by hand while serving
    # page 1 unfiltered; omics/literature page but filter after fetch.
    full = {"published_after", "published_before", "kind", "cursor"}
    by_name = {s["name"]: set(s["filters_supported"]) for s in server._SOURCES}
    assert {n for n, f in by_name.items() if full <= f} == {"zenodo", "datacite"}
    assert by_name["huggingface"].isdisjoint(full)
    assert "cursor" in by_name["omics"] and "cursor" in by_name["literature"]


def test_search_schema_exposes_pagination_and_filters() -> None:
    tool = next(t for t in server.TOOLS if t.name == "search")
    props = tool.input_schema["properties"]
    assert {"cursor", "published_after", "published_before", "kind"} <= set(props)
    assert props["kind"]["enum"] == [
        "dataset",
        "sequencing_run",
        "study",
        "publication",
        "software",
    ]


def test_search_schema_query_not_required() -> None:
    tool = next(t for t in server.TOOLS if t.name == "search")
    assert "query" not in tool.input_schema.get("required", [])


async def test_dispatch_threads_cursor(monkeypatch) -> None:
    from data_aggregator_mcp.models import SearchResult

    captured = {}

    async def fake_search_page(client, **kwargs):
        captured.update(kwargs)
        return SearchResult(query="q", total=0, count=0, results=[], errors={})

    monkeypatch.setattr("data_aggregator_mcp.router.search_page", fake_search_page)
    await server._dispatch("search", {"cursor": "tok"})
    assert captured["cursor"] == "tok"
    assert captured["query"] is None


class _FakeSession:
    def __init__(self) -> None:
        self.progress_calls: list[tuple] = []

    async def send_progress_notification(
        self, progress_token, progress, total=None, message=None, **kw
    ):
        self.progress_calls.append((progress_token, progress, total))


class _FakeReqCtx:
    """The two `ServerRequestContext` fields fetch reads: `meta` is the request's
    `_meta` mapping (2.x spells the key `progress_token`), `session` sends the
    notifications."""

    def __init__(self, token, session) -> None:
        self.meta = {"progress_token": token} if token is not None else None
        self.session = session
        self.request_id = 1


def _fake_fetchable_resolve():

    async def fake_resolve(client, fid):
        return DataResource(
            id="zenodo:1",
            source="zenodo",
            kind="dataset",
            title="t",
            files=[
                FileEntry(name="a.txt", url="https://x/a.txt", size=1),
                FileEntry(name="b.txt", url="https://x/b.txt", size=1),
            ],
        )

    return fake_resolve


async def test_dispatch_fetch_sends_progress_when_token_present(monkeypatch) -> None:
    monkeypatch.setattr("data_aggregator_mcp.router.resolve", _fake_fetchable_resolve())

    async def fake_fetch_files(client, resource, *, on_progress=None, **kw):
        from data_aggregator_mcp.models import FetchResult

        if on_progress is not None:
            await on_progress(1, 2, "a.txt")
            await on_progress(2, 2, "b.txt")
        return FetchResult(paths=["/tmp/a.txt", "/tmp/b.txt"], bytes=2)

    monkeypatch.setattr("data_aggregator_mcp.fetch.fetch_files", fake_fetch_files)

    sess = _FakeSession()
    out = await server._dispatch("fetch", {"id": "zenodo:1"}, _FakeReqCtx("tok-123", sess))

    assert len(out["paths"]) == 2
    assert len(sess.progress_calls) >= 1
    assert sess.progress_calls[0][0] == "tok-123"


async def test_dispatch_fetch_no_token_sends_nothing(monkeypatch) -> None:
    monkeypatch.setattr("data_aggregator_mcp.router.resolve", _fake_fetchable_resolve())

    async def fake_fetch_files(client, resource, *, on_progress=None, **kw):
        from data_aggregator_mcp.models import FetchResult

        if on_progress is not None:
            await on_progress(1, 1, "a.txt")
        return FetchResult(paths=["/tmp/a.txt"], bytes=1)

    monkeypatch.setattr("data_aggregator_mcp.fetch.fetch_files", fake_fetch_files)

    sess = _FakeSession()
    out = await server._dispatch("fetch", {"id": "zenodo:1"}, _FakeReqCtx(None, sess))

    assert len(out["paths"]) == 1  # fetch still returns normally
    assert sess.progress_calls == []  # no token ⇒ no notifications


async def test_dispatch_threads_filters(monkeypatch) -> None:
    from data_aggregator_mcp.models import SearchResult

    captured = {}

    async def fake_search_page(client, **kwargs):
        captured.update(kwargs)
        return SearchResult(query="rice", total=0, count=0, results=[], errors={})

    monkeypatch.setattr("data_aggregator_mcp.router.search_page", fake_search_page)
    await server._dispatch(
        "search",
        {
            "query": "rice",
            "published_after": 2010,
            "published_before": 2020,
            "kind": "dataset",
        },
    )
    assert captured["published_after"] == 2010
    assert captured["published_before"] == 2020
    assert captured["kind"] == "dataset"


@pytest.mark.asyncio
async def test_list_sources_default_is_network_free():
    out = await server._dispatch("list_sources", {})
    assert "sources" in out
    assert all("health" not in s for s in out["sources"])


@pytest.mark.asyncio
async def test_list_sources_check_health_merges_health(monkeypatch):
    async def fake_probe(client):
        return [
            {"name": n, "status": "up", "latency_ms": 12, "detail": None}
            for n in [s["name"] for s in server._SOURCES]
        ]

    monkeypatch.setattr(server.health_mod, "probe_sources", fake_probe)
    out = await server._dispatch("list_sources", {"check_health": True})
    assert all(s["health"]["status"] == "up" for s in out["sources"])


@pytest.mark.asyncio
async def test_search_dispatch_passes_rank(monkeypatch):  # IRON_LAW_OK
    captured = {}

    async def fake_search_page(client, **kwargs):
        captured.update(kwargs)
        from data_aggregator_mcp.models import SearchResult

        return SearchResult(query=kwargs.get("query"), total=0, count=0, results=[], errors={})

    monkeypatch.setattr(server.router, "search_page", fake_search_page)
    await server._dispatch("search", {"query": "q", "rank": "semantic"})
    assert captured["rank"] == "semantic"


def test_search_tool_exposes_multi_query_param() -> None:
    tool = next(t for t in server.TOOLS if t.name == "search")
    prop = tool.input_schema["properties"]
    assert "multi_query" in prop
    assert prop["multi_query"]["type"] == "boolean"
    assert prop["multi_query"]["default"] is False
    assert "multi_query" not in tool.input_schema.get("required", [])


async def test_dispatch_search_passes_multi_query_to_router(monkeypatch) -> None:
    from data_aggregator_mcp.models import QueryExpansion, SearchResult

    captured = {}

    async def fake_search_page(client, **kwargs):
        captured.update(kwargs)
        return SearchResult(
            query=kwargs.get("query"),
            total=0,
            count=0,
            results=[],
            errors={},
            query_expansion=QueryExpansion(input="orig", variants=["orig", "alt"]),
        )

    monkeypatch.setattr("data_aggregator_mcp.router.search_page", fake_search_page)
    out = await server._dispatch("search", {"query": "orig", "multi_query": True})
    assert captured["multi_query"] is True
    # model_dump() carries the query_expansion echo through the dispatch boundary.
    assert out["query_expansion"]["input"] == "orig"
    assert out["query_expansion"]["variants"] == ["orig", "alt"]


async def test_dispatch_search_multi_query_defaults_false(monkeypatch) -> None:
    from data_aggregator_mcp.models import SearchResult

    captured = {}

    async def fake_search_page(client, **kwargs):
        captured.update(kwargs)
        return SearchResult(query=kwargs.get("query"), total=0, count=0, results=[], errors={})

    monkeypatch.setattr("data_aggregator_mcp.router.search_page", fake_search_page)
    out = await server._dispatch("search", {"query": "orig"})
    assert captured["multi_query"] is False
    assert out["query_expansion"] is None


def test_read_only_tools_are_annotated() -> None:
    from data_aggregator_mcp import server

    by_name = {t.name: t for t in server.TOOLS}
    for n in ("search", "resolve", "list_sources"):
        assert by_name[n].annotations is not None
        assert by_name[n].annotations.read_only_hint is True
    # fetch writes files → not read-only, and not destructive to existing state
    assert by_name["fetch"].annotations.read_only_hint is False
    assert by_name["fetch"].annotations.destructive_hint is False


async def test_list_prompts_exposes_templates() -> None:
    from data_aggregator_mcp import server

    prompts = (await server._list_prompts(None, None)).prompts
    names = {p.name for p in prompts}
    assert {"find_data", "data_behind_paper", "search_resolve_fetch"} <= names


async def test_get_prompt_find_data_includes_topic() -> None:
    from mcp import types

    from data_aggregator_mcp import server

    result = await server._get_prompt(
        None,
        types.GetPromptRequestParams(
            name="find_data", arguments={"topic": "rice drought", "organism": "Oryza sativa"}
        ),
    )
    text = result.messages[0].content.text
    assert "rice drought" in text
    assert "Oryza sativa" in text


async def test_dispatch_resolve_renders_croissant(monkeypatch) -> None:

    async def fake_resolve(client, fid):
        return DataResource(
            id="zenodo:1",
            source="zenodo",
            kind="dataset",
            title="t",
            files=[FileEntry(name="a.csv", url="https://x/a.csv")],
        )

    monkeypatch.setattr("data_aggregator_mcp.router.resolve", fake_resolve)
    out = await server._dispatch("resolve", {"id": "zenodo:1", "format": "croissant"})
    assert out["croissant"]["@type"] == "Dataset"
    assert out["croissant"]["distribution"][0]["name"] == "a.csv"


async def test_dispatch_resolve_renders_ro_crate(monkeypatch) -> None:

    async def fake_resolve(client, fid):
        return DataResource(
            id="zenodo:1",
            source="zenodo",
            kind="dataset",
            title="t",
            files=[FileEntry(name="a.csv", url="https://x/a.csv")],
        )

    monkeypatch.setattr("data_aggregator_mcp.router.resolve", fake_resolve)
    out = await server._dispatch("resolve", {"id": "zenodo:1", "format": "ro-crate"})
    assert out["ro_crate"]["@context"] == "https://w3id.org/ro/crate/1.1/context"


async def test_dispatch_resolve_attaches_trust_when_requested(monkeypatch) -> None:
    async def fake_resolve(client, fid):
        return DataResource(
            id="pub:1",
            source="literature",
            kind="publication",
            title="t",
            doi="10.1016/S0140-6736(97)11096-0",
        )

    seen = {}

    async def fake_annotate(client, resource):
        seen["doi"] = resource.doi  # prove the resolved resource (with its DOI) reaches annotate
        return TrustSignals(retracted=True, retraction_doi="10.1/notice", concern=False), None

    monkeypatch.setattr("data_aggregator_mcp.router.resolve", fake_resolve)
    monkeypatch.setattr("data_aggregator_mcp.trust.annotate", fake_annotate)
    out = await server._dispatch("resolve", {"id": "pub:1", "trust": True})
    assert seen["doi"] == "10.1016/S0140-6736(97)11096-0"
    assert out["trust"]["retracted"] is True
    assert out["trust"]["retraction_doi"] == "10.1/notice"
    assert out["trust"]["concern"] is False
    assert out["errors"] == {}  # every lookup answered: nothing to report


async def test_dispatch_resolve_names_a_failed_trust_lookup_in_errors(monkeypatch) -> None:
    """An unknown verdict from a Crossref outage read the same as one for a DOI Crossref
    does not register; the failure now reaches the caller in ``errors["trust"]``, beside
    any the resolve itself recorded, and in the provenance dossier's resolve too."""
    why = "Crossref lookup of 10.1/x failed: UpstreamUnavailableError: down"

    async def fake_resolve(client, fid):
        return DataResource(
            id="pub:1",
            source="literature",
            kind="publication",
            title="t",
            doi="10.1/x",
            errors={"taxonomy": "earlier"},
        )

    async def failed_annotate(client, resource):
        return TrustSignals(), why

    monkeypatch.setattr("data_aggregator_mcp.router.resolve", fake_resolve)
    monkeypatch.setattr("data_aggregator_mcp.trust.annotate", failed_annotate)
    for args in ({"trust": True}, {"format": "provenance"}):
        out = await server._dispatch("resolve", {"id": "pub:1", **args})
        assert out["trust"] == TrustSignals().model_dump(), args
        assert out["errors"] == {"taxonomy": "earlier", "trust": why}, args


async def test_dispatch_resolve_no_trust_leaves_trust_none(monkeypatch) -> None:
    async def fake_resolve(client, fid):
        return DataResource(
            id="pub:1",
            source="literature",
            kind="publication",
            title="t",
            doi="10.1016/S0140-6736(97)11096-0",
        )

    async def boom_annotate(client, resource):
        raise AssertionError("annotate must not be called without trust=True")

    monkeypatch.setattr("data_aggregator_mcp.router.resolve", fake_resolve)
    monkeypatch.setattr("data_aggregator_mcp.trust.annotate", boom_annotate)
    out = await server._dispatch("resolve", {"id": "pub:1"})
    assert out["trust"] is None


def test_resolve_tool_exposes_trust_param() -> None:
    tool = next(t for t in server.TOOLS if t.name == "resolve")
    assert "trust" in tool.input_schema["properties"]


async def test_dispatch_resolve_attaches_fair_when_requested(monkeypatch) -> None:
    async def fake_resolve(client, fid):
        return DataResource(
            id="zenodo:1",
            source="zenodo",
            kind="dataset",
            title="t",
            description="d",
            creators=[Creator(name="A")],
            subjects=["x"],
            doi="10.5281/zenodo.1",
            license="cc-by-4.0",
            files=[FileEntry(name="a.csv", mime="text/csv", url="https://x/a.csv")],
        )

    monkeypatch.setattr("data_aggregator_mcp.router.resolve", fake_resolve)
    out = await server._dispatch("resolve", {"id": "zenodo:1", "fair": True})
    assert out["fair"] is not None
    assert isinstance(out["fair"]["score"], int)
    assert out["fair"]["assessed"] == len(fair_mod.INDICATORS)


async def test_dispatch_resolve_no_fair_leaves_fair_none(monkeypatch) -> None:
    async def fake_resolve(client, fid):
        return DataResource(id="zenodo:1", source="zenodo", kind="dataset", title="t")

    monkeypatch.setattr("data_aggregator_mcp.router.resolve", fake_resolve)
    out = await server._dispatch("resolve", {"id": "zenodo:1"})
    assert out["fair"] is None


def test_resolve_tool_exposes_fair_param() -> None:
    tool = next(t for t in server.TOOLS if t.name == "resolve")
    assert "fair" in tool.input_schema["properties"]


def test_dataone_and_omicsdi_are_fetchable_prefixes():
    assert server._is_fetchable("dataone:doi:10.5/x")
    assert server._is_fetchable("omicsdi:pride:PXD000001")


def test_ensure_omicsdi_fetchable_raises_when_no_files():
    r = DataResource(id="omicsdi:massive:MSV1", source="omicsdi", kind="study", title="x", files=[])
    with pytest.raises(FetchNotSupportedError):
        server._ensure_omicsdi_fetchable("omicsdi:massive:MSV1", r)


def test_ensure_omicsdi_fetchable_passes_when_files_present():
    r = DataResource(
        id="omicsdi:pride:PXD1",
        source="omicsdi",
        kind="study",
        title="x",
        files=[FileEntry(name="a", url="https://x/a")],
    )
    server._ensure_omicsdi_fetchable("omicsdi:pride:PXD1", r)  # no raise


def test_ensure_omicsdi_fetchable_ignores_non_omicsdi_ids():
    r = DataResource(id="zenodo:1", source="zenodo", kind="dataset", title="x", files=[])
    server._ensure_omicsdi_fetchable("zenodo:1", r)  # no raise


def test_ensure_omicsdi_fetchable_error_points_to_landing_page():
    landing = "https://www.omicsdi.org/dataset/massive/MSV1"
    r = DataResource(
        id="omicsdi:massive:MSV1",
        source="omicsdi",
        kind="study",
        title="x",
        files=[],
        links=[Link(rel="landing_page", target_id=landing)],
    )
    with pytest.raises(FetchNotSupportedError) as exc:
        server._ensure_omicsdi_fetchable("omicsdi:massive:MSV1", r)
    assert landing in str(exc.value)  # actionable pointer to the source repo


# ---------------------------------------------------------------------------
# Fix #2 — search tool schema must advertise dataone and omicsdi in sources
# ---------------------------------------------------------------------------


def test_search_schema_sources_description_includes_dataone_and_omicsdi():
    tool = next(t for t in server.TOOLS if t.name == "search")
    sources_desc = tool.input_schema["properties"]["sources"]["description"]
    assert "dataone" in sources_desc, (
        f"'dataone' missing from sources description: {sources_desc!r}"
    )
    assert "omicsdi" in sources_desc, (
        f"'omicsdi' missing from sources description: {sources_desc!r}"
    )


def test_operate_tool_registered():
    names = {t.name for t in server.TOOLS}
    assert "operate" in names
    op = next(t for t in server.TOOLS if t.name == "operate")
    assert op.input_schema["required"] == ["op", "id"]
    assert set(op.input_schema["properties"]["op"]["enum"]) == {
        "schema",
        "preview",
        "head",
        "sql",
        "peek",
    }


@pytest.mark.asyncio
async def test_operate_dispatch_routes(monkeypatch):
    async def fake_run(client, rid, op, **kw):
        return {"op": op, "file": "x.parquet", "columns": [], "rows": []}

    monkeypatch.setattr(server.operate, "run", fake_run)
    out = await server._dispatch("operate", {"id": "zenodo:1", "op": "schema"})
    assert out["op"] == "schema"


@pytest.mark.asyncio
async def test_list_sources_advertises_operable():
    out = await server._dispatch("list_sources", {})
    by_name = {s["name"]: s for s in out["sources"]}
    assert by_name["zenodo"].get("operable") is True
    assert by_name["datacite"].get("operable") is True
    assert by_name["huggingface"].get("operable") is True
    assert by_name["dataone"].get("operable") is True
    # discovery-only / non-tabular sources stay false/absent
    assert by_name["omicsdi"].get("operable") in (False, None)
    assert by_name["omics"].get("operable") in (False, None)
    assert by_name["literature"].get("operable") in (False, None)


# ---------------------------------------------------------------------------
# MCP resources primitive (P4.2) — list/read resource handlers
# ---------------------------------------------------------------------------


def _read_params(uri: str):
    from mcp import types

    return types.ReadResourceRequestParams(uri=uri)


async def test_list_resources_returns_catalog() -> None:
    from data_aggregator_mcp import resources, skills

    # The catalog, then one SKILL.md per shipped skill (the MCP skills extension).
    res = (await server._list_resources(None, None)).resources
    expected = [resources.CATALOG_URI] + [s.uri for s in skills.load_skills()]
    assert [str(r.uri) for r in res] == expected


async def test_list_resource_templates_returns_record_template() -> None:
    tmpls = (await server._list_resource_templates(None, None)).resource_templates
    assert tmpls[0].uri_template == "dataresource://record/{id}"


async def test_read_resource_catalog_returns_sources_json() -> None:
    import json

    from data_aggregator_mcp import resources

    contents = (await server._read_resource(None, _read_params(resources.CATALOG_URI))).contents
    item = contents[0]
    assert item.mime_type == "application/json"
    assert str(item.uri) == resources.CATALOG_URI
    payload = json.loads(item.text)
    assert "sources" in payload and any(s["name"] == "zenodo" for s in payload["sources"])


async def test_read_resource_record_routes_through_resolve(monkeypatch) -> None:
    import json

    from data_aggregator_mcp import resources

    async def fake_resolve(client, rid):
        assert rid == "datacite:10.5061/dryad.x"  # decoded from the URI path
        return DataResource(id=rid, source="datacite", kind="dataset", title="Probe set")

    monkeypatch.setattr("data_aggregator_mcp.router.resolve", fake_resolve)
    uri = resources.record_uri("datacite:10.5061/dryad.x")
    contents = (await server._read_resource(None, _read_params(uri))).contents
    item = contents[0]
    assert item.mime_type == "application/json"
    assert json.loads(item.text)["id"] == "datacite:10.5061/dryad.x"


async def test_read_resource_unknown_uri_raises() -> None:
    from mcp import MCPError

    with pytest.raises(MCPError):
        await server._read_resource(None, _read_params("dataresource://nope/x"))


async def test_read_resource_record_propagates_not_found(monkeypatch) -> None:
    # a valid record URI whose id resolves to nothing must surface NotFoundError
    # (fail loud), not swallow it into an empty/garbage resource. It leaves the handler
    # as an MCPError carrying its text (mcp 2.x blanks any other exception on the wire).
    from mcp import MCPError

    from data_aggregator_mcp import resources
    from data_aggregator_mcp.errors import NotFoundError

    async def fake_resolve(client, rid):
        raise NotFoundError(f"no such record: {rid!r}")

    monkeypatch.setattr("data_aggregator_mcp.router.resolve", fake_resolve)
    with pytest.raises(MCPError) as exc:
        await server._read_resource(None, _read_params(resources.record_uri("pdb:9999")))
    assert isinstance(exc.value.__cause__, NotFoundError)
    assert exc.value.error.message == "[NotFoundError] no such record: 'pdb:9999'"


# --- B10a: provenance dossier (resolve format=provenance) -------------------


def test_resolve_tool_exposes_provenance_format() -> None:
    tool = next(t for t in server.TOOLS if t.name == "resolve")
    assert "provenance" in tool.input_schema["properties"]["format"]["enum"]


async def test_dispatch_resolve_provenance_attaches_dossier_and_enrichers(monkeypatch) -> None:
    async def fake_resolve(client, fid):
        return DataResource(
            id="zenodo:1",
            source="zenodo",
            kind="dataset",
            title="t",
            doi="10.5281/zenodo.1",
            license="cc-by-4.0",
            files=[FileEntry(name="a.csv", mime="text/csv", url="https://x/a.csv")],
        )

    async def fake_annotate(client, resource):
        return TrustSignals(), None  # unknown — never a negative claim

    monkeypatch.setattr("data_aggregator_mcp.router.resolve", fake_resolve)
    monkeypatch.setattr("data_aggregator_mcp.trust.annotate", fake_annotate)
    out = await server._dispatch("resolve", {"id": "zenodo:1", "format": "provenance"})
    # Dossier attached and well-formed.
    assert out["provenance"] is not None
    assert out["provenance"]["@context"][0] == "https://w3id.org/ro/crate/1.1/context"
    graph = {e["@id"]: e for e in out["provenance"]["@graph"]}
    assert graph["#provenance-assessment"]["@type"] == "CreateAction"
    # format=provenance AUTO-attaches fair + trust.
    assert out["fair"] is not None
    assert out["trust"] is not None
    # Honesty carried through to the dump: unknown retraction makes no negative claim.
    assert "not retracted" not in graph["#retraction"]["value"].lower()


async def test_dispatch_resolve_provenance_reuses_attached_enrichers(monkeypatch) -> None:
    """When fair/trust already requested, format=provenance reuses them (no double
    compute that would clobber)."""
    calls = {"annotate": 0, "assess": 0}

    async def fake_resolve(client, fid):
        return DataResource(id="zenodo:1", source="zenodo", kind="dataset", title="t")

    async def counting_annotate(client, resource):
        calls["annotate"] += 1
        return TrustSignals(retracted=False, concern=False), None

    real_assess = fair_mod.assess

    def counting_assess(resource):
        calls["assess"] += 1
        return real_assess(resource)

    monkeypatch.setattr("data_aggregator_mcp.router.resolve", fake_resolve)
    monkeypatch.setattr("data_aggregator_mcp.trust.annotate", counting_annotate)
    monkeypatch.setattr("data_aggregator_mcp.fair.assess", counting_assess)
    out = await server._dispatch(
        "resolve", {"id": "zenodo:1", "format": "provenance", "fair": True, "trust": True}
    )
    assert out["provenance"] is not None
    # Each enricher computed exactly once (the provenance block reuses, not recompute).
    assert calls["annotate"] == 1
    assert calls["assess"] == 1


async def test_dispatch_resolve_no_provenance_leaves_it_none(monkeypatch) -> None:
    async def fake_resolve(client, fid):
        return DataResource(id="zenodo:1", source="zenodo", kind="dataset", title="t")

    monkeypatch.setattr("data_aggregator_mcp.router.resolve", fake_resolve)
    out = await server._dispatch("resolve", {"id": "zenodo:1"})
    assert out["provenance"] is None


def test_search_tool_exposes_understand_param() -> None:
    tool = next(t for t in server.TOOLS if t.name == "search")
    prop = tool.input_schema["properties"]
    assert "understand" in prop
    assert prop["understand"]["type"] == "boolean"
    assert prop["understand"]["default"] is False
    # additive: not a required field
    assert "understand" not in tool.input_schema.get("required", [])


async def test_dispatch_search_threads_understand_and_carries_echo(monkeypatch) -> None:
    from data_aggregator_mcp.models import QueryUnderstanding, SearchResult

    captured = {}

    async def fake_search_page(client, **kwargs):
        captured.update(kwargs)
        return SearchResult(
            query=kwargs.get("query"),
            total=0,
            count=0,
            results=[],
            errors={},
            query_understanding=QueryUnderstanding(
                input="find maize rna data",
                keyword_core="rna",
                extracted={"organism": "Zea mays"},
                applied={"organism": "Zea mays"},
                overridden=[],
            ),
        )

    monkeypatch.setattr("data_aggregator_mcp.router.search_page", fake_search_page)
    out = await server._dispatch("search", {"query": "find maize rna data", "understand": True})
    assert captured["understand"] is True
    assert out["query_understanding"]["input"] == "find maize rna data"
    assert out["query_understanding"]["applied"]["organism"] == "Zea mays"


async def test_dispatch_search_understand_defaults_false(monkeypatch) -> None:
    from data_aggregator_mcp.models import SearchResult

    captured = {}

    async def fake_search_page(client, **kwargs):
        captured.update(kwargs)
        return SearchResult(query=kwargs.get("query"), total=0, count=0)

    monkeypatch.setattr("data_aggregator_mcp.router.search_page", fake_search_page)
    await server._dispatch("search", {"query": "q"})
    assert captured["understand"] is False


async def test_relate_tool_dispatch(monkeypatch) -> None:
    from data_aggregator_mcp import server
    from data_aggregator_mcp.models import DataResource as DR

    async def fake_resolve(client, rid):
        return DR(id=rid, source="geo", kind="dataset", title="t", accessions=["PRJNA9"])

    monkeypatch.setattr(server.router, "resolve", fake_resolve)
    out = await server._dispatch("relate", {"ids": ["geo:GSE1", "sra:SRP1"]})
    assert out["resolved"] == ["geo:GSE1", "sra:SRP1"]
    assert out["hints"][0]["kind"] == "shared_accession"


def test_relate_is_registered() -> None:
    from data_aggregator_mcp import server

    tool = next(t for t in server.TOOLS if t.name == "relate")
    assert tool.input_schema["required"] == ["ids"]
    assert tool.input_schema["properties"]["ids"]["minItems"] == 2
    assert tool.input_schema["properties"]["ids"]["maxItems"] == 10


# ---------------------------------------------------------------- shared HTTP client


async def test_dispatches_share_one_client_inside_a_serve_session(monkeypatch) -> None:
    """E4: a serve session pools connections across calls, so two dispatches must be
    handed the SAME client — that is the whole point of the change."""
    seen: list[httpx.AsyncClient] = []

    async def fake_resolve(client, rid):
        seen.append(client)
        return DataResource(id=rid, source="geo", kind="dataset", title="t")

    monkeypatch.setattr(server.router, "resolve", fake_resolve)
    async with server.shared_http_client():
        await server._dispatch("resolve", {"id": "geo:GSE1"})
        await server._dispatch("resolve", {"id": "geo:GSE2"})
        assert len(seen) == 2
        assert seen[0] is seen[1]
        # Still open between calls — a client closed at the end of the first dispatch
        # would pool nothing, which was the pre-E4 behavior.
        assert not seen[0].is_closed
    # ...and the session still owns the close, so a serve process leaks no client.
    assert seen[0].is_closed
    assert server._SHARED_CLIENT is None


async def test_without_a_serve_session_each_dispatch_gets_its_own_closed_client(
    monkeypatch,
) -> None:
    """Unit tests and the one-shot search CLI have no session; they keep the previous
    per-call lifecycle, and the client is closed when the call returns."""
    seen: list[httpx.AsyncClient] = []

    async def fake_resolve(client, rid):
        seen.append(client)
        return DataResource(id=rid, source="geo", kind="dataset", title="t")

    monkeypatch.setattr(server.router, "resolve", fake_resolve)
    await server._dispatch("resolve", {"id": "geo:GSE1"})
    await server._dispatch("resolve", {"id": "geo:GSE2"})
    assert seen[0] is not seen[1]
    assert all(c.is_closed for c in seen)


async def test_nested_serve_sessions_fail_loud() -> None:
    """A nested session would close a client the outer one still hands out. Refuse
    rather than leave dispatches holding a dead client."""
    async with server.shared_http_client():
        with pytest.raises(RuntimeError, match="already active"):
            async with server.shared_http_client():
                pass  # pragma: no cover - the enter above raises
    assert server._SHARED_CLIENT is None


# The smallest argument set each tool's schema accepts. Set-equality with the tool table
# below means a new tool cannot escape the unknown-argument check.
_MINIMAL_ARGS: dict[str, dict] = {
    "search": {},
    "resolve": {"id": "zenodo:1"},
    "fetch": {"id": "zenodo:1"},
    "list_sources": {},
    "operate": {"op": "schema", "id": "zenodo:1"},
    "relate": {"ids": ["zenodo:1", "zenodo:2"]},
}


async def test_every_tool_rejects_an_argument_it_does_not_declare(monkeypatch) -> None:
    """X-M2 (audit 2026-09-27): the input schemas were open objects, so an argument a tool
    does not have was accepted and dropped — ``search(limit=3)`` returned 10 hits with no
    error (the argument is ``size``). A model that guesses an argument name must be told,
    not handed an unfiltered answer."""
    assert set(_MINIMAL_ARGS) == set(server._TOOLS_BY_NAME)
    reached: list[tuple[str, dict]] = []

    async def fake_dispatch(name, arguments, ctx=None):
        reached.append((name, dict(arguments)))
        return {}

    monkeypatch.setattr(server, "_dispatch", fake_dispatch)
    for name, args in _MINIMAL_ARGS.items():
        await server._call_tool(None, types.CallToolRequestParams(name=name, arguments=args))  # type: ignore[arg-type]
        bad = await server._call_tool(
            None,  # type: ignore[arg-type]
            types.CallToolRequestParams(name=name, arguments={**args, "limit": 3}),
        )
        assert bad.is_error is True, name
        text = bad.content[0].text
        assert text.startswith("Input validation error:"), (name, text)
        assert "'limit'" in text, (name, text)
    # Positive control: every declared-only call passed validation and reached its handler,
    # and no call carrying the unknown argument did.
    assert reached == list(_MINIMAL_ARGS.items())
