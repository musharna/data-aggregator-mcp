from __future__ import annotations

import json
import os
import re
from pathlib import Path
from unittest.mock import AsyncMock

import httpx
import pytest
from pytest_httpx import HTTPXMock

from data_aggregator_mcp import anatomy, assay, chemistry, mesh, router, taxonomy
from data_aggregator_mcp.errors import UpstreamUnavailableError, ValidationError
from data_aggregator_mcp.models import DataResource
from tests._title_split import half_urls, mock_halves, whole

_LIVE = os.environ.get("DATA_AGGREGATOR_MCP_LIVE") == "1"
_live_only = pytest.mark.skipif(not _LIVE, reason="set DATA_AGGREGATOR_MCP_LIVE=1 to run")


def _res(id_: str, source: str, doi: str | None) -> DataResource:
    return DataResource(id=id_, source=source, kind="dataset", title="t", doi=doi)


def test_dedup_keeps_fetchable_over_discovery_only_regardless_of_order() -> None:
    """Regression: a discovery-only source (nasacmr) sharing a DOI with a fetchable source
    must NOT shadow the fetchable copy, even when encountered first (the ORNL DAAC case:
    10.3334/ORNLDAAC DOIs are indexed by both CMR and DataONE)."""
    doi = "10.3334/ORNLDAAC/1"
    discovery = _res("nasacmr:C1-X", "nasacmr", doi)  # _fetch_priority 0
    fetchable = _res(f"dataone:doi:{doi}", "dataone", doi)  # _fetch_priority 2
    for pair in ([discovery, fetchable], [fetchable, discovery]):
        survivors = [r for r in router._dedup(pair) if (r.doi or "").lower() == doi.lower()]
        assert [r.source for r in survivors] == ["dataone"], f"order={[p.source for p in pair]}"


def test_dedup_native_still_beats_datacite() -> None:
    """The pre-existing rule must be preserved: a native record still wins over a DataCite
    one on a shared DOI, in either encounter order."""
    doi = "10.1/x"
    dc = _res(f"datacite:{doi}", "figshare", doi)  # _fetch_priority 1
    native = _res("zenodo:1", "zenodo", doi)  # _fetch_priority 2
    for pair in ([dc, native], [native, dc]):
        assert [r.source for r in router._dedup(pair) if r.doi == doi] == ["zenodo"]


def test_discovery_only_set_matches_the_fetch_gate() -> None:
    """Drift guard: _DISCOVERY_ONLY_SOURCES must stay exactly the adapters whose prefixes
    are all absent from server._FETCHABLE_SOURCES — otherwise a newly-added discovery-only
    source could shadow a fetchable copy in _dedup without anyone noticing."""
    from data_aggregator_mcp import server

    computed = {
        name
        for name, mod in router._ADAPTERS.items()
        if (pfx := getattr(mod, "PREFIXES", frozenset()))
        and not any(f"{p}:" in server._FETCHABLE_SOURCES for p in pfx)
    }
    assert computed == router._DISCOVERY_ONLY_SOURCES


_ZENODO_REC = {
    "id": 123,
    "doi": "10.5281/zenodo.123",
    "metadata": {
        "title": "z",
        "resource_type": {"type": "dataset"},
        "publication_date": "2024-01-01",
    },
    "files": [],
}
_DATACITE_ITEM = {
    "id": "10.5061/dryad.x",
    "attributes": {
        "doi": "10.5061/dryad.x",
        "titles": [{"title": "d"}],
        "publicationYear": 2024,
        "types": {"resourceTypeGeneral": "Dataset"},
    },
    "relationships": {"client": {"data": {"id": "dryad.dryad"}}},
}


def test_available_sources_lists_all_adapters() -> None:
    assert router.available_sources() == [
        "zenodo",
        "dataone",
        "gbif",
        "datagov",
        "cellxgene",
        "osf",
        "datacite",
        "dandi",
        "neurovault",
        "omics",
        "literature",
        "huggingface",
        "omicsdi",
        "openml",
        "pdb",
        "uniprot",
        "gwas",
        "ngdc",
        "mwb",
        "massive",
        "kaggle",
        "nasacmr",
        "biostudies",
    ]


def test_available_sources_includes_huggingface() -> None:
    assert "huggingface" in router.available_sources()


@pytest.mark.asyncio
async def test_resolve_routes_hf_prefix(monkeypatch) -> None:
    router._RESOLVE_CACHE.clear()
    called = {}

    async def fake(client, rid):
        called["rid"] = rid
        return DataResource(id=rid, source="huggingface", kind="dataset", title="t")

    monkeypatch.setattr(router._ADAPTERS["huggingface"], "resolve", fake)
    async with httpx.AsyncClient(
        transport=httpx.MockTransport(lambda r: httpx.Response(200, json={}))
    ) as c:
        r = await router.resolve(c, "hf:owner/name")
    assert called["rid"] == "hf:owner/name" and r.source == "huggingface"


@pytest.mark.asyncio
async def test_resolve_routes_uniprot_prefix(monkeypatch) -> None:
    """Regression: uniprot was registered + fetchable but had no resolve() branch, so
    `uniprot:` ids fell through to ValueError (resolve/fetch unreachable)."""
    router._RESOLVE_CACHE.clear()
    called = {}

    async def fake(client, rid):
        called["rid"] = rid
        return DataResource(id=rid, source="uniprot", kind="dataset", title="t")

    monkeypatch.setattr(router._ADAPTERS["uniprot"], "resolve", fake)
    async with httpx.AsyncClient(
        transport=httpx.MockTransport(lambda r: httpx.Response(200, json={}))
    ) as c:
        r = await router.resolve(c, "uniprot:P01308")
    assert called["rid"] == "uniprot:P01308" and r.source == "uniprot"


@pytest.mark.asyncio
async def test_every_adapter_with_prefixes_is_routable_by_resolve(monkeypatch) -> None:
    """Drift guard: every registered adapter that declares PREFIXES must have a resolve()
    routing branch — a missing one makes that source's resolve AND fetch unreachable even
    though search works (the uniprot bug). zenodo/datacite route by startswith and are
    covered by their own tests."""

    async def fake(client, rid):
        return DataResource(id=rid, source="_routed", kind="dataset", title="t")

    for mod in router._ADAPTERS.values():
        if hasattr(mod, "resolve"):
            monkeypatch.setattr(mod, "resolve", fake, raising=False)

    async with httpx.AsyncClient(
        transport=httpx.MockTransport(lambda r: httpx.Response(200, json={}))
    ) as c:
        for name, mod in router._ADAPTERS.items():
            prefixes = getattr(mod, "PREFIXES", None)
            if not prefixes:
                continue
            router._RESOLVE_CACHE.clear()
            prefix = next(iter(prefixes))
            try:
                r = await router.resolve(c, f"{prefix}:X")
            except ValueError as exc:
                pytest.fail(f"{name}: resolve('{prefix}:X') is unroutable — {exc}")
            assert r.source == "_routed", f"{name}: routed to the wrong adapter"


@pytest.mark.asyncio
async def test_enrich_is_concurrent_and_records_failure_without_aborting(monkeypatch) -> None:
    """_enrich now gathers across resources: a taxonomy failure on one is recorded but the
    others still enrich (was: the first failure aborted every later resource)."""
    from data_aggregator_mcp import taxonomy

    class _Info:
        def __init__(self, taxid: int, name: str) -> None:
            self.taxid, self.canonical_name, self.is_plant = taxid, name, False

    async def fake_resolve_taxon(client, name):
        if name == "boom":
            raise RuntimeError("NCBI down")
        return _Info(9606, "Homo sapiens") if name == "human" else None

    monkeypatch.setattr(taxonomy, "resolve_taxon", fake_resolve_taxon)
    # the failing organism comes FIRST — under the old sequential-abort, the human record
    # below would never enrich; under gather it does.
    resources = [
        DataResource(id="boom:1", source="s", kind="dataset", title="t", organism=["boom"]),
        DataResource(id="ok:1", source="s", kind="dataset", title="t", organism=["human"]),
    ]
    errors: dict[str, str] = {}
    async with httpx.AsyncClient() as c:
        out = await router._enrich(c, resources, errors)
    assert [r.id for r in out] == ["boom:1", "ok:1"]  # order preserved
    assert "taxonomy" in errors  # the failure is still surfaced
    assert out[1].taxa and out[1].taxa[0].taxid == 9606  # human enriched despite boom failing first


@pytest.mark.asyncio
async def test_resolve_reports_a_taxonomy_failure_and_does_not_cache_it(monkeypatch) -> None:
    """B-M2 (audit 2026-09-27): during an NCBI rate limit, resolve logged the taxonomy
    failure server-side, returned the record without taxa as if none resolved, and cached
    that for the TTL, so the next resolve kept serving it. The record now says which
    enrichment failed, and a degraded resolve is not cached."""
    from data_aggregator_mcp import taxonomy
    from data_aggregator_mcp.errors import RateLimitError

    class _Info:
        taxid, canonical_name, is_plant = 3702, "Arabidopsis thaliana", True

    ncbi_up = False
    adapter_calls = 0

    async def fake_resolve_taxon(client, name):
        if not ncbi_up:
            raise RateLimitError("NCBI taxonomy: 429 Too Many Requests")
        return _Info()

    async def fake_zenodo_resolve(client, rid):
        nonlocal adapter_calls
        adapter_calls += 1
        return DataResource(
            id=rid, source="zenodo", kind="dataset", title="t", organism=["Arabidopsis"]
        )

    monkeypatch.setattr(taxonomy, "resolve_taxon", fake_resolve_taxon)
    monkeypatch.setattr(router.zenodo, "resolve", fake_zenodo_resolve)
    router._RESOLVE_CACHE.clear()
    async with httpx.AsyncClient() as c:
        degraded = await router.resolve(c, "zenodo:77001")
        ncbi_up = True
        healed = await router.resolve(c, "zenodo:77001")
        again = await router.resolve(c, "zenodo:77001")
    assert degraded.taxa == [] and "429" in degraded.errors["taxonomy"]
    # Positive control: once NCBI answers, the retry enriches (it was not served the
    # cached degraded record), reports no error, and that complete record is cached.
    assert [t.taxid for t in healed.taxa] == [3702] and healed.errors == {}
    assert again == healed and adapter_calls == 2


def test_select_unknown_source_raises() -> None:
    with pytest.raises(ValueError, match="unknown source 'bogus'"):
        router._select(["bogus"])


def test_select_subset() -> None:
    assert list(router._select(["datacite"])) == ["datacite"]


def test_dedup_prefers_native_over_datacite_on_doi_collision() -> None:
    native = _res("zenodo:123", "zenodo", "10.5281/zenodo.123")
    via_dc = _res("datacite:10.5281/zenodo.123", "zenodo", "10.5281/zenodo.123")
    out = router._dedup([via_dc, native])
    assert len(out) == 1
    assert out[0].id == "zenodo:123"  # native (fetchable) wins regardless of order


def test_dedup_is_case_insensitive_on_doi() -> None:
    a = _res("zenodo:1", "zenodo", "10.5281/ZENODO.1")
    b = _res("datacite:10.5281/zenodo.1", "zenodo", "10.5281/zenodo.1")
    assert len(router._dedup([a, b])) == 1


def test_dedup_keeps_records_without_doi() -> None:
    a = _res("zenodo:1", "zenodo", None)
    b = _res("zenodo:2", "zenodo", None)
    assert len(router._dedup([a, b])) == 2


async def test_search_fans_out_and_merges(httpx_mock: HTTPXMock) -> None:
    mock_halves(httpx_mock, "zenodo", "rna", json={"hits": {"total": 1, "hits": [_ZENODO_REC]}})
    mock_halves(
        httpx_mock, "datacite", "rna", json={"data": [_DATACITE_ITEM], "meta": {"total": 1}}
    )
    async with httpx.AsyncClient() as client:
        total, results, errors, _exp = await router.search(
            client, "rna", sources=["zenodo", "datacite"]
        )
    assert errors == {}
    ids = {r.id for r in results}
    assert ids == {"zenodo:123", "datacite:10.5061/dryad.x"}
    assert total == 2


async def test_search_captures_per_source_error_without_failing(httpx_mock: HTTPXMock) -> None:
    # zenodo succeeds; datacite 500s past its retries → captured, not raised
    mock_halves(httpx_mock, "zenodo", "rna", json={"hits": {"total": 1, "hits": [_ZENODO_REC]}})
    for url in half_urls("datacite", "rna"):
        httpx_mock.add_response(url=url, status_code=500, is_reusable=True)
    async with httpx.AsyncClient() as client:
        total, results, errors, _exp = await router.search(
            client, "rna", sources=["zenodo", "datacite"]
        )
    assert [r.id for r in results] == ["zenodo:123"]
    assert "datacite" in errors
    assert "UpstreamUnavailableError" in errors["datacite"]


async def test_search_respects_sources_filter(httpx_mock: HTTPXMock) -> None:
    mock_halves(
        httpx_mock, "datacite", "rna", json={"data": [_DATACITE_ITEM], "meta": {"total": 1}}
    )
    async with httpx.AsyncClient() as client:
        total, results, errors, _exp = await router.search(client, "rna", sources=["datacite"])
    assert [r.id for r in results] == ["datacite:10.5061/dryad.x"]
    assert errors == {}


def test_interleave_gives_each_source_fair_share() -> None:
    # pure unit: a flat concat + truncate would return only the first list.
    zen = [_res(f"zenodo:{i}", "zenodo", f"10.5281/zenodo.{i}") for i in range(5)]
    dc = [_res(f"datacite:10.5061/d.{i}", "dryad", f"10.5061/d.{i}") for i in range(5)]
    merged = router.interleave([zen, dc])
    # round-robin: zenodo:0, datacite:0, zenodo:1, datacite:1, ...
    assert merged[0].id == "zenodo:0"
    assert merged[1].id == "datacite:10.5061/d.0"
    # the top-5 slice must contain BOTH sources (the starvation regression)
    top5 = merged[:5]
    assert any(r.id.startswith("zenodo:") for r in top5)
    assert any(r.id.startswith("datacite:") for r in top5)


async def test_search_does_not_starve_later_source(httpx_mock: HTTPXMock) -> None:
    # both sources return a FULL page of distinct-DOI hits; the merged top-`size`
    # must still include DataCite (regression: flat-concat truncation hid it).
    zen_hits = [
        {
            "id": i,
            "doi": f"10.5281/zenodo.{i}",
            "metadata": {
                "title": f"z{i}",
                "resource_type": {"type": "dataset"},
                "publication_date": "2024-01-01",
            },
            "files": [],
        }
        for i in range(5)
    ]
    dc_hits = [
        {
            "id": f"10.5061/dryad.{i}",
            "attributes": {
                "doi": f"10.5061/dryad.{i}",
                "titles": [{"title": f"d{i}"}],
                "publicationYear": 2024,
                "types": {"resourceTypeGeneral": "Dataset"},
            },
            "relationships": {"client": {"data": {"id": "dryad.dryad"}}},
        }
        for i in range(5)
    ]
    mock_halves(httpx_mock, "zenodo", "x", size=5, rest={"hits": {"total": 5, "hits": zen_hits}})
    mock_halves(httpx_mock, "datacite", "x", size=5, rest={"data": dc_hits, "meta": {"total": 5}})
    async with httpx.AsyncClient() as client:
        total, results, errors, _exp = await router.search(
            client, "x", size=5, sources=["zenodo", "datacite"]
        )
    assert len(results) == 5
    sources_seen = {r.id.split(":", 1)[0] for r in results}
    assert sources_seen == {"zenodo", "datacite"}  # both represented, neither starved


async def test_resolve_routes_zenodo_prefix(httpx_mock: HTTPXMock) -> None:
    router._RESOLVE_CACHE.clear()
    httpx_mock.add_response(url="https://zenodo.org/api/records/123", json=_ZENODO_REC)
    async with httpx.AsyncClient() as client:
        r = await router.resolve(client, "zenodo:123")
    assert r.id == "zenodo:123"


async def test_resolve_routes_bare_numeric_to_zenodo(httpx_mock: HTTPXMock) -> None:
    router._RESOLVE_CACHE.clear()
    httpx_mock.add_response(url="https://zenodo.org/api/records/123", json=_ZENODO_REC)
    async with httpx.AsyncClient() as client:
        r = await router.resolve(client, "123")
    assert r.id == "zenodo:123"


async def test_resolve_routes_datacite_prefix(httpx_mock: HTTPXMock) -> None:
    router._RESOLVE_CACHE.clear()
    httpx_mock.add_response(
        url="https://api.datacite.org/dois/10.5061/dryad.x",
        json={"data": _DATACITE_ITEM},
    )
    # DataCite resolve now fans out to the Dryad manifest resolver; Dryad's 404 for a
    # DOI it does not hold short-circuits dryad.files to [] (no /files call).
    httpx_mock.add_response(
        url="https://datadryad.org/api/v2/datasets/doi%3A10.5061%2Fdryad.x",
        status_code=404,
        json={"error": "not-found"},
    )
    async with httpx.AsyncClient() as client:
        r = await router.resolve(client, "datacite:10.5061/dryad.x")
    assert r.source == "dryad"


async def test_resolve_routes_bare_doi_to_datacite(httpx_mock: HTTPXMock) -> None:
    router._RESOLVE_CACHE.clear()
    httpx_mock.add_response(
        url="https://api.datacite.org/dois/10.5061/dryad.x",
        json={"data": _DATACITE_ITEM},
    )
    httpx_mock.add_response(
        url="https://datadryad.org/api/v2/datasets/doi%3A10.5061%2Fdryad.x",
        status_code=404,
        json={"error": "not-found"},
    )
    async with httpx.AsyncClient() as client:
        r = await router.resolve(client, "10.5061/dryad.x")
    assert r.doi == "10.5061/dryad.x"


async def test_resolve_unroutable_id_raises() -> None:
    async with httpx.AsyncClient() as client:
        with pytest.raises(ValueError, match="cannot route id"):
            await router.resolve(client, "garbage-no-prefix")


async def test_default_search_includes_omics(httpx_mock: HTTPXMock, monkeypatch) -> None:
    monkeypatch.delenv("NCBI_API_KEY", raising=False)
    mock_halves(httpx_mock, "zenodo", "rna", json={"hits": {"total": 1, "hits": [_ZENODO_REC]}})
    mock_halves(
        httpx_mock, "datacite", "rna", json={"data": [_DATACITE_ITEM], "meta": {"total": 1}}
    )
    httpx_mock.add_response(
        url="https://eutils.ncbi.nlm.nih.gov/entrez/eutils/esearch.fcgi?db=gds&term=rna&retmax=10&retmode=json",
        json={"esearchresult": {"count": "1", "idlist": ["1"]}},
    )
    for db in ("sra", "bioproject"):
        httpx_mock.add_response(
            url=f"https://eutils.ncbi.nlm.nih.gov/entrez/eutils/esearch.fcgi?db={db}&term=rna&retmax=10&retmode=json",
            json={"esearchresult": {"count": "0", "idlist": []}},
        )
    # what "rnas" adds to each db, asked for as a stream of its own
    for db in ("gds", "sra", "bioproject"):
        httpx_mock.add_response(
            url=f"https://eutils.ncbi.nlm.nih.gov/entrez/eutils/esearch.fcgi?db={db}&term=%28%28rna+OR+rnas%29%29+NOT+%28rna%29&retmax=10&retmode=json",
            json={"esearchresult": {"count": "0", "idlist": []}},
        )
    httpx_mock.add_response(
        url="https://eutils.ncbi.nlm.nih.gov/entrez/eutils/esummary.fcgi?db=gds&id=1&version=2.0&retmode=json",
        json={
            "result": {
                "uids": ["1"],
                "1": {"accession": "GSE1", "title": "g", "pdat": "2024/01/01"},
            }
        },
    )
    # literature is the 4th default source: pubmed + openaire both return empty here
    httpx_mock.add_response(
        url="https://eutils.ncbi.nlm.nih.gov/entrez/eutils/esearch.fcgi?db=pubmed&term=rna&retmax=10&retmode=json",
        json={"esearchresult": {"count": "0", "idlist": []}},
    )
    httpx_mock.add_response(
        url="https://api.openaire.eu/graph/v2/researchProducts?search=rna&type=publication&pageSize=10",
        json={"header": {"numFound": 0}, "results": []},
    )
    # huggingface is the 5th default source: returns empty here
    httpx_mock.add_response(
        url="https://huggingface.co/api/datasets?search=rna&limit=10&full=true",
        json=[],
    )
    # dataone + omicsdi are also default sources: return empty here
    httpx_mock.add_response(
        url=re.compile(r"https://cn\.dataone\.org/cn/v2/query/solr/.*"),
        json={"response": {"numFound": 0, "docs": []}},
    )
    # gbif is also a default source: returns empty here
    httpx_mock.add_response(
        url=re.compile(r"https://api\.gbif\.org/v1/dataset/search.*"),
        json={"count": 0, "results": []},
    )
    # datagov is also a default source: returns empty here
    httpx_mock.add_response(
        url=re.compile(r"https://catalog\.data\.gov/search\?.*"),
        json={"results": [], "sort": "relevance"},
    )
    # nasacmr is also a default source: returns empty here
    httpx_mock.add_response(
        url=re.compile(r"https://cmr\.earthdata\.nasa\.gov/search/collections\.umm_json.*"),
        json={"hits": 0, "items": []},
    )
    httpx_mock.add_response(
        url=re.compile(r"https://www\.omicsdi\.org/ws/dataset/search.*"),
        json={"count": 0, "datasets": []},  # the live no-hit answer
    )
    # dandi is also a default source: returns empty here
    httpx_mock.add_response(
        url=re.compile(r"https://api\.dandiarchive\.org/api/dandisets/.*"),
        json={"count": 0, "results": []},
    )
    # cellxgene is also a default source: empty collections list → no matches
    httpx_mock.add_response(
        url=re.compile(r"https://api\.cellxgene\.cziscience\.com/curation/v1/collections.*"),
        json=[],
    )
    # openml is also a default source: returns empty here
    httpx_mock.add_response(
        url=re.compile(r"https://www\.openml\.org/api/v1/json/data/list/.*"),
        json={"data": {"dataset": []}},
    )
    # pdb is also a default source: empty result_set → no GraphQL hydration call
    httpx_mock.add_response(
        url=re.compile(r"https://search\.rcsb\.org/rcsbsearch/v2/query.*"),
        json={"total_count": 0, "result_set": []},
    )
    # gwas is also a default source (discovery-only): returns empty here
    httpx_mock.add_response(
        url=re.compile(r"https://www\.ebi\.ac\.uk/gwas/rest/api/v2/studies\?.*"),
        json={"_embedded": {"studies": []}, "page": {"totalElements": 0}},
    )
    # uniprot is also a default source: empty results here
    httpx_mock.add_response(
        url=re.compile(r"https://rest\.uniprot\.org/uniprotkb/search.*"),
        json={"results": []},
    )
    # biostudies is also a default source: returns empty here
    httpx_mock.add_response(
        url=re.compile(r"https://www\.ebi\.ac\.uk/biostudies/api/v1/search.*"),
        json={"hits": [], "totalHits": 0},
    )
    # ngdc is also a default source (discovery-only): the live no-hit answer
    httpx_mock.add_response(
        url=re.compile(r"https://ngdc\.cncb\.ac\.cn/search/api/specific\?.*"),
        json=json.loads(
            (Path(__file__).parent / "fixtures" / "ngdc_search_empty.json").read_text()
        ),
    )
    # and mwb, whose no-hit answer is a bare [] (verbatim, 2026-10-11)
    httpx_mock.add_response(
        url="https://www.metabolomicsworkbench.org/rest/study/study_title/rna/summary",
        json=[],
    )
    # and massive, which counts "rna" first; a count of 0 is the whole answer (verbatim)
    httpx_mock.add_response(
        url=re.compile(r"https://massive\.ucsd\.edu/ProteoSAFe/QueryDatasets\?.*"),
        content=(Path(__file__).parent / "fixtures" / "massive_empty.json").read_bytes(),
        headers={"content-type": "application/json;charset=ISO-8859-1"},
    )
    # and kaggle, whose no-hit answer is a bare [] (verbatim, 2026-10-17)
    httpx_mock.add_response(
        url=re.compile(r"https://www\.kaggle\.com/api/v1/datasets/list\?.*"), json=[]
    )
    # and osf, whose no-hit answer is an empty card list with its count (verbatim, 2026-12-10)
    httpx_mock.add_response(
        url=re.compile(r"https://share\.osf\.io/trove/index-card-search\?.*"),
        content=(Path(__file__).parent / "fixtures" / "osf_search_empty.json").read_bytes(),
        headers={"content-type": "application/json"},
    )
    # and neurovault, whose collection table answers no match with a count of 0 (verbatim)
    httpx_mock.add_response(
        url=re.compile(r"https://neurovault\.org/collections/json\?.*"),
        content=(Path(__file__).parent / "fixtures" / "neurovault_table_empty.json").read_bytes(),
        headers={"content-type": "application/json"},
    )
    async with httpx.AsyncClient() as client:
        total, results, errors, _exp = await router.search(client, "rna")
    assert errors == {}
    ids = {r.id for r in results}
    assert "geo:GSE1" in ids
    assert {"zenodo:123", "datacite:10.5061/dryad.x"} <= ids


async def test_resolve_routes_omics_prefixes(httpx_mock: HTTPXMock, monkeypatch) -> None:
    router._RESOLVE_CACHE.clear()
    monkeypatch.delenv("NCBI_API_KEY", raising=False)
    httpx_mock.add_response(
        url="https://eutils.ncbi.nlm.nih.gov/entrez/eutils/esearch.fcgi?db=gds&term=GSE1[ACCN]+AND+gse[ETYP]&retmax=20&retmode=json",
        json={"esearchresult": {"count": "1", "idlist": ["1"]}},
    )
    httpx_mock.add_response(
        url="https://eutils.ncbi.nlm.nih.gov/entrez/eutils/esummary.fcgi?db=gds&id=1&version=2.0&retmode=json",
        json={
            "result": {
                "uids": ["1"],
                "1": {"accession": "GSE1", "title": "g", "pdat": "2024/01/01"},
            }
        },
    )
    async with httpx.AsyncClient() as client:
        r = await router.resolve(client, "geo:GSE1")
    assert r.id == "geo:GSE1"


async def test_resolve_routes_pubmed_prefix(httpx_mock: HTTPXMock, monkeypatch) -> None:
    router._RESOLVE_CACHE.clear()
    monkeypatch.delenv("NCBI_API_KEY", raising=False)
    _EUT = "https://eutils.ncbi.nlm.nih.gov/entrez/eutils"
    httpx_mock.add_response(
        url=f"{_EUT}/esummary.fcgi?db=pubmed&id=1&version=2.0&retmode=json",
        json={
            "result": {
                "uids": ["1"],
                "1": {
                    "uid": "1",
                    "title": "p",
                    "sortpubdate": "2020/01/01 00:00",
                    "authors": [],
                    "articleids": [],
                },
            }
        },
    )
    for db in ("sra", "gds", "bioproject"):
        httpx_mock.add_response(
            url=f"{_EUT}/elink.fcgi?dbfrom=pubmed&db={db}&id=1&retmode=json",
            json={"linksets": [{}]},
        )
    # abstract enrichment via efetch (no AbstractText → description stays None).
    httpx_mock.add_response(
        url=f"{_EUT}/efetch.fcgi?db=pubmed&id=1&retmode=xml",
        text="<PubmedArticleSet></PubmedArticleSet>",
    )
    async with httpx.AsyncClient() as client:
        r = await router.resolve(client, "pubmed:1")
    assert r.id == "pubmed:1"


async def test_resolve_routes_openaire_prefix(httpx_mock: HTTPXMock) -> None:
    router._RESOLVE_CACHE.clear()
    httpx_mock.add_response(
        url="https://api.openaire.eu/graph/v2/researchProducts/abc",
        json={
            "id": "abc",
            "mainTitle": "t",
            "pids": [],
            "instances": [],
            "authors": [],
            "subjects": [],
        },
    )
    async with httpx.AsyncClient() as client:
        r = await router.resolve(client, "openaire:abc")
    assert r.id == "openaire:abc"
    assert r.source == "openaire"


async def test_search_expands_organism_synonyms(httpx_mock: HTTPXMock, monkeypatch) -> None:
    monkeypatch.setattr(
        taxonomy,
        "resolve_taxon",
        AsyncMock(
            return_value=taxonomy.TaxonInfo(
                taxid=99112,
                canonical_name="Phelipanche aegyptiaca",
                synonyms=("Orobanche aegyptiaca",),
                is_plant=True,
            )
        ),
    )
    captured = {}

    async def fake_zenodo_search(client, query, *, size=10, offset=0):
        captured.setdefault("sent", []).append(query)
        return 0, []

    monkeypatch.setattr("data_aggregator_mcp.zenodo.search", fake_zenodo_search)
    async with httpx.AsyncClient() as client:
        total, results, errors, expansion = await router.search(
            client, "small RNA", organism="Orobanche aegyptiaca", sources=["zenodo"]
        )
    assert "small RNA" in whole(captured["sent"])
    assert "Phelipanche aegyptiaca" in whole(captured["sent"])
    assert "Orobanche aegyptiaca" in whole(captured["sent"])
    assert expansion is not None
    assert expansion.taxid == 99112
    assert expansion.synonyms == ["Orobanche aegyptiaca"]
    assert errors == {}


async def test_search_organism_lookup_failure_surfaces_error_and_runs_unexpanded(
    httpx_mock: HTTPXMock, monkeypatch
) -> None:
    monkeypatch.setattr(
        taxonomy, "resolve_taxon", AsyncMock(side_effect=UpstreamUnavailableError("NCBI down"))
    )
    captured = {}

    async def fake_zenodo_search(client, query, *, size=10, offset=0):
        captured.setdefault("sent", []).append(query)
        return 0, []

    monkeypatch.setattr("data_aggregator_mcp.zenodo.search", fake_zenodo_search)
    async with httpx.AsyncClient() as client:
        total, results, errors, expansion = await router.search(
            client, "small RNA", organism="Phelipanche aegyptiaca", sources=["zenodo"]
        )
    assert whole(captured["sent"]) == "small RNA"  # ran un-expanded
    assert expansion is None
    assert "taxonomy" in errors
    assert "UpstreamUnavailableError" in errors["taxonomy"]


async def test_search_no_organism_param_skips_taxonomy(monkeypatch) -> None:
    called = AsyncMock()
    monkeypatch.setattr(taxonomy, "resolve_taxon", called)

    async def fake_zenodo_search(client, query, *, size=10, offset=0):
        return 0, []

    monkeypatch.setattr("data_aggregator_mcp.zenodo.search", fake_zenodo_search)
    async with httpx.AsyncClient() as client:
        total, results, errors, expansion = await router.search(client, "rna", sources=["zenodo"])
    called.assert_not_awaited()
    assert expansion is None


def _mesh_info() -> mesh.MeshInfo:
    return mesh.MeshInfo(
        ui="D001943",
        canonical="Breast Neoplasms",
        synonyms=("Breast Cancer",),
    )


def test_or_group_neutralizes_embedded_quotes_and_drops_empties() -> None:
    # Free-text ontology labels with a stray double-quote must not break the
    # surrounding quoting handed to downstream adapters. _or_group is shared by
    # organism + disease expansion, so this pins the safety once.
    assert router._or_group(["Breast Neoplasms", 'a"b', "   ", '"']) == (
        '"Breast Neoplasms" OR "a b"'
    )


async def test_search_disease_synonym_with_quote_produces_wellformed_query(monkeypatch) -> None:
    info = mesh.MeshInfo(ui="D000001", canonical="Foo", synonyms=('bar"baz',))
    monkeypatch.setattr(mesh, "resolve_mesh", AsyncMock(return_value=info))
    captured: dict[str, str] = {}

    async def fake_zenodo_search(client, query, *, size=10, offset=0):
        captured.setdefault("sent", []).append(query)
        return 0, []

    monkeypatch.setattr("data_aggregator_mcp.zenodo.search", fake_zenodo_search)
    async with httpx.AsyncClient() as client:
        await router.search_page(client, query="q", disease="foo", sources=["zenodo"])
    # stray quote neutralized → balanced quotes, no injected boolean tokens
    assert whole(captured["sent"]).count('"') % 2 == 0
    assert "bar baz" in whole(captured["sent"])


async def test_search_expands_disease_synonyms(monkeypatch) -> None:
    monkeypatch.setattr(mesh, "resolve_mesh", AsyncMock(return_value=_mesh_info()))
    captured = {}

    async def fake_zenodo_search(client, query, *, size=10, offset=0):
        captured.setdefault("sent", []).append(query)
        return 0, []

    monkeypatch.setattr("data_aggregator_mcp.zenodo.search", fake_zenodo_search)
    async with httpx.AsyncClient() as client:
        result = await router.search_page(
            client, query="tumor rna", disease="breast cancer", sources=["zenodo"]
        )
    assert "tumor rna" in whole(captured["sent"])
    assert "Breast Neoplasms" in whole(captured["sent"])
    assert "Breast Cancer" in whole(captured["sent"])
    assert result.mesh_expansion is not None
    assert result.mesh_expansion.mesh_ui == "D001943"
    assert result.mesh_expansion.canonical_name == "Breast Neoplasms"
    assert result.mesh_expansion.synonyms == ["Breast Cancer"]
    assert result.errors == {}


async def test_search_disease_and_organism_compose_stacked_and_groups(monkeypatch) -> None:
    monkeypatch.setattr(
        taxonomy,
        "resolve_taxon",
        AsyncMock(
            return_value=taxonomy.TaxonInfo(
                taxid=9606,
                canonical_name="Homo sapiens",
                synonyms=("human",),
                is_plant=False,
            )
        ),
    )
    monkeypatch.setattr(mesh, "resolve_mesh", AsyncMock(return_value=_mesh_info()))
    captured = {}

    async def fake_zenodo_search(client, query, *, size=10, offset=0):
        captured.setdefault("sent", []).append(query)
        return 0, []

    monkeypatch.setattr("data_aggregator_mcp.zenodo.search", fake_zenodo_search)
    async with httpx.AsyncClient() as client:
        result = await router.search_page(
            client,
            query="rna",
            organism="human",
            disease="breast cancer",
            sources=["zenodo"],
        )
    q = whole(captured["sent"])
    # disease expands the ALREADY organism-expanded query → two stacked AND-groups
    assert (
        q == '((rna) AND ("Homo sapiens" OR "human")) AND ("Breast Neoplasms" OR "Breast Cancer")'
    )
    assert result.taxon_expansion is not None
    assert result.mesh_expansion is not None


async def test_search_disease_lookup_failure_surfaces_error_and_runs_unexpanded(
    monkeypatch,
) -> None:
    monkeypatch.setattr(
        mesh, "resolve_mesh", AsyncMock(side_effect=UpstreamUnavailableError("NCBI down"))
    )
    captured = {}

    async def fake_zenodo_search(client, query, *, size=10, offset=0):
        captured.setdefault("sent", []).append(query)
        return 0, []

    monkeypatch.setattr("data_aggregator_mcp.zenodo.search", fake_zenodo_search)
    async with httpx.AsyncClient() as client:
        result = await router.search_page(
            client, query="tumor rna", disease="breast cancer", sources=["zenodo"]
        )
    assert whole(captured["sent"]) == "tumor rna"  # ran un-expanded
    assert result.mesh_expansion is None
    assert "mesh" in result.errors
    assert "UpstreamUnavailableError" in result.errors["mesh"]


async def test_search_no_disease_param_skips_mesh(monkeypatch) -> None:
    called = AsyncMock()
    monkeypatch.setattr(mesh, "resolve_mesh", called)

    async def fake_zenodo_search(client, query, *, size=10, offset=0):
        return 0, []

    monkeypatch.setattr("data_aggregator_mcp.zenodo.search", fake_zenodo_search)
    async with httpx.AsyncClient() as client:
        result = await router.search_page(client, query="rna", sources=["zenodo"])
    called.assert_not_awaited()
    assert result.mesh_expansion is None


async def test_search_disease_round_trips_cursor_without_reexpanding(monkeypatch) -> None:
    resolve = AsyncMock(return_value=_mesh_info())
    monkeypatch.setattr(mesh, "resolve_mesh", resolve)
    captured: list[str] = []

    async def fake_zenodo_search(client, query, *, size=10, offset=0):
        captured.append(query)
        # return more than one page so a next_cursor is emitted
        recs = [_res(f"zenodo:{offset}", "zenodo", None)]
        return 5, recs

    monkeypatch.setattr("data_aggregator_mcp.zenodo.search", fake_zenodo_search)
    async with httpx.AsyncClient() as client:
        page1 = await router.search_page(
            client, query="tumor", disease="breast cancer", size=1, sources=["zenodo"]
        )
        assert page1.next_cursor is not None
        assert resolve.await_count == 1
        page2 = await router.search_page(client, cursor=page1.next_cursor)
    # continuation must NOT re-expand → resolve_mesh still called only once
    assert resolve.await_count == 1
    # disease is carried on the cursor (so a future change could re-expand) but the
    # echo is frozen to None on continuation, mirroring organism expansion.
    from data_aggregator_mcp import _cursor

    assert _cursor.decode(page1.next_cursor)["disease"] == "breast cancer"
    assert page2.mesh_expansion is None


def _uberon_info() -> anatomy.UberonInfo:
    return anatomy.UberonInfo(
        uberon_id="UBERON:0002107",
        canonical="liver",
        synonyms=("iecur", "jecur"),
    )


async def test_search_expands_tissue_synonyms(monkeypatch) -> None:
    monkeypatch.setattr(anatomy, "resolve_uberon", AsyncMock(return_value=_uberon_info()))
    captured = {}

    async def fake_zenodo_search(client, query, *, size=10, offset=0):
        captured.setdefault("sent", []).append(query)
        return 0, []

    monkeypatch.setattr("data_aggregator_mcp.zenodo.search", fake_zenodo_search)
    async with httpx.AsyncClient() as client:
        result = await router.search_page(client, query="rna", tissue="liver", sources=["zenodo"])
    assert whole(captured["sent"]) == '(rna) AND ("liver" OR "iecur" OR "jecur")'
    assert result.tissue_expansion is not None
    assert result.tissue_expansion.uberon_id == "UBERON:0002107"
    assert result.tissue_expansion.canonical_name == "liver"
    assert result.tissue_expansion.synonyms == ["iecur", "jecur"]
    assert result.errors == {}


async def test_search_tissue_organism_disease_compose_three_stacked_and_groups(
    monkeypatch,
) -> None:
    monkeypatch.setattr(
        taxonomy,
        "resolve_taxon",
        AsyncMock(
            return_value=taxonomy.TaxonInfo(
                taxid=9606,
                canonical_name="Homo sapiens",
                synonyms=("human",),
                is_plant=False,
            )
        ),
    )
    monkeypatch.setattr(mesh, "resolve_mesh", AsyncMock(return_value=_mesh_info()))
    monkeypatch.setattr(anatomy, "resolve_uberon", AsyncMock(return_value=_uberon_info()))
    captured = {}

    async def fake_zenodo_search(client, query, *, size=10, offset=0):
        captured.setdefault("sent", []).append(query)
        return 0, []

    monkeypatch.setattr("data_aggregator_mcp.zenodo.search", fake_zenodo_search)
    async with httpx.AsyncClient() as client:
        result = await router.search_page(
            client,
            query="rna",
            organism="human",
            disease="breast cancer",
            tissue="liver",
            sources=["zenodo"],
        )
    q = whole(captured["sent"])
    # tissue expands the ALREADY organism+disease-expanded query → three stacked groups
    assert q == (
        '(((rna) AND ("Homo sapiens" OR "human")) '
        'AND ("Breast Neoplasms" OR "Breast Cancer")) '
        'AND ("liver" OR "iecur" OR "jecur")'
    )
    assert result.taxon_expansion is not None
    assert result.mesh_expansion is not None
    assert result.tissue_expansion is not None


async def test_search_tissue_lookup_failure_surfaces_error_and_runs_unexpanded(
    monkeypatch,
) -> None:
    monkeypatch.setattr(
        anatomy,
        "resolve_uberon",
        AsyncMock(side_effect=UpstreamUnavailableError("EBI OLS down")),
    )
    captured = {}

    async def fake_zenodo_search(client, query, *, size=10, offset=0):
        captured.setdefault("sent", []).append(query)
        return 0, []

    monkeypatch.setattr("data_aggregator_mcp.zenodo.search", fake_zenodo_search)
    async with httpx.AsyncClient() as client:
        result = await router.search_page(client, query="rna", tissue="liver", sources=["zenodo"])
    assert whole(captured["sent"]) == "rna"  # ran un-expanded
    assert result.tissue_expansion is None
    assert "uberon" in result.errors
    assert "UpstreamUnavailableError" in result.errors["uberon"]


async def test_search_no_tissue_param_skips_uberon(monkeypatch) -> None:
    called = AsyncMock()
    monkeypatch.setattr(anatomy, "resolve_uberon", called)

    async def fake_zenodo_search(client, query, *, size=10, offset=0):
        return 0, []

    monkeypatch.setattr("data_aggregator_mcp.zenodo.search", fake_zenodo_search)
    async with httpx.AsyncClient() as client:
        result = await router.search_page(client, query="rna", sources=["zenodo"])
    called.assert_not_awaited()
    assert result.tissue_expansion is None


async def test_search_tissue_round_trips_cursor_without_reexpanding(monkeypatch) -> None:
    resolve = AsyncMock(return_value=_uberon_info())
    monkeypatch.setattr(anatomy, "resolve_uberon", resolve)

    async def fake_zenodo_search(client, query, *, size=10, offset=0):
        recs = [_res(f"zenodo:{offset}", "zenodo", None)]
        return 5, recs

    monkeypatch.setattr("data_aggregator_mcp.zenodo.search", fake_zenodo_search)
    async with httpx.AsyncClient() as client:
        page1 = await router.search_page(
            client, query="rna", tissue="liver", size=1, sources=["zenodo"]
        )
        assert page1.next_cursor is not None
        assert resolve.await_count == 1
        page2 = await router.search_page(client, cursor=page1.next_cursor)
    # continuation must NOT re-expand → resolve_uberon still called only once
    assert resolve.await_count == 1
    from data_aggregator_mcp import _cursor

    assert _cursor.decode(page1.next_cursor)["tissue"] == "liver"
    assert page2.tissue_expansion is None


# --- chemical (ChEBI) + assay (EDAM) expansion axes --------------------------


def _chebi_info() -> chemistry.ChebiInfo:
    return chemistry.ChebiInfo(
        chebi_id="CHEBI:27732",
        canonical="caffeine",
        synonyms=("theine", "guaranine"),
    )


def _edam_info() -> assay.EdamInfo:
    return assay.EdamInfo(
        edam_id="EDAM:topic_3169",
        canonical="ChIP-seq",
        synonyms=("ChIP-exo", "ChIP-sequencing"),
    )


async def test_search_expands_chemical_synonyms(monkeypatch) -> None:
    monkeypatch.setattr(chemistry, "resolve_chebi", AsyncMock(return_value=_chebi_info()))
    captured = {}

    async def fake_zenodo_search(client, query, *, size=10, offset=0):
        captured.setdefault("sent", []).append(query)
        return 0, []

    monkeypatch.setattr("data_aggregator_mcp.zenodo.search", fake_zenodo_search)
    async with httpx.AsyncClient() as client:
        result = await router.search_page(
            client, query="rna", chemical="caffeine", sources=["zenodo"]
        )
    assert whole(captured["sent"]) == '(rna) AND ("caffeine" OR "theine" OR "guaranine")'
    assert result.chemical_expansion is not None
    assert result.chemical_expansion.chebi_id == "CHEBI:27732"
    assert result.chemical_expansion.canonical_name == "caffeine"
    assert result.chemical_expansion.synonyms == ["theine", "guaranine"]
    assert result.errors == {}


async def test_search_expands_assay_synonyms(monkeypatch) -> None:
    monkeypatch.setattr(assay, "resolve_edam", AsyncMock(return_value=_edam_info()))
    captured = {}

    async def fake_zenodo_search(client, query, *, size=10, offset=0):
        captured.setdefault("sent", []).append(query)
        return 0, []

    monkeypatch.setattr("data_aggregator_mcp.zenodo.search", fake_zenodo_search)
    async with httpx.AsyncClient() as client:
        result = await router.search_page(client, query="rna", assay="ChIP-seq", sources=["zenodo"])
    assert whole(captured["sent"]) == '(rna) AND ("ChIP-seq" OR "ChIP-exo" OR "ChIP-sequencing")'
    assert result.assay_expansion is not None
    assert result.assay_expansion.edam_id == "EDAM:topic_3169"
    assert result.assay_expansion.canonical_name == "ChIP-seq"
    assert result.assay_expansion.synonyms == ["ChIP-exo", "ChIP-sequencing"]
    assert result.errors == {}


async def test_search_chemical_assay_chain_after_tissue(monkeypatch) -> None:
    monkeypatch.setattr(anatomy, "resolve_uberon", AsyncMock(return_value=_uberon_info()))
    monkeypatch.setattr(chemistry, "resolve_chebi", AsyncMock(return_value=_chebi_info()))
    monkeypatch.setattr(assay, "resolve_edam", AsyncMock(return_value=_edam_info()))
    captured = {}

    async def fake_zenodo_search(client, query, *, size=10, offset=0):
        captured.setdefault("sent", []).append(query)
        return 0, []

    monkeypatch.setattr("data_aggregator_mcp.zenodo.search", fake_zenodo_search)
    async with httpx.AsyncClient() as client:
        result = await router.search_page(
            client,
            query="rna",
            tissue="liver",
            chemical="caffeine",
            assay="ChIP-seq",
            sources=["zenodo"],
        )
    # tissue → chemical → assay, each ANDing onto the prior expansion (stacked groups)
    assert whole(captured["sent"]) == (
        '(((rna) AND ("liver" OR "iecur" OR "jecur")) '
        'AND ("caffeine" OR "theine" OR "guaranine")) '
        'AND ("ChIP-seq" OR "ChIP-exo" OR "ChIP-sequencing")'
    )
    assert result.tissue_expansion is not None
    assert result.chemical_expansion is not None
    assert result.assay_expansion is not None


async def test_search_chemical_lookup_failure_surfaces_error_and_runs_unexpanded(
    monkeypatch,
) -> None:
    monkeypatch.setattr(
        chemistry,
        "resolve_chebi",
        AsyncMock(side_effect=UpstreamUnavailableError("EBI OLS down")),
    )
    captured = {}

    async def fake_zenodo_search(client, query, *, size=10, offset=0):
        captured.setdefault("sent", []).append(query)
        return 0, []

    monkeypatch.setattr("data_aggregator_mcp.zenodo.search", fake_zenodo_search)
    async with httpx.AsyncClient() as client:
        result = await router.search_page(
            client, query="rna", chemical="caffeine", sources=["zenodo"]
        )
    assert whole(captured["sent"]) == "rna"  # ran un-expanded
    assert result.chemical_expansion is None
    assert "chebi" in result.errors
    assert "UpstreamUnavailableError" in result.errors["chebi"]


async def test_search_assay_lookup_failure_surfaces_error_and_runs_unexpanded(
    monkeypatch,
) -> None:
    monkeypatch.setattr(
        assay,
        "resolve_edam",
        AsyncMock(side_effect=UpstreamUnavailableError("EBI OLS down")),
    )
    captured = {}

    async def fake_zenodo_search(client, query, *, size=10, offset=0):
        captured.setdefault("sent", []).append(query)
        return 0, []

    monkeypatch.setattr("data_aggregator_mcp.zenodo.search", fake_zenodo_search)
    async with httpx.AsyncClient() as client:
        result = await router.search_page(client, query="rna", assay="ChIP-seq", sources=["zenodo"])
    assert whole(captured["sent"]) == "rna"  # ran un-expanded
    assert result.assay_expansion is None
    assert "edam" in result.errors
    assert "UpstreamUnavailableError" in result.errors["edam"]


async def test_search_no_chemical_assay_params_skip_lookups(monkeypatch) -> None:
    chebi = AsyncMock()
    edam = AsyncMock()
    monkeypatch.setattr(chemistry, "resolve_chebi", chebi)
    monkeypatch.setattr(assay, "resolve_edam", edam)

    async def fake_zenodo_search(client, query, *, size=10, offset=0):
        return 0, []

    monkeypatch.setattr("data_aggregator_mcp.zenodo.search", fake_zenodo_search)
    async with httpx.AsyncClient() as client:
        result = await router.search_page(client, query="rna", sources=["zenodo"])
    chebi.assert_not_awaited()
    edam.assert_not_awaited()
    assert result.chemical_expansion is None
    assert result.assay_expansion is None


async def test_search_chemical_assay_round_trip_cursor_without_reexpanding(monkeypatch) -> None:
    chebi = AsyncMock(return_value=_chebi_info())
    edam = AsyncMock(return_value=_edam_info())
    monkeypatch.setattr(chemistry, "resolve_chebi", chebi)
    monkeypatch.setattr(assay, "resolve_edam", edam)

    async def fake_zenodo_search(client, query, *, size=10, offset=0):
        recs = [_res(f"zenodo:{offset}", "zenodo", None)]
        return 5, recs

    monkeypatch.setattr("data_aggregator_mcp.zenodo.search", fake_zenodo_search)
    async with httpx.AsyncClient() as client:
        page1 = await router.search_page(
            client,
            query="rna",
            chemical="caffeine",
            assay="ChIP-seq",
            size=1,
            sources=["zenodo"],
        )
        assert page1.next_cursor is not None
        assert chebi.await_count == 1
        assert edam.await_count == 1
        page2 = await router.search_page(client, cursor=page1.next_cursor)
    # continuation must NOT re-expand → resolvers still called only once
    assert chebi.await_count == 1
    assert edam.await_count == 1
    from data_aggregator_mcp import _cursor

    decoded = _cursor.decode(page1.next_cursor)
    assert decoded["chemical"] == "caffeine"
    assert decoded["assay"] == "ChIP-seq"
    assert page2.chemical_expansion is None
    assert page2.assay_expansion is None


def _plant_info() -> taxonomy.TaxonInfo:
    return taxonomy.TaxonInfo(
        taxid=99112,
        canonical_name="Phelipanche aegyptiaca",
        synonyms=("Orobanche aegyptiaca",),
        is_plant=True,
    )


async def test_enrich_resource_fills_taxa_and_plant_crosslink(monkeypatch) -> None:
    monkeypatch.setattr(taxonomy, "resolve_taxon", AsyncMock(return_value=_plant_info()))
    r = DataResource(
        id="geo:GSE1",
        source="geo",
        kind="study",
        title="t",
        organism=["Phelipanche aegyptiaca"],
    )
    async with httpx.AsyncClient() as client:
        out = await router._enrich_resource(client, r)
    assert [(t.taxid, t.name) for t in out.taxa] == [(99112, "Phelipanche aegyptiaca")]
    assert ("described_in", "plant-genomics:taxid:99112") in [
        (lnk.rel, lnk.target_id) for lnk in out.links
    ]


async def test_enrich_resource_non_plant_has_no_crosslink(monkeypatch) -> None:
    info = taxonomy.TaxonInfo(
        taxid=9606, canonical_name="Homo sapiens", synonyms=(), is_plant=False
    )
    monkeypatch.setattr(taxonomy, "resolve_taxon", AsyncMock(return_value=info))
    r = DataResource(
        id="sra:SRX1",
        source="sra",
        kind="sequencing_run",
        title="t",
        organism=["Homo sapiens"],
    )
    async with httpx.AsyncClient() as client:
        out = await router._enrich_resource(client, r)
    assert [t.taxid for t in out.taxa] == [9606]
    assert out.links == []


async def test_enrich_skips_resource_without_organism(monkeypatch) -> None:
    called = AsyncMock()
    monkeypatch.setattr(taxonomy, "resolve_taxon", called)
    r = DataResource(id="zenodo:1", source="zenodo", kind="dataset", title="t")
    async with httpx.AsyncClient() as client:
        out = await router._enrich(client, [r], {})
    called.assert_not_awaited()
    assert out[0].taxa == []


async def test_search_enriches_results(monkeypatch) -> None:
    monkeypatch.setattr(taxonomy, "resolve_taxon", AsyncMock(return_value=_plant_info()))

    async def fake_omics_search(client, sub, query, *, size=10, offset=0):
        if sub != "geo":
            return 0, []
        return 1, [
            DataResource(
                id="geo:GSE1",
                source="geo",
                kind="study",
                title="t",
                organism=["Phelipanche aegyptiaca"],
            )
        ]

    monkeypatch.setattr("data_aggregator_mcp.omics.search_subsource", fake_omics_search)
    async with httpx.AsyncClient() as client:
        total, results, errors, _exp = await router.search(client, "x", sources=["omics"])
    assert results[0].taxa[0].taxid == 99112
    assert any(lnk.target_id == "plant-genomics:taxid:99112" for lnk in results[0].links)


async def test_search_enrichment_failure_surfaces_taxonomy_error(monkeypatch) -> None:
    monkeypatch.setattr(
        taxonomy, "resolve_taxon", AsyncMock(side_effect=UpstreamUnavailableError("down"))
    )

    async def fake_omics_search(client, sub, query, *, size=10, offset=0):
        if sub != "geo":
            return 0, []
        return 1, [
            DataResource(
                id="geo:GSE1",
                source="geo",
                kind="study",
                title="t",
                organism=["Phelipanche aegyptiaca"],
            )
        ]

    monkeypatch.setattr("data_aggregator_mcp.omics.search_subsource", fake_omics_search)
    async with httpx.AsyncClient() as client:
        total, results, errors, _exp = await router.search(client, "x", sources=["omics"])
    assert "taxonomy" in errors
    assert results[0].taxa == []  # enrichment failed but the result still returned


async def test_enrich_resource_dedups_same_taxid_from_two_names(monkeypatch) -> None:
    # two raw organism strings resolving to the SAME taxid → one Taxon, one link
    monkeypatch.setattr(taxonomy, "resolve_taxon", AsyncMock(return_value=_plant_info()))
    r = DataResource(
        id="geo:GSE1",
        source="geo",
        kind="study",
        title="t",
        organism=["Orobanche aegyptiaca", "Phelipanche aegyptiaca"],
    )
    async with httpx.AsyncClient() as client:
        out = await router._enrich_resource(client, r)
    assert len(out.taxa) == 1 and out.taxa[0].taxid == 99112
    assert len([lnk for lnk in out.links if lnk.target_id == "plant-genomics:taxid:99112"]) == 1


async def test_resolve_enriches_with_taxon(httpx_mock: HTTPXMock, monkeypatch) -> None:
    router._RESOLVE_CACHE.clear()
    monkeypatch.delenv("NCBI_API_KEY", raising=False)
    monkeypatch.setattr(taxonomy, "resolve_taxon", AsyncMock(return_value=_plant_info()))
    httpx_mock.add_response(
        url="https://eutils.ncbi.nlm.nih.gov/entrez/eutils/esearch.fcgi?db=gds&term=GSE1[ACCN]+AND+gse[ETYP]&retmax=20&retmode=json",
        json={"esearchresult": {"count": "1", "idlist": ["1"]}},
    )
    httpx_mock.add_response(
        url="https://eutils.ncbi.nlm.nih.gov/entrez/eutils/esummary.fcgi?db=gds&id=1&version=2.0&retmode=json",
        json={
            "result": {
                "uids": ["1"],
                "1": {
                    "accession": "GSE1",
                    "title": "g",
                    "pdat": "2024/01/01",
                    "taxon": "Phelipanche aegyptiaca",
                },
            }
        },
    )
    async with httpx.AsyncClient() as client:
        r = await router.resolve(client, "geo:GSE1")
    assert r.taxa[0].taxid == 99112
    assert any(lnk.target_id == "plant-genomics:taxid:99112" for lnk in r.links)


async def test_resolve_survives_taxonomy_failure(httpx_mock: HTTPXMock, monkeypatch) -> None:
    router._RESOLVE_CACHE.clear()
    monkeypatch.delenv("NCBI_API_KEY", raising=False)
    monkeypatch.setattr(
        taxonomy, "resolve_taxon", AsyncMock(side_effect=UpstreamUnavailableError("down"))
    )
    httpx_mock.add_response(
        url="https://eutils.ncbi.nlm.nih.gov/entrez/eutils/esearch.fcgi?db=gds&term=GSE1[ACCN]+AND+gse[ETYP]&retmax=20&retmode=json",
        json={"esearchresult": {"count": "1", "idlist": ["1"]}},
    )
    httpx_mock.add_response(
        url="https://eutils.ncbi.nlm.nih.gov/entrez/eutils/esummary.fcgi?db=gds&id=1&version=2.0&retmode=json",
        json={
            "result": {
                "uids": ["1"],
                "1": {
                    "accession": "GSE1",
                    "title": "g",
                    "pdat": "2024/01/01",
                    "taxon": "Phelipanche aegyptiaca",
                },
            }
        },
    )
    async with httpx.AsyncClient() as client:
        r = await router.resolve(client, "geo:GSE1")
    assert r.id == "geo:GSE1"  # core record returned
    assert r.taxa == []  # enrichment degraded gracefully


async def test_enrich_resource_mixed_plant_and_non_plant(monkeypatch) -> None:
    plant = taxonomy.TaxonInfo(
        taxid=99112,
        canonical_name="Phelipanche aegyptiaca",
        synonyms=(),
        is_plant=True,
    )
    animal = taxonomy.TaxonInfo(
        taxid=9606,
        canonical_name="Homo sapiens",
        synonyms=(),
        is_plant=False,
    )

    async def fake_resolve(client, name):
        return plant if name == "Phelipanche aegyptiaca" else animal

    monkeypatch.setattr(taxonomy, "resolve_taxon", fake_resolve)
    r = DataResource(
        id="sra:SRX1",
        source="sra",
        kind="sequencing_run",
        title="t",
        organism=["Phelipanche aegyptiaca", "Homo sapiens"],
    )
    async with httpx.AsyncClient() as client:
        out = await router._enrich_resource(client, r)
    assert {t.taxid for t in out.taxa} == {99112, 9606}  # both normalized
    plant_links = [lnk.target_id for lnk in out.links if lnk.rel == "described_in"]
    assert plant_links == ["plant-genomics:taxid:99112"]  # only the plant gets a cross-link


@_live_only
async def test_live_search_synonym_expansion_fires() -> None:
    taxonomy._CACHE.clear()
    async with httpx.AsyncClient() as client:
        total, results, errors, expansion = await router.search(
            client, "small RNA", organism="Phelipanche aegyptiaca", sources=["literature"]
        )
    assert expansion is not None
    assert expansion.taxid == 99112
    assert expansion.synonyms  # non-empty: at least one synonym was added
    assert "taxonomy" not in errors


@_live_only
async def test_live_pagination_walks_zenodo_datacite(monkeypatch: pytest.MonkeyPatch) -> None:
    """Real-execution boundary probe: page 2 (via next_cursor) resumes each live stream
    at the position the cursor recorded and repeats nothing from page 1.

    Zenodo and DataCite are each searched as three streams (title-matched deposits, other
    title matches, the rest; 0b0e1a1), each with its own offset in the cursor. A call is
    filed under its stream by the query the router sent it. A live index can move a record
    across the page boundary between the two requests (DataCite records with tied
    relevance swap order). A repeat is traced to its cause from what each upstream
    returned (``_repeat_cause``): a record the cursor never recorded, or one page 2 emitted
    from a position the cursor marked as returned, is the router's fault and fails at
    once; a record the upstream served again at a new position means the upstream moved
    it, and the walk is retried."""
    from data_aggregator_mcp import datacite, zenodo

    names = ("zenodo", "datacite")
    page = [1]
    # (page, stream, offset) -> ids, upstream order
    returned: dict[tuple[int, str, int], list[str]] = {}

    def stream_of(name: str, deposits: str, query: str) -> str:
        if query.endswith(f" AND NOT {deposits}"):
            return f"{name}/title"
        if query.endswith(f" AND {deposits}"):
            return f"{name}/deposits"
        return name

    def recording(name, module):
        real = module.search

        async def search(client, query, *args, **kwargs):
            total, recs = await real(client, query, *args, **kwargs)
            key = (page[0], stream_of(name, module.DEPOSIT_CLAUSE, query), kwargs.get("offset", 0))
            returned[key] = [r.id for r in recs]
            return total, recs

        return search

    monkeypatch.setattr(zenodo, "search", recording("zenodo", zenodo))
    monkeypatch.setattr(datacite, "search", recording("datacite", datacite))

    moved: list[str] = []
    for _ in range(3):
        returned.clear()
        async with httpx.AsyncClient() as client:
            page[0] = 1
            p1 = await router.search_page(client, query="climate", size=5, sources=list(names))
            assert p1.next_cursor is not None
            state = _cursor.decode(p1.next_cursor)
            page[0] = 2
            p2 = await router.search_page(client, cursor=p1.next_cursor)
        offsets, ahead = state["offsets"], state.get("ahead", {})
        streams = {s for s in offsets if s.split("/", 1)[0] in names}
        # Positive control: the split is live, so the per-stream checks below see streams.
        assert {"zenodo/deposits", "datacite/deposits"} <= streams, offsets
        first = {s: returned.get((1, s, 0), []) for s in streams}
        ids1 = [r.id for r in p1.results]
        ids2 = {r.id for r in p2.results}
        assert ids1 and ids2
        # Every page-1 record sits at a position its stream's cursor marks as returned.
        for rid in ids1:
            homes = [s for s in streams if rid in first[s]]
            assert homes, (rid, "emitted on page 1 but no stream returned it")
            assert any(
                first[s].index(rid) < offsets[s]
                or first[s].index(rid) - offsets[s] in ahead.get(s, [])
                for s in homes
            ), (rid, homes, offsets, ahead)
        # Page 2 asked every stream to resume exactly where the cursor said.
        assert {(s, o) for p, s, o in returned if p == 2 and o} == {
            (s, offsets[s]) for s in streams if offsets[s]
        }
        repeats = [i for i in ids1 if i in ids2]
        if not repeats:
            return
        causes = {}
        for rid in repeats:
            s = next(s for s in streams if rid in first[s])
            causes[rid] = _repeat_cause(
                rid, first[s], returned.get((2, s, offsets[s]), []), offsets[s], ahead.get(s, [])
            )
        router_faults = {r: c for r, c in causes.items() if c != "upstream"}
        assert not router_faults, (router_faults, state)
        moved = repeats
    pytest.fail(f"upstream moved records across the page boundary in 3 walks: {moved}")


def _repeat_cause(
    rid: str, page1: list[str], page2: list[str], offset: int, ahead: list[int]
) -> str:
    """Why one stream's record ``rid`` is on both pages. ``page1`` is the stream's reply
    at offset 0, ``page2`` its reply at the cursor's ``offset`` (index 0 = that
    position), ``ahead`` the positions past ``offset`` the cursor marked as returned."""
    pos = page1.index(rid)
    if not (pos < offset or pos - offset in ahead):
        return "router: emitted on page 1 but not recorded in the cursor"
    if rid in page2 and page2.index(rid) in ahead:
        return "router: re-emitted a position the cursor marked as returned"
    return "upstream"  # the cursor was right; the upstream served the record again


def test_repeat_cause_tells_a_router_fault_from_an_upstream_move() -> None:
    # The upstream moved "a" (returned at position 0) to position 2, past the offset.
    assert _repeat_cause("a", ["a", "b", "c"], ["a", "c", "d"], 2, []) == "upstream"
    # Page 1 emitted "c" (position 2) but the cursor stopped at 1 and marked nothing ahead.
    assert _repeat_cause("c", ["a", "b", "c"], ["b", "c"], 1, []).startswith("router: emitted")
    # "c" was returned ahead (position 2 = offset 1 + 1) and page 2 emitted it again from
    # that same position: the router ignored its own ahead list, the upstream did not move.
    assert _repeat_cause("c", ["a", "b", "c", "d"], ["b", "c", "d"], 1, [1]).startswith(
        "router: re-emitted"
    )
    # Same ahead entry, but the upstream moved "c" to position 3: not the router's fault.
    assert _repeat_cause("c", ["a", "b", "c", "d"], ["b", "x", "c"], 1, [1]) == "upstream"


@_live_only
async def test_live_relate_emits_real_hint() -> None:
    """Real-execution boundary probe: two live SRA runs from one study must get a
    shared_accession hint on that study, and a run from another study must stay out of it.
    The runs are found at runtime (never fabricated): resolve a run from a live omics
    search, take its SRA study accession, and search that accession for a sibling run.
    Relating the top search results instead passed only when two of them happened to come
    from one study; on 2026-09-29 the top 8 came from 8 studies and no hint fired.
    Runs come from the SRA stream itself: through ``search_page`` the ranking lists records
    naming every query word first, and run titles rarely say "RNA-seq" (2026-10-12: the
    first SRA run was 30th of 56, behind BioProject and GEO, so the top 20 held none).
    The control comes from a second query: one submission can fill the newest runs of a
    query (2026-10-18: all 20 "RNA-seq" runs were from SRP746816).
    """
    from data_aggregator_mcp import omics

    def study_in(r) -> str | None:
        return next((a for a in r.accessions if a.startswith(("SRP", "ERP", "DRP"))), None)

    async with httpx.AsyncClient(follow_redirects=True) as client:
        runs = [r.id for r in (await omics.search_subsource(client, "sra", "RNA-seq", size=20))[1]]
        pair: list[str] = []
        study = None
        for rid in runs:
            study = study_in(await router.resolve(client, rid))
            if study is None:
                continue
            sib = (await omics.search_subsource(client, "sra", study, size=10))[1]
            # A text search can return a run from another study; pair only a sibling
            # whose own record carries the study, so a missing hint can only be relate's.
            for sid in [x.id for x in sib if x.id != rid]:
                if study in (await router.resolve(client, sid)).accessions:
                    pair = [rid, sid]
                    break
            if pair:
                break
        assert pair, f"no live SRA run in {runs} has a resolved sibling run in its study"
        others = [
            r.id for r in (await omics.search_subsource(client, "sra", "ChIP-seq", size=20))[1]
        ]
        other = None
        for rid in others:
            s = study_in(await router.resolve(client, rid))
            if s is not None and s != study:
                other = rid
                break
        assert other, f"no live SRA run in {others} is from a study other than {study}"
        out = await router.relate(client, [*pair, other])
    assert out.errors == {} and len(out.resolved) == 3, out
    # every hint is well-formed: >=2 distinct resources and a non-empty evidence key
    for h in out.hints:
        assert len(set(h.resources)) >= 2
        assert h.key
    on_study = [h for h in out.hints if h.kind == "shared_accession" and h.key == study]
    assert [set(h.resources) for h in on_study] == [set(pair)], (
        f"expected one {study} hint joining {pair} and not {other}; got {out.hints!r}"
    )


# --- Task 8: search_page pagination + filters ----------------------------------


def _pres(rid, *, doi=None, year=2020, kind="dataset", source="zenodo"):
    return DataResource(id=rid, source=source, kind=kind, title=rid, doi=doi, year=year)


def _mock_adapter(monkeypatch, name, pages):
    """pages: dict offset -> (total, [DataResource]). search() looks up by offset.

    A pushdown adapter (zenodo, datacite) is sent ``filters=``; the mock accepts and
    IGNORES it, i.e. plays an upstream that returns records the filter should have
    excluded — so the router's post-filter, the correctness net, is what these tests pin."""

    async def search(client, query, *, size, offset=0, filters=None):
        return pages.get(offset, (0, []))

    adapter = router._ADAPTERS[name]
    monkeypatch.setattr(adapter, "search", search)
    subs = getattr(adapter, "SUBSOURCES", None)
    if subs:
        # The router pages a composite source per sub-source; route `pages` through the
        # first one so no mocked adapter can fall through to a live sub-source.
        async def search_subsource(client, sub, query, *, size, offset=0):
            return (
                await search(client, query, size=size, offset=offset) if sub == subs[0] else (0, [])
            )

        monkeypatch.setattr(adapter, "search_subsource", search_subsource)


async def test_fresh_search_sets_next_cursor_when_full_window(monkeypatch) -> None:
    _mock_adapter(
        monkeypatch,
        "zenodo",
        {0: (100, [_pres(f"z{i}", doi=f"10.z/{i}") for i in range(10)])},
    )
    for n in ("datacite", "omics", "literature"):
        _mock_adapter(monkeypatch, n, {0: (0, [])})
    async with httpx.AsyncClient(
        transport=httpx.MockTransport(lambda r: httpx.Response(200, json={}))
    ) as client:
        page = await router.search_page(client, query="q", size=10)
    assert page.next_cursor is not None


async def test_continuation_advances_offsets(monkeypatch) -> None:
    _mock_adapter(
        monkeypatch,
        "zenodo",
        {
            0: (100, [_pres(f"z{i}", doi=f"10.z/{i}") for i in range(10)]),
            10: (100, [_pres(f"z{i}", doi=f"10.z/{i}") for i in range(10, 20)]),
        },
    )
    for n in ("datacite", "omics", "literature"):
        _mock_adapter(monkeypatch, n, {0: (0, []), 10: (0, [])})
    async with httpx.AsyncClient(
        transport=httpx.MockTransport(lambda r: httpx.Response(200, json={}))
    ) as client:
        p1 = await router.search_page(client, query="q", size=10)
        assert p1.next_cursor is not None
        p2 = await router.search_page(client, cursor=p1.next_cursor)
    ids1 = {r.id for r in p1.results}
    ids2 = {r.id for r in p2.results}
    assert ids1.isdisjoint(ids2)  # page 2 walked deeper


async def test_filter_stall_is_avoided(monkeypatch) -> None:
    # all page-1 records are year=1999 (filtered out by published_after=2010);
    # page-2 records pass. Offsets MUST advance past the rejected page.
    _mock_adapter(
        monkeypatch,
        "zenodo",
        {
            0: (100, [_pres(f"z{i}", doi=f"10.z/{i}", year=1999) for i in range(10)]),
            10: (100, [_pres(f"z{i}", doi=f"10.z/{i}", year=2015) for i in range(10, 20)]),
        },
    )
    for n in ("datacite", "omics", "literature"):
        _mock_adapter(monkeypatch, n, {0: (0, []), 10: (0, [])})
    async with httpx.AsyncClient(
        transport=httpx.MockTransport(lambda r: httpx.Response(200, json={}))
    ) as client:
        p1 = await router.search_page(client, query="q", size=10, published_after=2010)
    assert p1.results == [] and p1.next_cursor is not None  # advanced, not stalled


async def test_year_and_kind_filters(monkeypatch) -> None:
    recs = [
        _pres("a", doi="10/a", year=2005, kind="dataset"),
        _pres("b", doi="10/b", year=2018, kind="dataset"),
        _pres("c", doi="10/c", year=2018, kind="publication"),
        _pres("d", doi="10/d", year=None, kind="dataset"),
    ]
    _mock_adapter(monkeypatch, "zenodo", {0: (4, recs)})
    for n in ("datacite", "omics", "literature"):
        _mock_adapter(monkeypatch, n, {0: (0, [])})
    async with httpx.AsyncClient(
        transport=httpx.MockTransport(lambda r: httpx.Response(200, json={}))
    ) as client:
        p = await router.search_page(
            client, query="q", size=10, published_after=2010, kind="dataset"
        )
    # 2018 dataset only; c wrong kind, a too old, d year=None dropped
    assert {r.id for r in p.results} == {"b"}


async def test_unknown_kind_rejected() -> None:
    async with httpx.AsyncClient(
        transport=httpx.MockTransport(lambda r: httpx.Response(200, json={}))
    ) as client:
        with pytest.raises(ValidationError):
            await router.search_page(client, query="q", kind="nonsense")


async def test_corrupt_cursor_rejected() -> None:
    async with httpx.AsyncClient(
        transport=httpx.MockTransport(lambda r: httpx.Response(200, json={}))
    ) as client:
        with pytest.raises(ValidationError):
            await router.search_page(client, cursor="garbage!!")


async def test_neither_query_nor_cursor_rejected() -> None:
    async with httpx.AsyncClient(
        transport=httpx.MockTransport(lambda r: httpx.Response(200, json={}))
    ) as client:
        with pytest.raises(ValidationError):
            await router.search_page(client, size=10)


async def test_page1_unfiltered_matches_legacy(monkeypatch) -> None:
    recs = [_pres(f"z{i}", doi=f"10.z/{i}") for i in range(5)]
    _mock_adapter(monkeypatch, "zenodo", {0: (5, recs)})
    for n in ("datacite", "omics", "literature"):
        _mock_adapter(monkeypatch, n, {0: (0, [])})
    async with httpx.AsyncClient(
        transport=httpx.MockTransport(lambda r: httpx.Response(200, json={}))
    ) as client:
        legacy = await router.search(client, "q", size=10)  # old 4-tuple
        page = await router.search_page(client, query="q", size=10)
    assert [r.id for r in legacy[1]] == [r.id for r in page.results]


async def test_more_uses_upstream_total_not_window_length(monkeypatch) -> None:
    """Regression: a paged adapter returns < size records (page-boundary slice)
    yet still has rows past its offset. ``more`` must key off the upstream total,
    not ``len(recs) == size`` — else pagination stops prematurely and loses the
    deeper results.
    """
    # zenodo reports 100 total hits but this window yields only 6 records
    # (as the offset-slice would produce mid-stream), and all are consumed.
    _mock_adapter(
        monkeypatch,
        "zenodo",
        {0: (100, [_pres(f"z{i}", doi=f"10.z/{i}") for i in range(6)])},
    )
    for n in ("datacite", "omics", "literature"):
        _mock_adapter(monkeypatch, n, {0: (0, [])})
    async with httpx.AsyncClient(
        transport=httpx.MockTransport(lambda r: httpx.Response(200, json={}))
    ) as client:
        page = await router.search_page(client, query="q", size=10)
    assert len(page.results) == 6
    assert page.next_cursor is not None  # 6 consumed < 100 total → more remains


async def test_empty_page_with_nonzero_total_does_not_loop(monkeypatch) -> None:
    """Regression (review M1): an adapter reporting total>0 but returning no
    records must NOT emit a next_cursor — offsets cannot advance on an empty
    page, so a cursor would replay the same window forever.
    """
    _mock_adapter(monkeypatch, "zenodo", {0: (50, [])})
    for n in ("datacite", "omics", "literature"):
        _mock_adapter(monkeypatch, n, {0: (0, [])})
    async with httpx.AsyncClient(
        transport=httpx.MockTransport(lambda r: httpx.Response(200, json={}))
    ) as client:
        page = await router.search_page(client, query="q", size=10)
    assert page.results == []
    assert page.next_cursor is None  # no candidates fetched → terminate, don't loop


@_live_only
async def test_live_orcid_funding_relations_extraction() -> None:
    """Real-execution boundary probe: against the live Zenodo + DataCite APIs,
    confirm the new metadata extraction (creator ORCID, funding, related links)
    fires on real response shapes — not just synthetic fixtures.
    """
    async with httpx.AsyncClient() as client:
        # Zenodo authors commonly carry ORCID iDs.
        _t, zen, _e, _x = await router.search(client, "genomics", size=25, sources=["zenodo"])
        # DataCite records commonly carry relatedIdentifiers and/or fundingReferences.
        _t, dc, _e2, _x2 = await router.search(client, "climate", size=25, sources=["datacite"])
    # creators are always structured Creator objects now (well-typed live).
    assert all(hasattr(c, "name") for r in zen + dc for c in r.creators)
    assert any(c.orcid for r in zen for c in r.creators), "no live Zenodo creator ORCID found"
    assert any(r.links for r in dc) or any(r.funding for r in dc), (
        "no live DataCite related-links or funding found"
    )


@pytest.mark.asyncio
async def test_resolve_is_cached_by_id(monkeypatch):
    router._RESOLVE_CACHE.clear()
    calls = {"n": 0}

    async def fake_zenodo_resolve(client, rid):
        calls["n"] += 1
        return DataResource(id="zenodo:1", source="zenodo", kind="dataset", title="X")

    monkeypatch.setattr(router.zenodo, "resolve", fake_zenodo_resolve)
    first = await router.resolve(None, "zenodo:1")
    second = await router.resolve(None, "zenodo:1")
    assert calls["n"] == 1  # second served from cache
    # A copy of the cached record, not the record itself (a caller may edit what it got).
    assert second == first and second is not first


@pytest.mark.asyncio
async def test_search_semantic_reorders_window(monkeypatch):
    async def fake_zen_search(client, query, *, size, offset=0):
        return 2, [
            DataResource(id="zenodo:a", source="zenodo", kind="dataset", title="apple"),
            DataResource(id="zenodo:b", source="zenodo", kind="dataset", title="banana"),
        ]

    monkeypatch.setattr(router.zenodo, "search", fake_zen_search)

    async def fake_rerank(client, query, resources):
        return list(reversed(resources)), None

    monkeypatch.setattr(router.embeddings, "rerank", fake_rerank)

    r = await router.search_page(None, query="fruit", size=10, sources=["zenodo"], rank="semantic")
    assert [x.id for x in r.results] == ["zenodo:b", "zenodo:a"]


@pytest.mark.asyncio
async def test_search_semantic_failsoft_keeps_order_and_notes_error(monkeypatch):
    async def fake_zen_search(client, query, *, size, offset=0):
        return 1, [DataResource(id="zenodo:a", source="zenodo", kind="dataset", title="apple")]

    monkeypatch.setattr(router.zenodo, "search", fake_zen_search)

    async def fake_rerank(client, query, resources):
        return resources, "unavailable"

    monkeypatch.setattr(router.embeddings, "rerank", fake_rerank)

    r = await router.search_page(None, query="x", size=10, sources=["zenodo"], rank="semantic")
    assert [x.id for x in r.results] == ["zenodo:a"]
    assert r.errors.get("semantic") == "unavailable"


async def test_resolve_sets_version_status(monkeypatch) -> None:
    import httpx

    from data_aggregator_mcp import router
    from data_aggregator_mcp.models import DataResource, Link

    async def fake_zenodo_resolve(client, rid):
        return DataResource(
            id="zenodo:1",
            source="zenodo",
            kind="dataset",
            title="t",
            links=[Link(rel="is_previous_version_of", target_id="zenodo:2")],
        )

    monkeypatch.setattr("data_aggregator_mcp.zenodo.resolve", fake_zenodo_resolve)
    router._RESOLVE_CACHE.clear()
    async with httpx.AsyncClient() as client:
        r = await router.resolve(client, "zenodo:1")
    assert r.is_latest is False
    assert r.superseded_by == "zenodo:2"


def test_dataone_and_omicsdi_registered_in_precedence_order():
    names = list(router._ADAPTERS)
    assert "dataone" in names and "omicsdi" in names
    # dataone before datacite (keep the verified copy on a DOI tie); omicsdi after
    # the DOI-bearing backends; openml + pdb + gwas + biostudies registered last.
    assert names.index("dataone") < names.index("datacite")
    assert names.index("datacite") < names.index("omicsdi")
    assert names[-1] == "biostudies"


@pytest.mark.asyncio
async def test_resolve_routes_dataone_prefix(monkeypatch):
    called = {}

    async def fake(client, rid):
        called["rid"] = rid
        from data_aggregator_mcp.models import DataResource

        return DataResource(id=rid, source="dataone", kind="dataset", title="t")

    monkeypatch.setattr("data_aggregator_mcp.dataone.resolve", fake)
    async with httpx.AsyncClient() as c:
        r = await router.resolve(c, "dataone:doi:10.5/x")
    assert called["rid"] == "dataone:doi:10.5/x" and r.source == "dataone"


@pytest.mark.asyncio
async def test_resolve_routes_omicsdi_prefix(monkeypatch):
    async def fake(client, rid):
        from data_aggregator_mcp.models import DataResource

        return DataResource(id=rid, source="omicsdi", kind="study", title="t")

    monkeypatch.setattr("data_aggregator_mcp.omicsdi.resolve", fake)
    async with httpx.AsyncClient() as c:
        r = await router.resolve(c, "omicsdi:pride:PXD000001")
    assert r.source == "omicsdi"


@pytest.mark.asyncio
async def test_resolve_sets_access_modes(monkeypatch) -> None:
    from data_aggregator_mcp import operate
    from data_aggregator_mcp.models import FileEntry

    res = DataResource(
        id="zenodo:1",
        source="zenodo",
        kind="dataset",
        title="t",
        files=[FileEntry(name="d.parquet", url="https://h/d.parquet")],
    )

    async def fake_zenodo_resolve(client, rid):
        return res

    monkeypatch.setattr(router.zenodo, "resolve", fake_zenodo_resolve)
    monkeypatch.setattr(operate, "OPERATE_AVAILABLE", True)
    async with httpx.AsyncClient() as c:
        out = await router.resolve(c, "zenodo:1")
    assert "sql" in out.access_modes and "fetch" in out.access_modes


@pytest.mark.asyncio
async def test_access_modes_are_empty_for_a_record_fetch_refuses(monkeypatch) -> None:
    """A-M4 (audit 2026-09-27): access_modes said fetch/sql whenever a file had a URL,
    while fetch refused the record by a separate gate — a Dryad CSV record (bot-challenge
    gated, 403 live) and a NASA CMR granule (no fetch backend) advertised modes that
    always fail. access_modes now asks the fetch gate itself."""
    from data_aggregator_mcp import operate
    from data_aggregator_mcp.models import FileEntry

    csv = [FileEntry(name="d.csv", url="https://h/d.csv")]

    def fake(res):
        async def _resolve(client, rid):
            return res

        return _resolve

    dryad = DataResource(
        id="datacite:10.5061/dryad.am4", source="dryad", kind="dataset", title="t", files=csv
    )
    cmr = DataResource(id="nasacmr:G1-AM4", source="nasacmr", kind="dataset", title="t", files=csv)
    ok = DataResource(id="zenodo:9904", source="zenodo", kind="dataset", title="t", files=csv)
    monkeypatch.setattr(router.datacite, "resolve", fake(dryad))
    monkeypatch.setattr(router._ADAPTERS["nasacmr"], "resolve", fake(cmr))
    monkeypatch.setattr(router.zenodo, "resolve", fake(ok))
    monkeypatch.setattr(operate, "OPERATE_AVAILABLE", True)
    async with httpx.AsyncClient() as c:
        got = {
            rid: (await router.resolve(c, rid)).access_modes
            for rid in ("datacite:10.5061/dryad.am4", "nasacmr:G1-AM4", "zenodo:9904")
        }
    assert got == {
        "datacite:10.5061/dryad.am4": [],
        "nasacmr:G1-AM4": [],
        # Positive control: a record fetch streams keeps every mode.
        "zenodo:9904": ["fetch", "schema", "preview", "head", "sql"],
    }


# ---------------------------------------------------------------------------
# A2.P1: search(understand=true) LLM NL→structured-query rewriting
# ---------------------------------------------------------------------------
from data_aggregator_mcp import _cursor  # noqa: E402
from data_aggregator_mcp.query_understanding import ParsedRewrite  # noqa: E402


def _mock_rewrite(monkeypatch, parsed: ParsedRewrite | None) -> None:
    """Force router's rewriter to return a fixed ParsedRewrite (or None)."""
    monkeypatch.setattr(
        router.query_understanding_mod, "rewrite", AsyncMock(return_value=(parsed, None))
    )


async def test_understand_keyword_core_applied_entity_facets_echo_only(monkeypatch) -> None:
    # NEW contract (2026-06-11): understand=true applies the entity-rich keyword_core but does
    # NOT auto-apply LLM-inferred entity facets (organism/tissue/assay/...). Auto-ANDing them
    # over-constrained free-text upstreams and regressed recall (mean recall@20 -0.40); they are
    # now ECHOED in `extracted` for transparency only. keyword_core keeps the entity TERMS.
    _mock_rewrite(
        monkeypatch,
        ParsedRewrite(keyword_core="maize rna decay", organism="Zea mays"),
    )
    # If organism were (wrongly) auto-applied this resolver would fire; assert it does NOT.
    resolve = AsyncMock(
        return_value=taxonomy.TaxonInfo(
            taxid=4577, canonical_name="Zea mays", synonyms=("maize",), is_plant=True
        )
    )
    monkeypatch.setattr(taxonomy, "resolve_taxon", resolve)
    captured = {}

    async def fake_zenodo_search(client, query, *, size=10, offset=0):
        captured.setdefault("sent", []).append(query)
        return 0, []

    monkeypatch.setattr("data_aggregator_mcp.zenodo.search", fake_zenodo_search)
    async with httpx.AsyncClient() as client:
        result = await router.search_page(
            client,
            query="where can I find maize rna decay data",
            sources=["zenodo"],
            understand=True,
        )
    # keyword_core replaced the raw query (entity terms retained); organism was NOT auto-applied
    assert whole(captured["sent"]) == "maize rna decay"
    assert "Zea mays" not in whole(captured["sent"])  # no auto-ANDed organism synonym clause
    resolve.assert_not_awaited()  # the _expand_organism resolver never ran for an LLM-only facet
    assert result.taxon_expansion is None
    qu = result.query_understanding
    assert qu is not None
    assert qu.input == "where can I find maize rna decay data"
    assert qu.keyword_core == "maize rna decay"
    assert qu.applied["keyword_core"] == "maize rna decay"
    assert "organism" not in qu.applied  # echo-only, never applied
    assert qu.extracted["organism"] == "Zea mays"  # transparency: shows what the LLM proposed
    assert qu.overridden == []


async def test_understand_caller_param_still_drives_expansion(monkeypatch) -> None:
    # A CALLER-passed facet is still honored (deliberate scoping); the LLM's proposed organism is
    # echoed but never overrides or competes with it (LLM entity facets are advisory-only now).
    _mock_rewrite(monkeypatch, ParsedRewrite(keyword_core="rna", organism="Zea mays"))
    seen = {}

    async def fake_resolve_taxon(client, name):
        seen["organism"] = name
        return taxonomy.TaxonInfo(
            taxid=9606, canonical_name="Homo sapiens", synonyms=(), is_plant=False
        )

    monkeypatch.setattr(taxonomy, "resolve_taxon", fake_resolve_taxon)

    async def fake_zenodo_search(client, query, *, size=10, offset=0):
        return 0, []

    monkeypatch.setattr("data_aggregator_mcp.zenodo.search", fake_zenodo_search)
    async with httpx.AsyncClient() as client:
        result = await router.search_page(
            client,
            query="q",
            organism="Homo sapiens",  # explicit caller param — still applied
            sources=["zenodo"],
            understand=True,
        )
    assert seen["organism"] == "Homo sapiens"  # caller value drives _expand, not LLM's "Zea mays"
    qu = result.query_understanding
    assert qu is not None
    assert "organism" not in qu.applied  # LLM entity facet never auto-applied
    assert qu.extracted["organism"] == "Zea mays"  # honesty: still echoes what LLM proposed
    assert qu.overridden == []  # no scalar (year) conflict


async def test_understand_hallucinated_facet_never_reaches_resolver(monkeypatch) -> None:
    # A hallucinated organism is now echo-only and never even reaches the resolver — the strongest
    # form of the guardrail (previously it was "applied but un-expanded"; now it is never applied).
    _mock_rewrite(monkeypatch, ParsedRewrite(keyword_core="rna", organism="Dragonus imaginarius"))
    resolve = AsyncMock(return_value=None)
    monkeypatch.setattr(taxonomy, "resolve_taxon", resolve)
    captured = {}

    async def fake_zenodo_search(client, query, *, size=10, offset=0):
        captured.setdefault("sent", []).append(query)
        return 0, []

    monkeypatch.setattr("data_aggregator_mcp.zenodo.search", fake_zenodo_search)
    async with httpx.AsyncClient() as client:
        result = await router.search_page(
            client, query="rna dragons", sources=["zenodo"], understand=True
        )
    assert result.taxon_expansion is None  # unresolved → dropped, no fabricated taxonomy
    assert "Dragonus" not in whole(captured["sent"])  # query ran un-expanded (just keyword_core)
    resolve.assert_not_awaited()  # LLM-only facet never triggers the resolver
    qu = result.query_understanding
    assert qu is not None
    assert qu.extracted["organism"] == "Dragonus imaginarius"  # echo still shows the proposal
    assert "organism" not in qu.applied  # echo-only, never applied


async def test_understand_fail_soft_no_llm_is_byte_identical(monkeypatch) -> None:
    _mock_rewrite(monkeypatch, None)  # rewrite returns None (no endpoint / failure)

    async def fake_zenodo_search(client, query, *, size=10, offset=0):
        return 0, []

    monkeypatch.setattr("data_aggregator_mcp.zenodo.search", fake_zenodo_search)
    async with httpx.AsyncClient() as client:
        on = await router.search_page(client, query="raw q", sources=["zenodo"], understand=True)
        off = await router.search_page(client, query="raw q", sources=["zenodo"], understand=False)
    assert on.query_understanding is None
    assert on.errors.get("understand") is not None
    # byte-identical apart from the additive understand note + no query_understanding echo
    on_d = on.model_dump()
    off_d = off.model_dump()
    on_d["errors"].pop("understand", None)
    assert on_d == off_d


async def test_understand_false_makes_no_llm_call(monkeypatch) -> None:
    called = AsyncMock(return_value=None)
    monkeypatch.setattr(router.query_understanding_mod, "rewrite", called)

    async def fake_zenodo_search(client, query, *, size=10, offset=0):
        return 0, []

    monkeypatch.setattr("data_aggregator_mcp.zenodo.search", fake_zenodo_search)
    async with httpx.AsyncClient() as client:
        result = await router.search_page(client, query="q", sources=["zenodo"])  # default False
    called.assert_not_awaited()
    assert result.query_understanding is None


async def test_understand_year_applied_kind_echo_only_when_caller_none(monkeypatch) -> None:
    # NEW contract (2026-06-11): year scopes are safe scalar bounds → applied; kind is a type
    # POST-FILTER that drops records whose metadata isn't tagged with the inferred kind (a recall
    # risk for mixed-kind results), so an LLM-inferred kind is echo-only, never auto-applied.
    _mock_rewrite(
        monkeypatch,
        ParsedRewrite(keyword_core="genomes", kind="dataset", year_min=2018, year_max=2022),
    )

    async def fake_zenodo_search(client, query, *, size=10, offset=0, filters=None):
        return 0, []

    monkeypatch.setattr("data_aggregator_mcp.zenodo.search", fake_zenodo_search)
    async with httpx.AsyncClient() as client:
        result = await router.search_page(
            client, query="recent genome datasets", sources=["zenodo"], understand=True
        )
    qu = result.query_understanding
    assert qu is not None
    assert "kind" not in qu.applied  # echo-only (type post-filter → recall risk)
    assert qu.extracted["kind"] == "dataset"  # transparency: shows what the LLM proposed
    assert qu.applied["year_min"] == 2018
    assert qu.applied["year_max"] == 2022


async def test_understand_pagination_cursor_carries_rewritten_query(monkeypatch) -> None:
    _mock_rewrite(monkeypatch, ParsedRewrite(keyword_core="rewritten core"))

    # Return more than `size` so a next_cursor is emitted.
    async def fake_zenodo_search(client, query, *, size=10, offset=0):
        recs = [
            DataResource(id=f"zenodo:{offset + i}", source="zenodo", kind="dataset", title="t")
            for i in range(size)
        ]
        return 100, recs

    monkeypatch.setattr("data_aggregator_mcp.zenodo.search", fake_zenodo_search)
    async with httpx.AsyncClient() as client:
        result = await router.search_page(
            client,
            query="please find me the long natural language thing",
            size=2,
            sources=["zenodo"],
            understand=True,
        )
    assert result.next_cursor is not None
    decoded = _cursor.decode(result.next_cursor)
    assert decoded["q"] == "rewritten core"  # POST-rewrite query is what gets paged


# ---------------------------------------------------------------------------
# Task 6: router.relate handler
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_relate_resolves_and_returns_hints(monkeypatch) -> None:
    from data_aggregator_mcp.models import DataResource as DR

    async def fake_resolve(client, rid):
        return {
            "geo:GSE1": DR(
                id="geo:GSE1", source="geo", kind="dataset", title="a", accessions=["PRJNA1"]
            ),
            "sra:SRP1": DR(
                id="sra:SRP1", source="sra", kind="dataset", title="b", accessions=["PRJNA1"]
            ),
        }[rid]

    monkeypatch.setattr(router, "resolve", fake_resolve)
    async with httpx.AsyncClient() as client:
        out = await router.relate(client, ["geo:GSE1", "sra:SRP1"])
    assert out.resolved == ["geo:GSE1", "sra:SRP1"]
    assert len(out.hints) == 1 and out.hints[0].kind == "shared_accession"
    assert out.errors == {} and out.note is None


@pytest.mark.asyncio
async def test_relate_fail_soft_on_one_bad_id(monkeypatch) -> None:
    from data_aggregator_mcp.models import DataResource as DR

    async def fake_resolve(client, rid):
        if rid == "bad:1":
            raise LookupError("not found")
        return DR(id=rid, source="zenodo", kind="dataset", title="t")

    monkeypatch.setattr(router, "resolve", fake_resolve)
    async with httpx.AsyncClient() as client:
        out = await router.relate(client, ["zenodo:1", "bad:1"])
    assert "bad:1" in out.errors
    assert out.resolved == ["zenodo:1"]
    assert out.hints == []
    assert out.note is not None  # fewer than 2 resolved


@pytest.mark.asyncio
async def test_relate_count_guards(monkeypatch) -> None:
    async with httpx.AsyncClient() as client:
        with pytest.raises(ValidationError):
            await router.relate(client, ["only:1"])
        with pytest.raises(ValidationError):
            await router.relate(client, [f"x:{i}" for i in range(11)])


@pytest.mark.asyncio
async def test_search_page_cancelled_adapter_surfaces_in_errors_not_crash(monkeypatch) -> None:
    """asyncio.CancelledError is a BaseException (not Exception) since Python 3.8.
    A cancelled adapter sub-task must be captured in errors{} rather than falling
    through to the ``assert isinstance(outcome, tuple)`` guard (which would destroy
    all other sources' results, and is a no-op under python -O anyway)."""
    import asyncio

    async def fake_zenodo_search(client, query, *, size=10, offset=0):
        raise asyncio.CancelledError("simulated cancellation")

    async def fake_datacite_search(client, query, *, size=10, offset=0):
        return 1, [_res("datacite:ok", "datacite", "10.x/ok")]

    monkeypatch.setattr("data_aggregator_mcp.zenodo.search", fake_zenodo_search)
    monkeypatch.setattr("data_aggregator_mcp.datacite.search", fake_datacite_search)
    async with httpx.AsyncClient() as client:
        result = await router.search_page(client, query="rna", sources=["zenodo", "datacite"])
    # The cancelled adapter must appear in errors, not crash the whole fan-out.
    assert "zenodo" in result.errors
    assert "CancelledError" in result.errors["zenodo"]
    # The healthy adapter's results must still be present.
    assert any(r.id == "datacite:ok" for r in result.results)


# --- unresolved ontology params (S1.6 piece 1) --------------------------------
# Live probe 2026-07-23: NCBI Taxonomy indexes none of "yeast"/"oak"/"cedar"/"bass";
# UBERON has no bare "root"/"bulb"/"body"; ChEBI has no bare "sugar". Before this echo
# a search carrying one of those params returned a page byte-identical to one where the
# param was never passed, so the caller could not tell their filter was dropped.


def test_unresolved_reports_a_param_that_matched_nothing() -> None:
    out = router._unresolved_entities({"organism": "yeast"}, {"organism": None}, {})
    assert [(u.field, u.input, u.ontology) for u in out] == [("organism", "yeast", "NCBI Taxonomy")]
    assert "ran WITHOUT that expansion" in out[0].note


def test_unresolved_stays_silent_when_the_param_did_resolve() -> None:
    assert router._unresolved_entities({"organism": "mouse"}, {"organism": object()}, {}) == []


def test_unresolved_ignores_params_the_caller_never_supplied() -> None:
    supplied = {"organism": None, "disease": "", "tissue": "   "}
    assert router._unresolved_entities(supplied, dict.fromkeys(supplied), {}) == []


def test_unresolved_defers_to_errors_so_the_two_channels_stay_disjoint() -> None:
    """A lookup that BLEW UP is already reported in errors[]. Repeating it here would
    claim the registry answered 'no match' when it never answered at all."""
    out = router._unresolved_entities(
        {"organism": "mouse", "tissue": "root"},
        {"organism": None, "tissue": None},
        {"taxonomy": "ConnectError: boom"},
    )
    assert [u.field for u in out] == ["tissue"]


def test_unresolved_emits_every_failing_field_in_declaration_order() -> None:
    supplied = {
        "assay": "alignment",
        "organism": "yeast",
        "chemical": "sugar",
        "tissue": "root",
        "disease": "notadisease",
    }
    out = router._unresolved_entities(supplied, dict.fromkeys(supplied), {})
    assert [u.field for u in out] == ["organism", "disease", "tissue", "chemical", "assay"]
    assert [u.ontology for u in out] == ["NCBI Taxonomy", "MeSH", "UBERON", "ChEBI", "EDAM"]


async def test_unresolved_is_reported_on_page_one_and_frozen_on_continuation(
    monkeypatch,
) -> None:
    """The page-2 trap: the cursor carries the ontology params but freezes the
    expansion echoes to None. Deriving `unresolved` on a continuation would read that
    as "every supplied param matched nothing" and cry wolf on every page after the
    first, so it is frozen to [] alongside the other echoes."""
    monkeypatch.setattr(mesh, "resolve_mesh", AsyncMock(return_value=None))

    async def fake_zenodo_search(client, query, *, size=10, offset=0):
        return 5, [_res(f"zenodo:{offset}", "zenodo", None)]

    monkeypatch.setattr("data_aggregator_mcp.zenodo.search", fake_zenodo_search)
    async with httpx.AsyncClient() as client:
        page1 = await router.search_page(
            client, query="tumor", disease="notadisease", size=1, sources=["zenodo"]
        )
        assert page1.next_cursor is not None
        page2 = await router.search_page(client, cursor=page1.next_cursor)

    assert [(u.field, u.input) for u in page1.unresolved] == [("disease", "notadisease")]
    assert page1.mesh_expansion is None
    # the param IS on the cursor — so a naive re-derivation on page 2 would fire
    from data_aggregator_mcp import _cursor

    assert _cursor.decode(page1.next_cursor)["disease"] == "notadisease"
    assert page2.unresolved == []


async def test_unresolved_stays_empty_when_no_ontology_param_is_given(monkeypatch) -> None:
    async def fake_zenodo_search(client, query, *, size=10, offset=0):
        return 0, []

    monkeypatch.setattr("data_aggregator_mcp.zenodo.search", fake_zenodo_search)
    async with httpx.AsyncClient() as client:
        result = await router.search_page(client, query="rna", sources=["zenodo"])
    assert result.unresolved == []
