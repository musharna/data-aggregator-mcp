from __future__ import annotations

import json
import os
import re
from urllib.parse import unquote

import httpx
import pytest
from pytest_httpx import HTTPXMock

from data_aggregator_mcp import _http, scholix

_URL = "https://api.scholexplorer.openaire.eu/v3/Links?sourcePid=10.5061/dryad.x"


@pytest.fixture(autouse=True)
def no_sleep(monkeypatch: pytest.MonkeyPatch) -> None:
    """Retried failures here would otherwise sleep through the real backoff."""

    async def _no_sleep(*_a: object) -> None:
        return None

    monkeypatch.setattr(_http.asyncio, "sleep", _no_sleep)


def _rec(target_type: str, doi: str | None, rel: str = "IsSupplementedBy") -> dict:
    ident = [{"ID": doi, "IDScheme": "doi", "IDURL": None}] if doi else []
    ident.append({"ID": "50|abc", "IDScheme": "openaireIdentifier", "IDURL": None})
    return {
        "RelationshipType": {"Name": rel, "SubType": "", "SubTypeSchema": ""},
        "source": {"Identifier": [{"ID": "10.5061/dryad.x", "IDScheme": "doi"}]},
        "target": {"Identifier": ident, "Type": target_type, "Title": "t"},
    }


def _ra_datacite(httpx_mock: HTTPXMock, *dois: str) -> None:
    """doi.org RA answer registering every DOI with DataCite."""
    httpx_mock.add_response(
        url="https://doi.org/ra/" + ",".join(dois),
        json=[{"DOI": d, "RA": "DataCite"} for d in dois],
    )


async def test_links_for_maps_dataset_target_to_datacite(httpx_mock: HTTPXMock) -> None:
    httpx_mock.add_response(
        url=_URL,
        json={"totalLinks": 1, "result": [_rec("dataset", "10.1594/PANGAEA.1")]},
    )
    _ra_datacite(httpx_mock, "10.1594/PANGAEA.1")
    async with httpx.AsyncClient() as client:
        links, error = await scholix.links_for(client, "10.5061/dryad.x")
    assert len(links) == 1 and error is None
    assert links[0].target_id == "datacite:10.1594/PANGAEA.1"
    # source IsSupplementedBy target: the dataset supplements the queried record
    assert links[0].rel == "is_supplemented_by"


async def test_links_for_drops_literature_citation_edges(httpx_mock: HTTPXMock) -> None:
    httpx_mock.add_response(
        url=_URL,
        json={
            "totalLinks": 2,
            "result": [
                _rec("literature", "10.1093/nar/gky1", rel="IsRelatedTo"),
                _rec("software", "10.5281/zenodo.9", rel="References"),
            ],
        },
    )
    _ra_datacite(httpx_mock, "10.5281/zenodo.9")
    async with httpx.AsyncClient() as client:
        links, error = await scholix.links_for(client, "10.5061/dryad.x")
    # literature (citation) dropped; software kept as datacite:
    assert [lnk.target_id for lnk in links] == ["datacite:10.5281/zenodo.9"]
    assert links[0].rel == "references"


async def test_links_for_skips_target_without_doi(httpx_mock: HTTPXMock) -> None:
    httpx_mock.add_response(url=_URL, json={"totalLinks": 1, "result": [_rec("dataset", None)]})
    async with httpx.AsyncClient() as client:
        assert await scholix.links_for(client, "10.5061/dryad.x") == ([], None)


async def test_links_for_empty_doi_returns_empty() -> None:
    async with httpx.AsyncClient() as client:
        assert await scholix.links_for(client, None) == ([], None)
        assert await scholix.links_for(client, "") == ([], None)


async def test_links_for_404_is_a_named_failure_not_no_links(httpx_mock: HTTPXMock) -> None:
    """ScholeXplorer answers a PID with no links with 200 and an empty ``result`` (and a
    wrong path with 500), so a 404 is not "no links"; it used to read as exactly that."""
    httpx_mock.add_response(url=_URL, status_code=404)
    async with httpx.AsyncClient() as client:
        assert await scholix.links_for(client, "10.5061/dryad.x") == (
            [],
            "ScholeXplorer lookup failed (NotFoundError: [NotFoundError] ScholeXplorer → "
            "HTTP 404: ); data links unknown",
        )


# ---------------------------------------------------------------------------
# Fix — links_for must degrade to [] on non-JSON body (e.g. HTML error page)
# ---------------------------------------------------------------------------


async def test_links_for_html_body_returns_empty(httpx_mock: HTTPXMock) -> None:
    """A 200 response with an HTML body (e.g. a WAF error page) must return []
    without raising — Scholix links are enrichment only."""
    httpx_mock.add_response(
        url=_URL,
        text="<html><body>Service Unavailable</body></html>",
        headers={"Content-Type": "text/html"},
        is_reusable=True,  # the shared HTTP layer retries an unparseable 200
    )
    async with httpx.AsyncClient() as client:
        links, error = await scholix.links_for(client, "10.5061/dryad.x")
    assert links == []
    assert error is not None and "unparseable 200 body" in error and "JSONDecodeError" in error


LIVE = os.environ.get("DATA_AGGREGATOR_MCP_LIVE") == "1"
live_only = pytest.mark.skipif(not LIVE, reason="set DATA_AGGREGATOR_MCP_LIVE=1 to run")


@live_only
async def test_live_scholix_pangaea_returns_mappable_targets() -> None:
    # PANGAEA 10.1594/PANGAEA.745671 is densely linked; targets map to datacite:
    async with httpx.AsyncClient() as client:
        links, error = await scholix.links_for(client, "10.1594/PANGAEA.745671")
    assert links  # non-empty
    assert all(lnk.target_id.startswith("datacite:") for lnk in links)


@pytest.mark.parametrize(
    ("scholix_rel", "ours"),
    [
        ("IsSupplementedBy", "is_supplemented_by"),
        ("IsSupplementTo", "is_supplement_to"),
        ("References", "references"),
        ("IsReferencedBy", "is_referenced_by"),
        ("IsRelatedTo", "is_related_to"),
        ("SomethingNew", "is_related_to"),  # unknown stays the neutral rel
    ],
)
async def test_links_for_keeps_relation_direction(
    httpx_mock: HTTPXMock, scholix_rel: str, ours: str
) -> None:
    """L23 (audit 2026-09-22): each inverse pair collapsed onto ONE rel, so "the paper IS
    SUPPLEMENTED BY this dataset" and "the paper IS A SUPPLEMENT TO this dataset" both
    read ``is_supplement_to`` — the direction of the edge, relative to the queried DOI,
    was lost (and for IsSupplementedBy, inverted). Same for References/IsReferencedBy.
    Rels are named in the DataCite snake-case vocabulary the rest of ``links`` uses."""
    httpx_mock.add_response(
        url=_URL, json={"totalLinks": 1, "result": [_rec("dataset", "10.1/d", rel=scholix_rel)]}
    )
    _ra_datacite(httpx_mock, "10.1/d")
    async with httpx.AsyncClient() as client:
        links, error = await scholix.links_for(client, "10.5061/dryad.x")
    assert [(lnk.rel, lnk.target_id) for lnk in links] == [(ours, "datacite:10.1/d")]


async def test_links_for_keeps_only_data_targets_and_labels_by_registration_agency(
    httpx_mock: HTTPXMock,
) -> None:
    """X-H2 (audit 2026-09-27): Scholix v3 types papers ``publication`` (never the
    ``literature`` the drop-list named), so every citation edge survived and was
    force-labelled ``datacite:`` — the Phelipanche paper (10.3390/plants13060869) got 9
    "data links", all Crossref journal articles. Keep dataset/software targets only, and
    claim ``datacite:`` only for DOIs DataCite registered (doi.org RA API)."""
    httpx_mock.add_response(
        url=_URL,
        json={
            "totalLinks": 5,
            "result": [
                _rec("publication", "10.1186/gb-2010-11-2-r14", rel="IsRelatedTo"),
                _rec("literature", "10.1093/nar/gky1", rel="IsRelatedTo"),
                _rec("other", "10.1234/other.1", rel="IsRelatedTo"),
                _rec("dataset", "10.5061/dryad.t4b8gtjgj"),
                _rec("dataset", "10.1016/j.dib.2020.1"),  # a Crossref-registered dataset
            ],
        },
    )
    httpx_mock.add_response(
        url="https://doi.org/ra/10.5061/dryad.t4b8gtjgj,10.1016/j.dib.2020.1",
        json=[
            {"DOI": "10.5061/dryad.t4b8gtjgj", "RA": "DataCite"},
            {"DOI": "10.1016/j.dib.2020.1", "RA": "Crossref"},
        ],
    )
    async with httpx.AsyncClient() as client:
        links, error = await scholix.links_for(client, "10.5061/dryad.x")
    assert [lnk.target_id for lnk in links] == [
        "datacite:10.5061/dryad.t4b8gtjgj",  # positive control: a DataCite dataset
        "10.1016/j.dib.2020.1",  # data, but not DataCite's: the bare DOI claims no agency
    ]


async def test_registration_agency_outage_keeps_data_links_as_bare_dois(
    httpx_mock: HTTPXMock,
) -> None:
    """The doi.org RA lookup only decides the ``datacite:`` label. When it fails (here an
    HTML error page in place of JSON), the data links must still come back — bare, since
    a bare DOI claims no agency — instead of the lookup failure sinking the whole
    OpenAIRE resolve that Scholix links merely enrich."""
    httpx_mock.add_response(
        url=_URL,
        json={
            "totalLinks": 2,
            "result": [
                _rec("dataset", "10.5061/dryad.t4b8gtjgj"),
                _rec("publication", "10.1186/gb-2010-11-2-r14", rel="IsRelatedTo"),
            ],
        },
    )
    httpx_mock.add_response(
        url="https://doi.org/ra/10.5061/dryad.t4b8gtjgj",
        text="<html><body>502 Bad Gateway</body></html>",
        headers={"Content-Type": "text/html"},
        is_reusable=True,  # the shared HTTP layer retries a non-JSON 200
    )
    async with httpx.AsyncClient() as client:
        links, error = await scholix.links_for(client, "10.5061/dryad.x")
    # Positive control inside: the data target survives and the citation is still dropped.
    assert [lnk.target_id for lnk in links] == ["10.5061/dryad.t4b8gtjgj"]
    # ...and the bare DOI is reported as unchecked, not passed off as "not DataCite".
    assert error is not None and "registration-agency lookup failed" in error


@live_only
async def test_live_citation_only_paper_yields_no_data_links() -> None:
    """X-H2 live: every ScholeXplorer edge of 10.3390/plants13060869 is a publication."""
    async with httpx.AsyncClient() as client:
        assert await scholix.links_for(client, "10.3390/plants13060869") == ([], None)
        pangaea, _ = await scholix.links_for(client, "10.1594/PANGAEA.745671")  # control
    assert pangaea and all(lnk.target_id.startswith("datacite:") for lnk in pangaea)


@pytest.mark.parametrize("bad_id", [123, 1.5, True, ["10.5/x"], {"doi": "10.5/x"}])
async def test_a_target_doi_that_is_not_a_string_skips_that_link_only(
    httpx_mock: HTTPXMock, bad_id: object
) -> None:
    """A data target whose DOI identifier's ``ID`` was not a string reached the agency
    batch (``"," in``, ``",".join``) and ``Link`` as it came: ``links_for`` raised
    ``TypeError`` out of ``openaire.resolve``, the outage it promises to degrade. Now that
    one link is skipped and named in the reason; the page's other links still come back."""
    bad = _rec("dataset", "10.5/placeholder")
    bad["target"]["Identifier"][0]["ID"] = bad_id
    httpx_mock.add_response(
        url=_URL,
        json={"result": [_rec("dataset", "10.5/good"), bad, _rec("software", "10.5/sw")]},
    )
    _ra_datacite(httpx_mock, "10.5/good", "10.5/sw")
    async with httpx.AsyncClient() as client:
        links, error = await scholix.links_for(client, "10.5061/dryad.x")
    # Positive control: the well-formed links on the same page survive, labelled.
    assert [lnk.target_id for lnk in links] == ["datacite:10.5/good", "datacite:10.5/sw"]
    # ...and the skipped one is reported, so the record is not cached as complete.
    assert error == (
        "ScholeXplorer sent 1 data link(s) whose target DOI is not a UTF-8 string; skipped"
    )


async def test_a_target_doi_utf8_cannot_carry_skips_that_link_only(httpx_mock: HTTPXMock) -> None:
    """JSON's ``\\ud800`` escape decodes to a lone surrogate, a ``str`` UTF-8 cannot
    encode, so it passed the string check and raised ``UnicodeEncodeError`` out of
    ``links_for`` when the agency batch was quoted into the URL (and would have failed
    the record's JSON output after that). That one link is skipped and named."""
    page = {"result": [_rec("dataset", "10.5/\ud800x"), _rec("dataset", "10.5/café")]}
    # As the wire carries it: json.dumps escapes the surrogate to the ASCII ``\ud800``.
    httpx_mock.add_response(url=_URL, content=json.dumps(page).encode("ascii"))
    # Positive control: a DOI with a real non-ASCII character is batched and labelled.
    httpx_mock.add_response(
        url="https://doi.org/ra/10.5/caf%C3%A9", json=[{"DOI": "10.5/café", "RA": "DataCite"}]
    )
    async with httpx.AsyncClient() as client:
        links, error = await scholix.links_for(client, "10.5061/dryad.x")
    assert [lnk.target_id for lnk in links] == ["datacite:10.5/café"]
    assert error == (
        "ScholeXplorer sent 1 data link(s) whose target DOI is not a UTF-8 string; skipped"
    )


def _ra_datacite_for_whatever_is_asked(httpx_mock: HTTPXMock) -> list[str]:
    """doi.org answering DataCite for every DOI the request's path names, as it reads
    the path; returns the batches it was asked for."""
    asked: list[str] = []

    def answer(request: httpx.Request) -> httpx.Response:
        batch = unquote(request.url.raw_path.decode("ascii").removeprefix("/ra/"))
        asked.append(batch)
        return httpx.Response(200, json=[{"DOI": d, "RA": "DataCite"} for d in batch.split(",")])

    httpx_mock.add_callback(answer, url=re.compile(r"https://doi\.org/ra/.*"))
    return asked


@pytest.mark.parametrize("dotted", ["10.5/../b", "10.5/./b", "10.5/b/..", "10.5/b/."])
async def test_a_doi_with_a_dot_segment_stays_out_of_the_agency_batch(
    httpx_mock: HTTPXMock, dotted: str
) -> None:
    """The batch is a URL path, and httpx removes its ``.`` and ``..`` segments: with
    ``10.5/a,10.5/../b`` doi.org was asked for ``10.5/b`` alone, so the DataCite
    dataset ``10.5/a`` lost its ``datacite:`` label with no reason given. A DOI with a
    dot segment cannot be batched, like one with a comma: it stays a bare DOI."""
    httpx_mock.add_response(
        url=_URL, json={"result": [_rec("dataset", "10.5/a"), _rec("dataset", dotted)]}
    )
    asked = _ra_datacite_for_whatever_is_asked(httpx_mock)
    async with httpx.AsyncClient() as client:
        links, error = await scholix.links_for(client, "10.5061/dryad.x")
    # Positive control: the neighbour is asked for, and labelled, as it is.
    assert [lnk.target_id for lnk in links] == ["datacite:10.5/a", dotted]
    assert asked == ["10.5/a"]
    assert error is None
