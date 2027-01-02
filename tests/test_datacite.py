from __future__ import annotations

import os

import httpx
import pytest
from pytest_httpx import HTTPXMock

from data_aggregator_mcp import datacite, router
from data_aggregator_mcp.errors import NotFoundError
from data_aggregator_mcp.models import Creator, FileEntry, FundingRef


def _item() -> dict:
    return {
        "id": "10.5061/dryad.98sf7m0wt",
        "type": "dois",
        "attributes": {
            "doi": "10.5061/dryad.98sf7m0wt",
            "titles": [{"title": "Data and code from: retinal study"}],
            "creators": [{"name": "Doe, J."}, {"name": "Roe, R."}],
            "publicationYear": 2023,
            "descriptions": [{"description": "Multi-omics dataset."}],
            "subjects": [{"subject": "retina"}, {"subject": "omics"}],
            "rightsList": [{"rights": "CC0 1.0", "rightsIdentifier": "cc0-1.0"}],
            "types": {"resourceTypeGeneral": "Dataset"},
            "url": "https://datadryad.org/dataset/doi:10.5061/dryad.98sf7m0wt",
            "publisher": "Dryad",
        },
        "relationships": {"client": {"data": {"id": "dryad.dryad", "type": "clients"}}},
    }


# Dryad's answer for a dataset it will not show (dryad-app StashApi::Dataset#simple_identifier).
_DRYAD_NOT_SHOWN = {
    "identifier": "doi:10.5061/dryad.98sf7m0wt",
    "id": 1,
    "message": "Identifier cannot be viewed. Either you lack permission to view it, "
    "or it is missing required elements.",
}


def test_normalize_maps_core_fields() -> None:
    r = datacite._normalize(_item())
    assert r.id == "datacite:10.5061/dryad.98sf7m0wt"
    assert r.source == "dryad"
    assert r.kind == "dataset"
    assert r.title == "Data and code from: retinal study"
    assert r.creators == [Creator(name="Doe, J."), Creator(name="Roe, R.")]
    assert r.year == 2023
    assert r.doi == "10.5061/dryad.98sf7m0wt"
    assert r.license == "cc0-1.0"
    assert r.subjects == ["retina", "omics"]
    assert r.files == []


def test_source_derives_from_client_id_not_publisher() -> None:
    item = _item()
    item["relationships"]["client"]["data"]["id"] = "figshare.ars"
    item["attributes"]["publisher"] = "Taylor & Francis"
    assert datacite._normalize(item).source == "figshare"


def test_kind_maps_journal_article_to_publication() -> None:
    item = _item()
    item["attributes"]["types"]["resourceTypeGeneral"] = "JournalArticle"
    assert datacite._normalize(item).kind == "publication"


def test_unknown_client_falls_back_to_raw_id() -> None:
    item = _item()
    item["relationships"]["client"]["data"]["id"] = "tib.foobar"
    assert datacite._normalize(item).source == "tib.foobar"


@pytest.mark.parametrize(
    ("client_id", "url", "source"),
    [
        # Figshare portals under clients not named for it (landing pages live 2026-10-17)
        (
            "monash.repo",
            "https://bridges.monash.edu/articles/dataset/Honeybee_video_tracking_data/12895433",
            "figshare",
        ),
        (
            "bl.qub",
            "https://orr.qub.ac.uk/collections/The_Curated_LawPod_Collection/8718502/1",
            "figshare",
        ),
        ("bl.open", "https://ordo.open.ac.uk/articles/media/_i_HACK_i_2016_/31987446", "figshare"),
        # Positive controls: other repositories' pages, and a client a rule names
        ("delft.ru", "https://data.ru.nl/collections/di/dcmn/DSC_sgapi_r0006004a_665", "delft.ru"),
        (
            "bl.ads",
            "https://archaeologydataservice.ac.uk/archives/collections/view/1009644/metadata.cfm",
            "bl.ads",
        ),
        ("dryad.dryad", "https://datadryad.org/articles/dataset/x/1", "dryad"),
        ("bl.open", None, "bl.open"),
    ],
)
def test_a_figshare_portal_page_names_figshare_for_a_client_no_rule_names(
    client_id: str, url: str | None, source: str
) -> None:
    item = _item()
    item["relationships"]["client"]["data"]["id"] = client_id
    item["attributes"]["url"] = url
    assert datacite._normalize(item).source == source


@pytest.mark.parametrize(
    ("client_id", "url", "source"),
    [
        # Dataverse sites under clients not named for it (DataCite, 2027-01-02)
        (
            "ocul.spdv",
            "https://borealisdata.ca/citation?persistentId=doi:10.5683/SP3/AAQUUG",
            "dataverse",
        ),
        (
            "tib.ubs",
            "https://darus.uni-stuttgart.de/file.xhtml?persistentId=doi:10.18419/darus-458/6",
            "dataverse",
        ),
        (
            "coss.bigdata",
            "https://snu.dataverse.ac.kr/dataset.xhtml?persistentId=doi:10.22711/IDR/922",
            "dataverse",
        ),
        (
            "ubcs.xftqdr",
            "https://dataverse.dipc.org//citation?persistentId=doi:10.82518/SWXNVR",
            "dataverse",
        ),
        # Positive controls: other pages of those clients and of other repositories, and a
        # client a rule names
        ("tib.ubs", "https://elib.uni-stuttgart.de/handle/11682/11044", "tib.ubs"),
        ("x.y", "https://example.org/view?next=/citation?persistentId=doi:10.1/x", "x.y"),
        ("x.y", "https://example.org/citation?id=10.1/x", "x.y"),
        ("dryad.dryad", "https://datadryad.org/citation?persistentId=doi:10.1/x", "dryad"),
        ("ocul.spdv", None, "ocul.spdv"),
    ],
)
def test_a_dataverse_page_names_dataverse_for_a_client_no_rule_names(
    client_id: str, url: str | None, source: str
) -> None:
    item = _item()
    item["relationships"]["client"]["data"]["id"] = client_id
    item["attributes"]["url"] = url
    assert datacite._normalize(item).source == source


def test_source_for_client_maps_gdcc_to_dataverse() -> None:
    from data_aggregator_mcp.datacite import _source_for_client

    assert _source_for_client("gdcc.harvard-dv") == "dataverse"
    assert _source_for_client("dans.dataversenl") == "dataverse"  # substring rule still works


async def test_search_returns_total_and_compact_resources(httpx_mock: HTTPXMock) -> None:
    httpx_mock.add_response(
        url="https://api.datacite.org/dois?query=arabidopsis&sort=relevance&page%5Bsize%5D=10",
        json={"data": [_item()], "meta": {"total": 1}},
    )
    async with httpx.AsyncClient() as client:
        total, results = await datacite.search(client, "arabidopsis")
    assert total == 1
    assert results[0].id == "datacite:10.5061/dryad.98sf7m0wt"
    assert results[0].source == "dryad"
    assert results[0].files == []


async def test_resolve_strips_prefix_and_returns_full_record(httpx_mock: HTTPXMock) -> None:
    httpx_mock.add_response(
        url="https://api.datacite.org/dois/10.5061/dryad.98sf7m0wt",
        json={"data": _item()},
    )
    # resolve now fans out to the Dryad manifest resolver; Dryad's answer for a dataset
    # it will not show (no links) means dryad.files returns [] (no second call) and
    # leaves files=[]. An empty `_links` is not an answer Dryad gives: it is malformed.
    httpx_mock.add_response(
        url="https://datadryad.org/api/v2/datasets/doi%3A10.5061%2Fdryad.98sf7m0wt",
        json=_DRYAD_NOT_SHOWN,
    )
    async with httpx.AsyncClient() as client:
        r = await datacite.resolve(client, "datacite:10.5061/dryad.98sf7m0wt")
    assert r.doi == "10.5061/dryad.98sf7m0wt"
    assert r.source == "dryad"
    assert r.files == []


async def test_resolve_404_raises_not_found(httpx_mock: HTTPXMock) -> None:
    httpx_mock.add_response(url="https://api.datacite.org/dois/10.9999/nope", status_code=404)
    async with httpx.AsyncClient() as client:
        with pytest.raises(NotFoundError, match="no DOI"):
            await datacite.resolve(client, "10.9999/nope")


async def test_resolve_attaches_osf_files(httpx_mock: HTTPXMock) -> None:
    # DataCite metadata (source=osf via client cos.osf) + OSF file listing.
    httpx_mock.add_response(
        url="https://api.datacite.org/dois/10.17605/osf.io/5pfej",
        json={
            "data": {
                "id": "10.17605/osf.io/5pfej",
                "attributes": {
                    "doi": "10.17605/osf.io/5pfej",
                    "titles": [{"title": "t"}],
                    "types": {"resourceTypeGeneral": "Dataset"},
                },
                "relationships": {"client": {"data": {"id": "cos.osf"}}},
            }
        },
    )
    httpx_mock.add_response(
        url="https://api.osf.io/v2/nodes/5pfej/files/osfstorage/",
        json={
            "data": [
                {
                    "attributes": {
                        "kind": "file",
                        "name": "a.csv",
                        "size": 179,
                        "extra": {"hashes": {"md5": "m"}},
                    },
                    "links": {"download": "https://osf.io/download/f1/"},
                }
            ],
            "links": {"next": None},
        },
    )
    _osf_elsewhere(httpx_mock, "5pfej", components=[], total=0, providers=["osfstorage"])
    async with httpx.AsyncClient() as client:
        r = await datacite.resolve(client, "datacite:10.17605/osf.io/5pfej")
    assert r.source == "osf"
    assert {f.name for f in r.files} == {"a.csv"}
    assert r.truncated == {}  # no component, no add-on: the list is the node's all


def _osf_elsewhere(httpx_mock, guid, *, components, total, providers) -> None:
    """OSF's answers for a node's components and storage providers (shapes live
    2026-10-17: osf.io/ezcuj, osf.io/sxpe8)."""
    httpx_mock.add_response(
        url=f"https://api.osf.io/v2/nodes/{guid}/children/?page%5Bsize%5D=10",
        json={
            "data": [{"id": c, "type": "nodes"} for c in components],
            "links": {"next": None, "meta": {"total": total, "per_page": 10}},
        },
    )
    httpx_mock.add_response(
        url=f"https://api.osf.io/v2/nodes/{guid}/files/",
        json={
            "data": [
                {
                    "id": f"{guid}:{p}",
                    "type": "files",
                    "attributes": {"kind": "folder", "provider": p},
                }
                for p in providers
            ],
            "links": {"next": None},
            "meta": {"total": len(providers), "per_page": 10},
        },
    )


@pytest.mark.parametrize(
    ("components", "total", "providers", "note"),
    [
        (
            ["ezum7", "ytpuq"],
            49,
            ["osfstorage"],
            "not listed: the files of its 49 components (osf.io/ezum7, osf.io/ytpuq, …). "
            "Only the node's own OSF storage is listed",
        ),
        (
            [],
            0,
            ["osfstorage", "github"],
            "not listed: its files on github. Only the node's own OSF storage is listed",
        ),
        (
            ["k1"],
            1,
            ["osfstorage", "dropbox", "github"],
            "not listed: the files of its 1 component (osf.io/k1); its files on dropbox, "
            "github. Only the node's own OSF storage is listed",
        ),
    ],
)
async def test_an_osf_node_says_which_of_its_files_are_not_listed(
    httpx_mock: HTTPXMock, components, total, providers, note
) -> None:
    # osf.io/ezcuj listed 1 file of its own as its whole manifest beside 49 components.
    doi = "10.17605/osf.io/ezcuj"
    httpx_mock.add_response(
        url=f"https://api.datacite.org/dois/{doi}", json=_hosted(doi, "cos.osf")
    )
    httpx_mock.add_response(
        url="https://api.osf.io/v2/nodes/ezcuj/files/osfstorage/",
        json={"data": [], "links": {"next": None}},
    )
    _osf_elsewhere(httpx_mock, "ezcuj", components=components, total=total, providers=providers)
    async with httpx.AsyncClient() as client:
        r = await datacite.resolve(client, doi)
    assert r.truncated == {"files": note}


def test_normalize_sets_access_open_for_open_license() -> None:
    item = {
        "attributes": {
            "doi": "10.5061/dryad.x",
            "titles": [{"title": "t"}],
            "types": {"resourceTypeGeneral": "Dataset"},
            "rightsList": [
                {
                    "rights": "Creative Commons Zero v1.0 Universal",
                    "rightsUri": "https://creativecommons.org/publicdomain/zero/1.0/legalcode",
                    "rightsIdentifier": "cc0-1.0",
                }
            ],
        },
        "relationships": {"client": {"data": {"id": "dryad.dryad"}}},
    }
    r = datacite._normalize(item)
    assert r.access == "open"
    assert r.license == "cc0-1.0"


def test_normalize_access_none_without_open_license() -> None:
    item = {
        "attributes": {
            "doi": "10.x/y",
            "titles": [{"title": "t"}],
            "types": {"resourceTypeGeneral": "Dataset"},
            "rightsList": [],
        },
        "relationships": {"client": {"data": {"id": "figshare.ars"}}},
    }
    assert datacite._normalize(item).access is None


_CC_BY = {
    "rights": "Creative Commons Attribution 4.0 International",
    "rightsUri": "https://creativecommons.org/licenses/by/4.0/legalcode",
    "rightsIdentifier": "cc-by-4.0",
}


def _eu_repo(status: str) -> dict:
    # Live shape (Harvard Dataverse 10.7910, DataverseNO 10.18710, Mendeley 10.17632 —
    # 2026-09-28): an access-status entry FIRST, rights/rightsIdentifier null.
    return {
        "rights": None,
        "rightsUri": f"info:eu-repo/semantics/{status}",
        "rightsIdentifier": None,
    }


def _rights_item(rights: list[dict]) -> dict:
    return {
        "attributes": {
            "doi": "10.7910/dvn/x",
            "titles": [{"title": "t"}],
            "types": {"resourceTypeGeneral": "Dataset"},
            "rightsList": rights,
        },
        "relationships": {"client": {"data": {"id": "gdcc.harvard-dv"}}},
    }


def test_normalize_reads_the_licence_past_an_access_status_entry() -> None:
    """A-M2: the licence is the first entry that is a licence, not rightsList[0] — an
    info:eu-repo access status first left the licence null. That status, not the
    licence, decides access: an embargoed CC-BY record is embargoed, not open."""
    opened = datacite._normalize(_rights_item([_eu_repo("openAccess"), _CC_BY]))
    assert opened.license == "cc-by-4.0" and opened.access == "open"
    embargoed = datacite._normalize(_rights_item([_eu_repo("embargoedAccess"), _CC_BY]))
    assert embargoed.license == "cc-by-4.0" and embargoed.access == "embargoed"
    restricted = datacite._normalize(_rights_item([_eu_repo("restrictedAccess")]))
    assert restricted.license is None and restricted.access == "restricted"
    # Positive control: a list holding only a licence still reads as before.
    plain = datacite._normalize(_rights_item([_CC_BY]))
    assert plain.license == "cc-by-4.0" and plain.access == "open"


@pytest.mark.asyncio
async def test_search_offset_requests_page_number_and_slices():
    captured = {}

    def rec(i):
        return {
            "id": f"10.x/{i}",
            "type": "dois",
            "attributes": {
                "doi": f"10.x/{i}",
                "titles": [{"title": f"t{i}"}],
                "publicationYear": 2020,
                "types": {},
            },
        }

    async def handler(request):
        captured.update(dict(request.url.params))
        return httpx.Response(
            200, json={"data": [rec(i) for i in range(10)], "meta": {"total": 100}}
        )

    transport = httpx.MockTransport(handler)
    async with httpx.AsyncClient(transport=transport) as client:
        total, recs = await datacite.search(client, "q", size=10, offset=20)
    assert captured["page[number]"] == "3"  # 20//10 + 1
    assert captured["page[size]"] == "10"
    assert len(recs) == 10  # 20%10 == 0, no slice


@pytest.mark.asyncio
async def test_every_search_request_asks_for_relevance_order():
    # DataCite's default order (no sort, or any unknown value) is most-recently-updated
    # first, which the router would interleave as if it were relevance.
    sent: list[dict[str, str]] = []

    async def handler(request):
        sent.append(dict(request.url.params))
        return httpx.Response(
            200,
            json={
                "data": [{"id": "10.x/1", "attributes": {"doi": "10.x/1", "types": {}}}],
                "meta": {"total": 30},
            },
        )

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        first = await datacite.search(client, "q", size=10)
        later = await datacite.search(
            client, "q", size=10, offset=20, filters={"published_before": 2020}
        )
    assert first == (30, [first[1][0]]) and first[1][0].id == "datacite:10.x/1"
    assert later[0] == 30
    assert "publicationYear" in sent[1]["query"] and sent[1]["page[number]"] == "3"
    assert [p.get("sort") for p in sent] == ["relevance", "relevance"], sent


def test_normalize_extracts_creator_orcid() -> None:
    item = {
        "attributes": {
            "doi": "10.x/y",
            "titles": [{"title": "t"}],
            "types": {},
            "creators": [
                {
                    "name": "A",
                    "nameIdentifiers": [
                        {
                            "nameIdentifier": "https://orcid.org/0000-0002-1825-0097",
                            "nameIdentifierScheme": "ORCID",
                        }
                    ],
                },
                {"name": "B"},
            ],
        }
    }
    r = datacite._normalize(item)
    assert r.creators[0].orcid == "0000-0002-1825-0097"
    assert r.creators[1].orcid is None


def test_normalize_extracts_funding() -> None:
    item = {
        "attributes": {
            "doi": "10.x/y",
            "titles": [{"title": "t"}],
            "types": {},
            "fundingReferences": [
                {"funderName": "NSF", "awardNumber": "ABC-123"},
                {"funderName": "NIH", "awardTitle": "Big Grant"},
                {"awardNumber": "no-funder"},
            ],
        }
    }
    r = datacite._normalize(item)
    assert r.funding == [
        FundingRef(funder="NSF", award="ABC-123"),
        FundingRef(funder="NIH", award="Big Grant"),
    ]


def test_rel_snake_cases_relation_types() -> None:
    from data_aggregator_mcp.models import _rel

    assert _rel("IsSupplementTo") == "is_supplement_to"
    assert _rel("isPartOf") == "is_part_of"
    assert _rel("IsVersionOf") == "is_version_of"


def test_normalize_extracts_related_links() -> None:
    item = {
        "attributes": {
            "doi": "10.x/y",
            "titles": [{"title": "t"}],
            "types": {},
            "relatedIdentifiers": [
                {"relatedIdentifier": "10.5281/zenodo.1", "relationType": "IsSupplementTo"},
                {"relatedIdentifier": "10.1/v1", "relationType": "IsVersionOf"},
            ],
        }
    }
    r = datacite._normalize(item)
    rels = {(link.rel, link.target_id) for link in r.links}
    assert ("is_supplement_to", "10.5281/zenodo.1") in rels
    assert ("is_version_of", "10.1/v1") in rels


# A 200 without a `data` record: tests/test_datacite_answers.py (now retried, then
# UpstreamUnavailableError, instead of NotFoundError).


LIVE = os.environ.get("DATA_AGGREGATOR_MCP_LIVE") == "1"
live_only = pytest.mark.skipif(not LIVE, reason="set DATA_AGGREGATOR_MCP_LIVE=1 to run")


@live_only
async def test_live_search_spans_multiple_repos() -> None:
    async with httpx.AsyncClient() as client:
        total, results = await datacite.search(client, "arabidopsis genome", size=5)
    assert total >= 1
    assert results and all(r.id.startswith("datacite:") for r in results)
    assert all(r.doi for r in results)


@live_only
async def test_live_search_returns_datacite_relevance_order_not_recent_edits() -> None:
    async def raw(client, **extra):
        params = {"query": "climate", "page[size]": "10", **extra}
        r = await client.get(f"{datacite.BASE_URL}/dois", params=params, timeout=30)
        return [(f"datacite:{x['id']}", x["attributes"]["updated"]) for x in r.json()["data"]]

    async with httpx.AsyncClient() as client:
        # The query as written, so the pages compared hold the same matches.
        _, ours = await datacite.search(client, "climate", size=10, plurals=False)
        recent = await raw(client)
        relevant = await raw(client, sort="relevance")
    # Control: unsorted, DataCite really does list the most recently updated first.
    assert [u for _, u in recent] == sorted((u for _, u in recent), reverse=True)
    ids = [r.id for r in ours]
    assert len(ids) == 10
    # Many records tie on score and swap between requests (and the order past the ties
    # changes with page size), so compare same-size pages by overlap, not order.
    assert len(set(ids) & {i for i, _ in relevant}) >= 5, (ids, relevant)
    assert len(set(ids) & {i for i, _ in recent}) < 5, (ids, recent)


def _hosted(doi: str, client_id: str) -> dict:
    return {
        "data": {
            "id": doi,
            "attributes": {
                "doi": doi,
                "titles": [{"title": "t"}],
                "types": {"resourceTypeGeneral": "Dataset"},
            },
            "relationships": {"client": {"data": {"id": client_id}}},
        }
    }


async def test_resolve_lists_a_portal_articles_files_by_the_id_on_its_page(
    httpx_mock: HTTPXMock,
) -> None:
    # HyDaT (round 3 T4 S21) on Monash Bridges: its DOI carries no article id, and its
    # client is not named for Figshare (both live 2026-10-17).
    doi = "10.26180/5f4c8d5815940"
    record = _hosted(doi, "monash.repo")
    page = "https://bridges.monash.edu/articles/dataset/Honeybee_video_tracking_data/12895433"
    record["data"]["attributes"]["url"] = page
    httpx_mock.add_response(url=f"https://api.datacite.org/dois/{doi}", json=record)
    article = {"doi": doi, "files": [_fs_file("tracks.csv")]}
    httpx_mock.add_response(url="https://api.figshare.com/v2/articles/12895433", json=article)
    async with httpx.AsyncClient() as client:
        r = await datacite.resolve(client, doi)
    assert (r.source, [f.name for f in r.files]) == ("figshare", ["tracks.csv"])


def _fs_file(name: str) -> dict:
    return {
        "name": name,
        "size": 10,
        "is_link_only": False,
        "download_url": "https://ndownloader.figshare.com/files/1",
        "computed_md5": "ab",
    }


@pytest.mark.parametrize(
    ("doi", "client_id", "files_url", "status", "why"),
    [
        (
            "10.6084/m9.figshare.32732757.v1",
            "figshare.ars",
            "https://api.figshare.com/v2/articles/32732757/versions/1",
            404,
            "Figshare answers 404 for article 32732757 version 1: withdrawn or removed upstream",
        ),
        (
            "10.17605/osf.io/pq28s",
            "cos.osf",
            "https://api.osf.io/v2/nodes/pq28s/files/osfstorage/",
            401,
            "OSF withholds the files of pq28s from anonymous callers (HTTP 401): "
            "the record is withdrawn or private",
        ),
    ],
)
async def test_resolve_keeps_a_withdrawn_record_without_files_and_says_why(
    httpx_mock: HTTPXMock, monkeypatch, doi, client_id, files_url, status, why
) -> None:
    """User decision 2026-10-04: a record whose host withdrew it (Figshare 404, OSF 401)
    while DataCite still lists it resolves with its metadata, files=[] and a note — it
    failed the whole resolve before, the OSF one as an outage. An outage on the host
    still fails it: only the host's own "not served" answer is read as withdrawn."""
    from data_aggregator_mcp.errors import UpstreamUnavailableError

    async def _no_sleep(*_a, **_k):
        return None

    monkeypatch.setattr("data_aggregator_mcp._http.asyncio.sleep", _no_sleep)
    datacite_url = f"https://api.datacite.org/dois/{doi}"
    httpx_mock.add_response(url=datacite_url, json=_hosted(doi, client_id))
    httpx_mock.add_response(url=files_url, status_code=status)
    async with httpx.AsyncClient() as client:
        r = await datacite.resolve(client, doi)
        assert (r.title, r.doi, r.files, r.errors) == ("t", doi, [], {})
        assert r.truncated == {"files": f"none listed: {why}; DataCite still holds the record"}
        # control: the same record during a host outage still fails the resolve
        httpx_mock.add_response(url=datacite_url, json=_hosted(doi, client_id))
        for _ in range(3):
            httpx_mock.add_response(url=files_url, status_code=503)
        with pytest.raises(UpstreamUnavailableError, match=r"last HTTP 503"):
            await datacite.resolve(client, doi)


@live_only
@pytest.mark.parametrize(
    "doi", ["10.6084/m9.figshare.32732757.v1", "10.17605/osf.io/pq28s", "10.17605/osf.io/ybdw4"]
)
async def test_live_withdrawn_records_resolve_without_files(doi) -> None:
    async with httpx.AsyncClient(timeout=60) as client:
        r = await datacite.resolve(client, doi)
        # positive control: a served record on the same host still lists its files
        served = "10.6084/m9.figshare.28283042.v1" if "figshare" in doi else "10.17605/osf.io/5pfej"
        ok = await datacite.resolve(client, served)
    assert (r.doi, r.files) == (doi, [])
    assert r.truncated["files"].startswith("none listed: ")
    assert ("withdrawn" in r.truncated["files"]) and r.title
    assert ok.files and "files" not in ok.truncated


@live_only
async def test_live_an_osf_node_names_its_components_and_add_on_storage() -> None:
    async with httpx.AsyncClient(timeout=60, follow_redirects=True) as client:
        rpp = await datacite.resolve(client, "10.17605/OSF.IO/EZCUJ")
        gh = await datacite.resolve(client, "10.17605/OSF.IO/SXPE8")
        plain = await datacite.resolve(client, "10.17605/osf.io/5pfej")
    assert rpp.truncated["files"].startswith("not listed: the files of its ")
    assert "osf.io/ezum7" in rpp.truncated["files"]
    assert gh.truncated["files"].startswith("not listed: its files on github.")
    # Positive control: a node with neither lists its files and no note.
    assert plain.files and "files" not in plain.truncated


@live_only
async def test_live_figshare_portals_under_other_clients_list_their_files() -> None:
    async with httpx.AsyncClient(timeout=60, follow_redirects=True) as client:
        # Round 3 T4 S21, HyDaT on Monash Bridges: its DOI carries no article id.
        hydat = await datacite.resolve(client, "10.26180/5f4c8d5815940")
        # A Queen's Belfast collection: no files of its own, and not called withdrawn.
        coll = await datacite.resolve(client, "10.17034/c.8718502")
        # Positive control: an Open University article whose DOI carries its id.
        ou = await datacite.resolve(client, "10.21954/ou.rd.31988460")
    assert (hydat.source, coll.source, ou.source) == ("figshare", "figshare", "figshare")
    assert hydat.files and ou.files
    assert coll.files == [] and "files" not in coll.truncated


@live_only
async def test_live_resolve_dryad_doi() -> None:
    async with httpx.AsyncClient() as client:
        r = await datacite.resolve(client, "10.5061/dryad.98sf7m0wt")
    assert r.doi == "10.5061/dryad.98sf7m0wt"
    assert r.source == "dryad"


@live_only
async def test_live_resolve_dataverse_doi_attaches_files() -> None:
    # Harvard Dataverse DOI (gdcc.harvard-dv → source="dataverse"); resolve must
    # fan out to the Dataverse manifest resolver and populate files[].
    async with httpx.AsyncClient(follow_redirects=True) as client:
        r = await datacite.resolve(client, "datacite:10.7910/DVN/TJCLKP")
    assert r.source == "dataverse"
    assert r.files


@live_only
async def test_live_resolve_another_dataverse_doi_attaches_files() -> None:
    # The same fan-out on e-cienciaDatos (gdcc.consorcio): Harvard has refused GitHub's
    # runners since 2026-12-23.
    async with httpx.AsyncClient(follow_redirects=True) as client:
        r = await datacite.resolve(client, "datacite:10.21950/5SCIIO")
    assert r.source == "dataverse"
    assert r.files


@live_only
async def test_live_dataverse_sites_under_other_clients_list_their_files() -> None:
    async with httpx.AsyncClient(follow_redirects=True) as client:
        borealis = await datacite.resolve(client, "10.5683/SP3/AAQUUG")
        darus = await datacite.resolve(client, "10.18419/DARUS-458")
        # GEUS knows its DOI only as 10.22008/FK2/U1AYHJ; DataCite gives it in lowercase.
        geus = await datacite.resolve(client, "10.22008/fk2/u1ayhj")
        # Positive control: another record of DaRUS's client, not held in a Dataverse.
        elib = await datacite.resolve(client, "10.18419/opus-20593")
    assert (borealis.source, darus.source, geus.source) == ("dataverse",) * 3
    assert borealis.files and darus.files and geus.files
    assert (elib.source, elib.files) == ("tib.ubs", [])


async def test_resolve_zenodo_doi_skips_datacite_and_goes_straight_to_zenodo(
    httpx_mock: HTTPXMock,
) -> None:
    """E5: a DOI in Zenodo's own 10.5281 namespace resolves to the native record, so
    the DataCite GET was only ever discarded. Registering no DataCite response proves
    it is not requested — pytest-httpx fails loud on any unmatched request."""
    from data_aggregator_mcp import datacite

    httpx_mock.add_response(
        url="https://zenodo.org/api/records/7654321",
        json={
            "id": 7654321,
            "doi": "10.5281/zenodo.7654321",
            "metadata": {"title": "Z"},
            "files": [
                {
                    "key": "data.csv",
                    "size": 10,
                    "links": {"self": "https://zenodo.org/.../data.csv/content"},
                    "checksum": "md5:abc",
                }
            ],
        },
    )
    async with httpx.AsyncClient() as client:
        r = await datacite.resolve(client, "datacite:10.5281/zenodo.7654321")
    assert r.source == "zenodo"
    assert [f.name for f in r.files] == ["data.csv"]
    assert [str(req.url) for req in httpx_mock.get_requests()] == [
        "https://zenodo.org/api/records/7654321"
    ]


async def test_resolve_zenodo_record_off_the_5281_prefix_still_delegates_after_datacite(
    httpx_mock: HTTPXMock,
) -> None:
    """The short-circuit is narrow by design: a Zenodo-client record minted under some
    other prefix is unknowable without asking DataCite, so it keeps the fetch-then-
    delegate path. Coverage is unchanged; only the cost of the common case moved."""
    from data_aggregator_mcp import datacite

    httpx_mock.add_response(
        url="https://api.datacite.org/dois/10.9999/zenodo.7654321",
        json={
            "data": {
                "attributes": {
                    "doi": "10.9999/zenodo.7654321",
                    "titles": [{"title": "Z"}],
                    "types": {"resourceTypeGeneral": "Dataset"},
                },
                "relationships": {"client": {"data": {"id": "cern.zenodo"}}},
            }
        },
    )
    httpx_mock.add_response(
        url="https://zenodo.org/api/records/7654321",
        json={
            "id": 7654321,
            "doi": "10.9999/zenodo.7654321",
            "metadata": {"title": "Z"},
            "files": [
                {
                    "key": "data.csv",
                    "size": 10,
                    "links": {"self": "https://zenodo.org/.../data.csv/content"},
                    "checksum": "md5:abc",
                }
            ],
        },
    )
    async with httpx.AsyncClient() as client:
        r = await datacite.resolve(client, "datacite:10.9999/zenodo.7654321")
    assert r.source == "zenodo"
    assert [f.name for f in r.files] == ["data.csv"]
    assert len(httpx_mock.get_requests()) == 2


def test_normalize_ignores_non_orcid_scheme_even_if_shape_matches():
    """An ISNI/GND identifier can match the ORCID shape; only a creator whose
    nameIdentifierScheme is ORCID (or an orcid.org URL) yields an ORCID."""
    item = {
        "attributes": {
            "doi": "10.x/y",
            "titles": [{"title": "t"}],
            "types": {},
            "creators": [
                {
                    "name": "A",
                    "nameIdentifiers": [
                        {"nameIdentifier": "0000-0001-2103-2683", "nameIdentifierScheme": "ISNI"}
                    ],
                },
                {
                    "name": "B",
                    "nameIdentifiers": [
                        {"nameIdentifier": "0000-0002-1825-0097", "nameIdentifierScheme": "ORCID"}
                    ],
                },
            ],
        }
    }
    r = datacite._normalize(item)
    assert r.creators[0].orcid is None  # ISNI shape matched but scheme wrong → rejected
    assert r.creators[1].orcid == "0000-0002-1825-0097"


def test_normalize_populates_metrics_from_attributes() -> None:
    from data_aggregator_mcp.datacite import _normalize

    item = {
        "attributes": {
            "doi": "10.5061/dryad.x",
            "titles": [{"title": "t"}],
            "types": {"resourceTypeGeneral": "Dataset"},
            "citationCount": 5,
            "viewCount": 200,
            "downloadCount": 17,
        }
    }
    r = _normalize(item)
    assert r.metrics is not None
    assert r.metrics.citations == 5
    assert r.metrics.views == 200
    assert r.metrics.downloads == 17


def test_normalize_metrics_none_when_absent() -> None:
    from data_aggregator_mcp.datacite import _normalize

    item = {"attributes": {"doi": "10.5061/dryad.y", "titles": [{"title": "t"}]}}
    assert _normalize(item).metrics is None


def test_normalize_populates_last_updated() -> None:
    from data_aggregator_mcp.datacite import _normalize

    item = {
        "attributes": {
            "doi": "10.x/y",
            "titles": [{"title": "t"}],
            "updated": "2025-03-04T00:00:00Z",
        }
    }
    assert _normalize(item).last_updated == "2025-03-04T00:00:00Z"


@pytest.mark.asyncio
async def test_resolve_openneuro_doi_dispatches_to_openneuro_files(monkeypatch):
    from data_aggregator_mcp import datacite

    # A minimal DataCite record whose client id maps to source="openneuro".
    record = {
        "data": {
            "id": "10.18112/openneuro.ds000001.v1.0.0",
            "attributes": {
                "doi": "10.18112/openneuro.ds000001.v1.0.0",
                "titles": [{"title": "Balloon Analog Risk-taking Task"}],
                "publisher": "OpenNeuro",
                "types": {"resourceTypeGeneral": "Dataset"},
            },
            "relationships": {"client": {"data": {"id": "sul.openneuro"}}},
        }
    }

    async def fake_files(client, doi):
        assert doi == "10.18112/openneuro.ds000001.v1.0.0"
        return [FileEntry(name="README", url="https://openneuro.org/x", source="openneuro")]

    # Prove the wiring is actually present before we replace it — setitem would
    # otherwise insert the key and green-pass even on an un-wired build.
    assert "openneuro" in datacite._FILE_RESOLVERS
    # _FILE_RESOLVERS captures the function object at import time, so rebinding
    # openneuro.files would not reach the dispatch dict — patch the entry directly.
    monkeypatch.setitem(datacite._FILE_RESOLVERS, "openneuro", fake_files)

    async def handler(request):
        return httpx.Response(200, json=record)

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as c:
        r = await datacite.resolve(c, "datacite:10.18112/openneuro.ds000001.v1.0.0")
    assert r.source == "openneuro"
    assert [f.name for f in r.files] == ["README"]


# IRON_LAW_OK


def test_access_open_requires_a_real_licence_host() -> None:
    """rightsUri is upstream-controlled; a substring match would flip access to open.

    DataCite has no access field, so `access="open"` is inferred from the licence.
    Before the host check, `http://paywall.example.com/creativecommons.org` inferred
    open — mislabelling a closed record as freely reusable.
    """
    assert (
        datacite._access_from_rights(
            [{"rightsUri": "https://creativecommons.org/licenses/by/4.0/"}]
        )
        == "open"
    )
    assert datacite._access_from_rights([{"rightsIdentifier": "CC-BY-4.0"}]) == "open"
    assert (
        datacite._access_from_rights(
            [{"rightsUri": "http://paywall.example.com/creativecommons.org"}]
        )
        is None
    )
    assert (
        datacite._access_from_rights([{"rightsUri": "https://creativecommons.org.evil.com/by"}])
        is None
    )
    assert datacite._access_from_rights([]) is None
    assert datacite._access_from_rights(None) is None


def _dataverse_item(doi: str, client_id: str, url: str | None) -> dict:
    attrs: dict = {
        "doi": doi,
        "titles": [{"title": "t"}],
        "types": {"resourceTypeGeneral": "Dataset"},
    }
    if url is not None:
        attrs["url"] = url
    return {
        "id": doi,
        "type": "dois",
        "attributes": attrs,
        "relationships": {"client": {"data": {"id": client_id, "type": "clients"}}},
    }


_DV_FILES = {
    "data": {
        "id": 6,
        "latestVersion": {
            "files": [
                {
                    "label": "a.csv",
                    "restricted": False,
                    "dataFile": {
                        "id": 7,
                        "filename": "a.csv",
                        "filesize": 1,
                        "md5": "m",
                        "checksum": {"type": "MD5", "value": "m"},
                    },
                }
            ]
        },
    }
}


async def test_resolve_dataverse_doi_queries_its_own_installation(httpx_mock: HTTPXMock) -> None:
    """Audit 2026-09-22 M11: every client id containing "dataverse" was sent to the
    HARVARD API, so a DataverseNO record (10.18710, dataverse.no) got Harvard's 404
    and a failed resolve. The installation is the host of the record's DataCite
    landing URL; Harvard is only the fallback for Harvard's own DOIs."""
    no_doi = "10.18710/F79PSN"
    httpx_mock.add_response(
        url=f"https://api.datacite.org/dois/{no_doi}",
        json={
            "data": _dataverse_item(
                no_doi,
                "brage.dataverseno",
                f"https://dataverse.no/citation?persistentId=doi:{no_doi}",
            )
        },
    )
    httpx_mock.add_response(
        url=f"https://dataverse.no/api/datasets/:persistentId/?persistentId=doi:{no_doi}",
        json=_DV_FILES,
    )
    hv_doi = "10.7910/DVN/TJCLKP"
    httpx_mock.add_response(
        url=f"https://api.datacite.org/dois/{hv_doi}",
        json={
            "data": _dataverse_item(
                hv_doi,
                "gdcc.harvard-dv",
                f"https://dataverse.harvard.edu/citation?persistentId=doi:{hv_doi}",
            )
        },
    )
    httpx_mock.add_response(
        url=f"https://dataverse.harvard.edu/api/datasets/:persistentId/?persistentId=doi:{hv_doi}",
        json=_DV_FILES,
    )
    async with httpx.AsyncClient() as client:
        r = await datacite.resolve(client, f"datacite:{no_doi}")
        assert r.source == "dataverse"
        assert [f.url for f in r.files] == ["https://dataverse.no/api/access/datafile/7"]
        # positive control: a Harvard record still lists from Harvard
        h = await datacite.resolve(client, f"datacite:{hv_doi}")
        assert [f.url for f in h.files] == ["https://dataverse.harvard.edu/api/access/datafile/7"]


async def test_resolve_dataverse_without_landing_url_does_not_guess_harvard(
    httpx_mock: HTTPXMock,
) -> None:
    """No landing URL and not a Harvard DOI: the installation is unknown, so no file
    listing is attempted (logged) rather than querying a server that cannot hold it.
    pytest-httpx fails the test on any unexpected request (e.g. to Harvard)."""
    doi = "10.34894/ABCDEF"
    httpx_mock.add_response(
        url=f"https://api.datacite.org/dois/{doi}",
        json={"data": _dataverse_item(doi, "dans.dataversenl", None)},
    )
    async with httpx.AsyncClient() as client:
        r = await datacite.resolve(client, f"datacite:{doi}")
    assert r.source == "dataverse" and r.files == []


def _page(*records: dict) -> httpx.AsyncClient:
    """A client whose every request answers one DataCite search page of ``records``."""
    body = {"data": list(records), "meta": {"total": len(records)}}
    return httpx.AsyncClient(
        transport=httpx.MockTransport(lambda _r: httpx.Response(200, json=body))
    )


@pytest.mark.parametrize(
    ("published", "year"),
    [
        ("²⁰²⁰", None),  # superscripts: str.isdigit() is True, int() refuses them
        ("1" * 5000, None),  # past int()'s 4,300-digit limit for a str
        ("20201", None),  # not a YYYY year
        (True, None),  # JSON true: a bool is an int to isinstance
        ("٢٠٢٠", 2020),  # Arabic-Indic decimal digits: int() reads them
        ("2020", 2020),
        (2020, 2020),
        (None, None),
    ],
    ids=["superscript", "5000-digits", "5-digits", "bool", "arabic-indic", "str", "int", "absent"],
)
async def test_a_record_with_an_unreadable_year_keeps_the_page_and_drops_only_the_year(
    published, year
) -> None:
    """``_is_record`` does not type ``publicationYear``, and ``_year`` read any string
    ``str.isdigit`` passes with ``int()``, which raised ValueError on superscript digits
    and on a string past its digit limit: one such record failed the whole DataCite
    page (``errors["datacite"]``) and the record beside it was lost with it."""
    odd = _item()
    odd["attributes"]["publicationYear"] = published
    good = _item()
    good["attributes"]["doi"] = "10.5061/dryad.good"
    async with _page(odd, good) as client:
        total, hits = await datacite.search(client, "retina")
    assert total == 2
    assert [(h.doi, h.year) for h in hits] == [
        ("10.5061/dryad.98sf7m0wt", year),
        ("10.5061/dryad.good", 2023),  # positive control: the record beside it
    ]


@pytest.mark.parametrize(
    "doi",
    [
        "",
        ".",
        "..",
        "../clients",
        "../dois/10.5061/other",
        "10.1/../../clients",
        "10.1/./a",
        "a/..",
    ],
)
async def test_a_dot_segment_cannot_steer_resolve_off_the_doi(doi) -> None:
    """The DOI goes into the request path, where the client collapses a ``.`` or ``..``
    segment: ``../dois/10.5061/other`` resolved 10.5061/other, ``../clients`` asked the
    client list and ``""`` the DOI list, and both were reported as a DataCite outage.
    A bare id holding ``/`` reaches here from ``router.resolve`` as a DOI."""
    seen: list[str] = []
    other = _item()
    other["attributes"]["doi"] = "10.5061/other"
    other["relationships"]["client"]["data"]["id"] = "tdl.tdl"  # no file resolver

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request.url.path)
        if request.url.path == "/dois/10.5061/other":
            return httpx.Response(200, json={"data": other})
        return httpx.Response(404)

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        with pytest.raises(NotFoundError, match="DataCite has no DOI"):
            await datacite.resolve(client, f"datacite:{doi}")
        if "/" in doi:  # the router's bare-DOI route
            with pytest.raises(NotFoundError, match="DataCite has no DOI"):
                await router.resolve(client, doi)
        assert seen == []
        # positive control: a DOI whose dots are not whole segments is asked as written
        assert (await datacite.resolve(client, "datacite:10.5061/other")).doi == "10.5061/other"
        for unknown in ("10.1/..a", "10.1/.a./b.."):
            with pytest.raises(NotFoundError, match="DataCite has no DOI"):
                await datacite.resolve(client, f"datacite:{unknown}")
    assert seen == ["/dois/10.5061/other", "/dois/10.1/..a", "/dois/10.1/.a./b.."]


@pytest.mark.parametrize("children_status", [404, 200])
async def test_an_osf_node_gone_after_its_files_were_listed_keeps_the_record(
    children_status,
) -> None:
    """``resolve`` lists an OSF node's files, then asks OSF what that list leaves out,
    in two calls. A node OSF stopped serving between them (404 on ``nodes/`` and
    ``registrations/``) raised NotFoundError out of ``resolve``, for a DOI DataCite
    holds: the user decision of 2026-10-04 keeps such a record with a note. The files
    the first call already listed are kept too (guardrails-review on #517): only the
    second question went unanswered, and the note says so."""
    doi = "10.17605/osf.io/ezcuj"
    listed = {
        "data": [
            {
                "id": "f1",
                "attributes": {"kind": "file", "name": "a.csv", "size": 3, "extra": {}},
                "links": {"download": "https://osf.io/download/f1/"},
            }
        ],
        "links": {"next": None},
    }
    elsewhere = {
        "/v2/nodes/ezcuj/children/": {"data": [], "links": {"next": None, "meta": {"total": 0}}},
        "/v2/nodes/ezcuj/files/": {
            "data": [{"id": "ezcuj:osfstorage", "attributes": {"provider": "osfstorage"}}],
            "links": {"next": None},
        },
    }

    def handler(request: httpx.Request) -> httpx.Response:
        path = request.url.path
        if path == f"/dois/{doi}":
            return httpx.Response(200, json=_hosted(doi, "cos.osf"))
        if path == "/v2/nodes/ezcuj/files/osfstorage/":
            return httpx.Response(200, json=listed)
        if children_status == 200 and path in elsewhere:
            return httpx.Response(200, json=elsewhere[path])
        return httpx.Response(404)

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        r = await datacite.resolve(client, doi)
    assert (r.doi, r.title) == (doi, "t")
    assert [f.name for f in r.files] == ["a.csv"]
    if children_status == 404:
        note = r.truncated["files"]
        assert note.startswith("not checked for files this listing leaves out: OSF ")
        assert "none listed" not in note
    else:  # positive control: a node OSF still serves lists its file and no note
        assert r.truncated == {}
