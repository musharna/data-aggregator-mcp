from __future__ import annotations

import json
import os

import httpx
import pytest

from data_aggregator_mcp import citation
from data_aggregator_mcp.models import Creator, DataResource

LIVE = os.environ.get("DATA_AGGREGATOR_MCP_LIVE") == "1"
live_only = pytest.mark.skipif(not LIVE, reason="set DATA_AGGREGATOR_MCP_LIVE=1 to run")

_DOI_REC = DataResource(
    id="datacite:10.1038/x", source="datacite", kind="publication", title="T", doi="10.1038/x"
)
_NO_DOI = DataResource(
    id="geo:GSE1",
    source="omics",
    kind="dataset",
    title="My Study",
    creators=[Creator(name="Doe, Jane")],
    year=2021,
)


def test_accept_for_known_and_style() -> None:
    assert citation._accept_for("bibtex") == "application/x-bibtex"
    assert citation._accept_for("ris") == "application/x-research-info-systems"
    assert citation._accept_for("csl-json") == "application/vnd.citationstyles.csl+json"
    assert citation._accept_for("apa") == "text/x-bibliography; style=apa"


async def test_render_doi_content_negotiation(httpx_mock) -> None:
    httpx_mock.add_response(
        url="https://doi.org/10.1038/x",
        headers={"content-type": "application/x-bibtex"},
        text="  @article{x} ",
    )
    async with httpx.AsyncClient() as client:
        out = await citation.render(client, _DOI_REC, "bibtex")
    assert out == ("@article{x}", None)  # stripped


async def test_render_doi_failure_returns_none(httpx_mock) -> None:
    httpx_mock.add_response(url="https://doi.org/10.1038/x", status_code=404)
    async with httpx.AsyncClient() as client:
        out = await citation.render(client, _DOI_REC, "nonsense-style")
    assert out == (  # fail soft, no raise
        None,
        "citation render failed for datacite:10.1038/x (nonsense-style): NotFoundError: "
        "[NotFoundError] DOI content negotiation → HTTP 404: ",
    )


async def test_render_doi_transport_error_fails_soft(httpx_mock) -> None:
    for _ in range(3):  # request_with_retry retries transport errors max_retries times
        httpx_mock.add_exception(httpx.ConnectError("boom"), url="https://doi.org/10.1038/x")
    async with httpx.AsyncClient() as client:
        out, why = await citation.render(client, _DOI_REC, "bibtex")
    assert out is None  # transport error must not raise out of enrichment
    assert why == (
        "citation render failed for datacite:10.1038/x (bibtex): UpstreamUnavailableError: "
        "[UpstreamUnavailableError] DOI content negotiation unreachable after 3 tries: "
        "ConnectError('boom')"
    )


async def test_render_malformed_doi_fails_soft() -> None:
    # A non-printable char in an upstream-supplied DOI makes httpx raise InvalidURL at
    # request-build time. InvalidURL is NOT an httpx.HTTPError subclass, so a typed catch
    # would let it escape — the enrichment contract (spec §8) requires fail-soft regardless.
    bad = DataResource(
        id="datacite:bad", source="datacite", kind="publication", title="T", doi="10.1\x00bad/y"
    )
    async with httpx.AsyncClient() as client:
        out = await citation.render(client, bad, "bibtex")
    assert out == (None, "DOI of datacite:bad is malformed: '10.1\\x00bad/y'")


async def test_render_non_doi_csl_json_from_metadata() -> None:
    async with httpx.AsyncClient() as client:
        out, why = await citation.render(client, _NO_DOI, "csl-json")
    assert why is None
    obj = json.loads(out)
    assert obj["title"] == "My Study"
    assert obj["type"] == "dataset"
    assert obj["author"] == [{"literal": "Doe, Jane"}]
    assert obj["issued"] == {"date-parts": [[2021]]}


async def test_render_non_doi_non_csl_returns_none() -> None:
    async with httpx.AsyncClient() as client:
        out, why = await citation.render(client, _NO_DOI, "bibtex")
    assert out is None  # bibtex/ris/styles need a DOI
    assert why == f"format 'bibtex' needs a DOI; {_NO_DOI.id} has none"


@live_only
async def test_live_render_crossref_bibtex_and_csl() -> None:
    rec = DataResource(
        id="x", source="datacite", kind="publication", title="t", doi="10.1038/171737a0"
    )
    async with httpx.AsyncClient(follow_redirects=True, timeout=30) as client:
        bib, _ = await citation.render(client, rec, "bibtex")
        csl, _ = await citation.render(client, rec, "csl-json")
    assert bib and "@article" in bib.lower()
    assert json.loads(csl)["DOI"].lower() == "10.1038/171737a0"


async def test_render_percent_encodes_the_doi_path() -> None:
    """L25 (audit 2026-09-22): the DOI went into the URL raw. A SICI DOI's ``#`` starts a
    URL fragment, so content negotiation asked doi.org for a TRUNCATED DOI (everything
    after ``#`` never left the client) and ``<``/``>`` are not legal in a path. Encode the
    DOI (keeping ``/``). Positive control: a plain DOI's URL is unchanged."""
    sici = "10.1002/(SICI)1097-4636(199706)35:4<477::AID-JBM8>3.0.CO;2-#"
    seen: list[httpx.URL] = []

    def handler(req: httpx.Request) -> httpx.Response:
        seen.append(req.url)
        return httpx.Response(
            200, headers={"content-type": "application/x-bibtex"}, text="@article{x}"
        )

    rec = _DOI_REC.model_copy(update={"doi": sici})
    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        assert await citation.render(client, rec, "bibtex") == ("@article{x}", None)
        assert await citation.render(client, _DOI_REC, "bibtex") == ("@article{x}", None)
    from urllib.parse import unquote

    assert seen[0].fragment == ""
    assert unquote(seen[0].raw_path.decode()) == "/" + sici  # the whole DOI reached doi.org
    assert str(seen[1]) == "https://doi.org/10.1038/x"
