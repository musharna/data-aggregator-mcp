import os
from urllib.parse import urlsplit

import httpx
import pytest

from data_aggregator_mcp import cellxgene
from data_aggregator_mcp.errors import NotFoundError

# Host that CELLxGENE serves dataset assets from.
_ASSET_HOST = "datasets.cellxgene.cziscience.com"

# Trimmed REAL /curation/v1/collections shape (a bare JSON array).
_COLLECTIONS = [
    {
        "collection_id": "col-lung-1",
        "collection_url": "https://cellxgene.cziscience.com/collections/col-lung-1",
        "name": "Human lung cell atlas",
        "description": "An integrated atlas of the human respiratory system.",
        "doi": "10.1038/s41586-020-1111-1",
        "consortia": ["HCA"],
        "published_at": "2021-05-06T16:41:21+00:00",
        "revised_at": "2025-10-24T21:07:43+00:00",
        "visibility": "PUBLIC",
        "publisher_metadata": {
            "authors": [{"family": "Smith", "given": "Jane"}, {"name": "Lung Consortium"}],
            "journal": "Nature",
            "published_year": 2021,
            "is_preprint": False,
        },
        "links": [
            {
                "link_name": "GSE111",
                "link_type": "RAW_DATA",
                "link_url": "https://www.ncbi.nlm.nih.gov/geo/query/acc.cgi?acc=GSE111",
            },
        ],
        "datasets": [
            {
                "dataset_id": "ds-1",
                "tissue": [{"label": "lung", "ontology_term_id": "UBERON:0002048"}],
                "disease": [{"label": "normal", "ontology_term_id": "PATO:0000461"}],
                "organism": [{"label": "Homo sapiens", "ontology_term_id": "NCBITaxon:9606"}],
                "assay": [{"label": "10x 3' v3", "ontology_term_id": "EFO:0009922"}],
            },
        ],
    },
    {
        "collection_id": "col-brain-2",
        "collection_url": "https://cellxgene.cziscience.com/collections/col-brain-2",
        "name": "Mouse cortex survey",
        "description": "Single-cell survey of the mouse cortex.",
        "doi": None,  # 17/379 collections have no DOI
        "consortia": [],
        "published_at": "2022-01-02T00:00:00+00:00",
        "revised_at": "2022-02-02T00:00:00+00:00",
        "visibility": "PUBLIC",
        "publisher_metadata": {
            "authors": [{"family": "Doe", "given": "John"}],
            "published_year": 2022,
            "is_preprint": True,
        },
        "links": [],
        "datasets": [
            {
                "dataset_id": "ds-2",
                "tissue": [{"label": "cortex", "ontology_term_id": "UBERON:0000956"}],
                "disease": [{"label": "normal", "ontology_term_id": "PATO:0000461"}],
                "organism": [{"label": "Mus musculus", "ontology_term_id": "NCBITaxon:10090"}],
                "assay": [{"label": "Smart-seq2", "ontology_term_id": "EFO:0008931"}],
            },
        ],
    },
]


@pytest.mark.asyncio
async def test_search_filters_collections_on_tissue_and_normalizes():
    async def handler(request):
        assert request.url.path.endswith("/curation/v1/collections")
        return httpx.Response(200, json=_COLLECTIONS)

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as c:
        total, recs = await cellxgene.search(c, "lung", size=10)
    assert total == 1  # only the lung collection's nested tissue matches
    r = recs[0]
    assert r.id == "cellxgene:col-lung-1" and r.source == "cellxgene" and r.kind == "dataset"
    assert r.title == "Human lung cell atlas" and r.year == 2021
    assert r.doi == "10.1038/s41586-020-1111-1"
    assert [cr.name for cr in r.creators] == ["Smith, Jane", "Lung Consortium"]
    assert "Homo sapiens" in r.organism and "lung" in r.subjects
    assert r.files == []  # listing carries no files
    # link mapping: landing_page + the RAW_DATA cross-ref to GEO
    assert any(lnk.rel == "landing_page" for lnk in r.links)
    assert any("geo" in lnk.target_id for lnk in r.links)


@pytest.mark.asyncio
async def test_search_all_terms_must_match_and_paginates():
    async def handler(request):
        return httpx.Response(200, json=_COLLECTIONS)

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as c:
        # multi-term AND: "mouse cortex" matches only the brain collection
        total, recs = await cellxgene.search(c, "mouse cortex", size=10)
        assert total == 1 and recs[0].id == "cellxgene:col-brain-2"
        # offset past the single match → empty window, total still reflects full match count
        total2, recs2 = await cellxgene.search(c, "normal", size=1, offset=1)
        assert total2 == 2 and recs2[0].id == "cellxgene:col-brain-2"  # 2nd of 2 "normal" matches


@pytest.mark.asyncio
async def test_some_words_keeps_collections_holding_only_some_holding_more_first():
    async def handler(request):
        return httpx.Response(200, json=_COLLECTIONS)

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as c:
        # The brain collection holds cortex, single and cell; the lung one only human.
        assert await cellxgene.search(c, "human cortex single cell") == (0, [])
        total, recs = await cellxgene.search(c, "human cortex single cell", some_words=True)
        assert total == 2
        assert [r.id for r in recs] == ["cellxgene:col-brain-2", "cellxgene:col-lung-1"]
        # A collection holding every word is not among them; one holding none neither.
        total, recs = await cellxgene.search(c, "mouse cortex", some_words=True)
        assert (total, recs) == (0, [])
        # Holding one word each, they keep the list's order.
        total, recs = await cellxgene.search(c, "mouse lung", some_words=True)
        assert [r.id for r in recs] == ["cellxgene:col-lung-1", "cellxgene:col-brain-2"]


# Collection ids are UUIDs (resolve rejects anything else before the network).
_LUNG = "af893e86-8e9f-41f1-a474-ef05359b1fb7"
_DETAIL = {
    "collection_id": _LUNG,
    "collection_url": f"https://cellxgene.cziscience.com/collections/{_LUNG}",
    "name": "Human lung cell atlas",
    "description": "An integrated atlas.",
    "doi": "10.1038/s41586-020-1111-1",
    "consortia": ["HCA"],
    "published_at": "2021-05-06T16:41:21+00:00",
    "revised_at": "2025-10-24T21:07:43+00:00",
    "publisher_metadata": {
        "authors": [{"family": "Smith", "given": "Jane"}],
        "published_year": 2021,
    },
    "links": [],
    "datasets": [
        {
            "dataset_id": "ds-1",
            "title": "Lung 10x",
            "organism": [{"label": "Homo sapiens", "ontology_term_id": "NCBITaxon:9606"}],
            "tissue": [{"label": "lung", "ontology_term_id": "UBERON:0002048"}],
            "assets": [
                {
                    "filesize": 421889692,
                    "filetype": "H5AD",
                    "url": "https://datasets.cellxgene.cziscience.com/ds-1.h5ad",
                },
                {
                    "filesize": 511111111,
                    "filetype": "RDS",
                    "url": "https://datasets.cellxgene.cziscience.com/ds-1.rds",
                },
                {"filesize": 1, "filetype": "H5AD", "url": None},  # url-less → skipped
            ],
        },
        {
            "dataset_id": "ds-2",
            "title": "Lung Smart-seq",
            "assets": [
                {
                    "filesize": 222,
                    "filetype": "H5AD",
                    "url": "https://datasets.cellxgene.cziscience.com/ds-2.h5ad",
                }
            ],
        },
    ],
}


@pytest.mark.asyncio
async def test_resolve_flattens_assets_into_files():
    async def handler(request):
        assert request.url.path == f"/curation/v1/collections/{_LUNG}"
        return httpx.Response(200, json=_DETAIL)

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as c:
        r = await cellxgene.resolve(c, f"cellxgene:{_LUNG}")
    assert r.id == f"cellxgene:{_LUNG}" and r.doi == "10.1038/s41586-020-1111-1"
    assert [f.name for f in r.files] == ["Lung 10x.h5ad", "Lung 10x.rds", "Lung Smart-seq.h5ad"]
    assert r.files[0].url == "https://datasets.cellxgene.cziscience.com/ds-1.h5ad"
    assert r.files[0].size == 421889692 and r.files[0].source == "cellxgene"
    assert all(f.checksum is None for f in r.files)  # unverified — no digest in the API


@pytest.mark.asyncio
async def test_resolve_unknown_raises():
    async with httpx.AsyncClient(
        transport=httpx.MockTransport(lambda r: httpx.Response(404, json={}))
    ) as c:
        with pytest.raises(NotFoundError):
            await cellxgene.resolve(c, "cellxgene:00000000-0000-4000-8000-000000000000")


@pytest.mark.asyncio
async def test_resolve_malformed_id_raises():
    async with httpx.AsyncClient(
        transport=httpx.MockTransport(lambda r: httpx.Response(200, json={}))
    ) as c:
        with pytest.raises(NotFoundError):
            await cellxgene.resolve(c, "cellxgene:")


@pytest.mark.asyncio
async def test_resolve_non_dict_body_raises_upstream(monkeypatch):
    # a structurally valid but wrong-shaped 200 (a JSON array) must fail loud, not leak
    # an AttributeError from list.get(...). It is an upstream fault, retried and then
    # UpstreamUnavailableError; it used to be reported as NotFoundError, i.e. "no such
    # collection", which reads an outage as an absence.
    from data_aggregator_mcp import _http
    from data_aggregator_mcp.errors import UpstreamUnavailableError

    async def _no_sleep(*_a, **_k):
        return None

    monkeypatch.setattr(_http.asyncio, "sleep", _no_sleep)
    async with httpx.AsyncClient(
        transport=httpx.MockTransport(lambda r: httpx.Response(200, json=[{"x": 1}]))
    ) as c:
        with pytest.raises(UpstreamUnavailableError, match="expected dict JSON, got list"):
            await cellxgene.resolve(c, f"cellxgene:{_LUNG}")


@pytest.mark.asyncio
async def test_search_tolerates_non_dict_author_entry():
    # a malformed author entry (bare string) must be skipped, not raise.
    collections = [
        {
            "collection_id": "col-z",
            "name": "Zebrafish gut atlas",
            "doi": "10.1/z",
            "datasets": [],
            "publisher_metadata": {"authors": ["Malformed", {"family": "Real", "given": "Author"}]},
        }
    ]

    async with httpx.AsyncClient(
        transport=httpx.MockTransport(lambda r: httpx.Response(200, json=collections))
    ) as c:
        _, recs = await cellxgene.search(c, "zebrafish")
    assert [cr.name for cr in recs[0].creators] == ["Real, Author"]


def test_registered_in_router_and_server():
    from data_aggregator_mcp import router, server

    assert "cellxgene" in router.available_sources()
    assert router._ADAPTERS["cellxgene"] is cellxgene
    # native backend precedes datacite in merge precedence
    names = list(router._ADAPTERS)
    assert names.index("cellxgene") < names.index("datacite")
    assert "cellxgene:" in server._FETCHABLE_SOURCES
    assert any(s["name"] == "cellxgene" for s in server._SOURCES)


_LIVE = os.environ.get("DATA_AGGREGATOR_MCP_LIVE") == "1"
_live_only = pytest.mark.skipif(not _LIVE, reason="set DATA_AGGREGATOR_MCP_LIVE=1 to run")


@_live_only
@pytest.mark.asyncio
async def test_live_search_then_resolve():
    async with httpx.AsyncClient(timeout=120) as c:
        total, recs = await cellxgene.search(c, "lung", size=3)
        assert total > 0 and recs and recs[0].id.startswith("cellxgene:")
        full = await cellxgene.resolve(c, recs[0].id)
        assert full.kind == "dataset" and full.files  # asset manifest attached
        # Exact host, not a URL prefix: startswith("https://datasets.cellxgene")
        # would also accept https://datasets.cellxgene.evil.com/x.h5ad.
        assert all(f.url and urlsplit(f.url).hostname == _ASSET_HOST for f in full.files)


@pytest.mark.asyncio
async def test_search_upstream_failure_raises_not_empty(monkeypatch):
    """Audit 2026-09-22 H3: the collections endpoint answering 404, or 200 with an
    error envelope (a dict where the API promises a bare list), read as "0 results" —
    an outage indistinguishable from "no such data". Both must raise so the router
    records the source in ``errors``."""
    from data_aggregator_mcp import _http
    from data_aggregator_mcp.errors import UpstreamUnavailableError

    async def _ns(*_a, **_k):
        return None

    monkeypatch.setattr(_http.asyncio, "sleep", _ns)
    async with httpx.AsyncClient(
        transport=httpx.MockTransport(lambda r: httpx.Response(404, text="Not Found"))
    ) as c:
        with pytest.raises(NotFoundError):
            await cellxgene.search(c, "lung")
    envelope = {"detail": "Internal error", "status": 500}
    async with httpx.AsyncClient(
        transport=httpx.MockTransport(lambda r: httpx.Response(200, json=envelope))
    ) as c:
        with pytest.raises(UpstreamUnavailableError, match="expected list"):
            await cellxgene.search(c, "lung")
    cols = [{"collection_id": "c1", "name": "Human lung atlas", "datasets": []}]
    async with httpx.AsyncClient(
        transport=httpx.MockTransport(lambda r: httpx.Response(200, json=cols))
    ) as c:
        total, recs = await cellxgene.search(c, "lung")  # positive control
    assert total == 1 and recs[0].id == "cellxgene:c1"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "rid", ["cellxgene:../collections", "cellxgene:x?visibility=PRIVATE", "cellxgene:a/b"]
)
async def test_resolve_rejects_a_non_uuid_id_before_the_network(rid):
    """Every CELLxGENE collection id is a UUID (396/396 live, 2026-09-30). The id went
    into the URL path unchecked, so ``../collections`` fetched the ~3 MB collections list
    (twice) and was reported as an outage, and ``?``/``/`` reached other endpoints."""
    uid = "3a5dbf8a-9b3e-4309-b4c5-d8a024f83734"
    seen: list[str] = []

    def handler(request):
        seen.append(request.url.path)
        return httpx.Response(200, json={**_DETAIL, "collection_id": uid})

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as c:
        with pytest.raises(NotFoundError, match="malformed CELLxGENE id"):
            await cellxgene.resolve(c, rid)
        assert seen == []
        # positive control: a UUID, upper-case or padded, is canonicalised and sent
        r = await cellxgene.resolve(c, f"cellxgene: {uid.upper()} ")
    assert seen == [f"/curation/v1/collections/{uid}"] and r.id == f"cellxgene:{uid}"


@pytest.mark.asyncio
async def test_resolve_200_without_a_collection_is_an_outage_not_a_missing_one(monkeypatch):
    """CELLxGENE answers an unknown collection with HTTP 404 (live, 2026-09-30). A 200
    that names no collection (an error envelope) was reported as "no collection", an
    outage read as an absence; it is malformed, retried, then an upstream failure."""
    from data_aggregator_mcp import _http
    from data_aggregator_mcp.errors import UpstreamUnavailableError

    async def _ns(*_a, **_k):
        return None

    monkeypatch.setattr(_http.asyncio, "sleep", _ns)
    answer = {"r": httpx.Response(200, json={"detail": "Internal error", "status": 500})}
    async with httpx.AsyncClient(transport=httpx.MockTransport(lambda r: answer["r"])) as c:
        with pytest.raises(UpstreamUnavailableError, match="without collection_id"):
            await cellxgene.resolve(c, f"cellxgene:{_LUNG}")
        answer["r"] = httpx.Response(404, json={"detail": "Resource not found."})
        with pytest.raises(NotFoundError, match=f"CELLxGENE has no collection {_LUNG}"):
            await cellxgene.resolve(c, f"cellxgene:{_LUNG}")
        answer["r"] = httpx.Response(200, json=_DETAIL)  # positive control
        assert (await cellxgene.resolve(c, f"cellxgene:{_LUNG}")).id == f"cellxgene:{_LUNG}"


async def _resolve_body(body: dict, rid: str = f"cellxgene:{_LUNG}"):
    async with httpx.AsyncClient(
        transport=httpx.MockTransport(lambda r: httpx.Response(200, json=body))
    ) as c:
        return await cellxgene.resolve(c, rid)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "rid",
    [
        "cellxgene:+f893e86-8e9f-41f1-a474-ef05359b1fb7",  # a sign: read as 0f893e86-…
        "cellxgene:af893e86_8e9f41f1a474ef05359b1fb",  # an underscore: 0af893e8-…
        "cellxgene:{ f893e868e9f41f1a474ef05359b1fb7}",  # inner space: 0f893e86-…
        "cellxgene:" + "٠" * 32,  # Arabic-Indic zeros: the nil UUID
    ],
    ids=["sign", "underscore", "inner-space", "non-ascii-digits"],
)
async def test_resolve_rejects_an_id_whose_digits_are_not_the_uuids(rid):
    """``uuid.UUID`` reads its 32 hex digits with ``int(..., 16)``, which also takes a
    sign, an underscore, inner whitespace and non-ASCII digits. Each of these ids was
    canonicalised into ANOTHER collection's UUID and that collection was fetched and
    returned under its own id, so a typo answered with an unrelated record instead of
    "malformed". Positive control: the forms whose digits are the UUID's still resolve,
    each to the same request."""
    seen: list[str] = []

    def handler(request):
        seen.append(request.url.path)
        return httpx.Response(200, json=_DETAIL)

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as c:
        with pytest.raises(NotFoundError, match="malformed CELLxGENE id"):
            await cellxgene.resolve(c, rid)
        assert seen == []
        for ok in (
            _LUNG,
            _LUNG.upper(),
            _LUNG.replace("-", ""),
            "{" + _LUNG + "}",
            "urn:uuid:" + _LUNG,
        ):
            assert (await cellxgene.resolve(c, f"cellxgene:{ok}")).id == f"cellxgene:{_LUNG}"
    assert seen == [f"/curation/v1/collections/{_LUNG}"] * 5


@pytest.mark.asyncio
async def test_a_capped_manifest_is_named_in_truncated():
    """``resolve`` attaches at most ``MANIFEST_CAP`` files and said nothing about the
    rest: ``truncated`` stayed empty, which the model defines as "every list is
    complete", so a 250-file atlas read as a 200-file one. Positive control: a manifest
    at the cap is whole and names nothing; url-less assets are not counted."""
    cap = cellxgene.MANIFEST_CAP

    def body(n: int) -> dict:
        assets = [{"filetype": "H5AD", "url": f"https://d/{i}.h5ad"} for i in range(n)]
        assets.append({"filetype": "RDS", "url": None})  # not a file: not counted
        return {**_DETAIL, "datasets": [{"title": "t", "assets": assets}]}

    over = await _resolve_body(body(cap + 50))
    assert len(over.files) == cap and over.files[-1].url == f"https://d/{cap - 1}.h5ad"
    assert over.truncated == {
        "files": f"first {cap} of {cap + 50} files; the collection's CELLxGENE page lists all"
    }
    at = await _resolve_body(body(cap))
    assert len(at.files) == cap and at.truncated == {}


@pytest.mark.asyncio
async def test_a_cut_description_keeps_its_ellipsis_in_a_search_hit():
    """``_truncate`` cut at 500 characters and then added "…", 501 in all; a search
    hit's description is cut again at 500 (``models.compact``), which dropped the "…",
    so a cut description read as whole. Positive control: a description of 500
    characters is kept whole in both."""
    long = {"collection_id": _LUNG, "name": "lung", "description": "c" * 600}
    whole = {"collection_id": _LUNG, "name": "lung", "description": "w" * 500}
    for col, expected in ((long, "c" * 499 + "…"), (whole, "w" * 500)):
        async with httpx.AsyncClient(
            transport=httpx.MockTransport(lambda r, col=col: httpx.Response(200, json=[col]))
        ) as c:
            _, (hit,) = await cellxgene.search(c, "lung")
        assert hit.description == expected
        assert (await _resolve_body(col)).description == expected
