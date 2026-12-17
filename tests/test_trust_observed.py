"""What trust.annotate sends to Crossref, which DOIs it checks, and what it logs."""

import logging

import httpx
import pytest

from data_aggregator_mcp import _http, trust
from data_aggregator_mcp.models import DataResource, Link, TrustSignals

_CLEAN = {"message": {"DOI": "10.1234/w"}}


@pytest.fixture(autouse=True)
def no_sleep(monkeypatch):
    async def _ns(*_a, **_k):
        return None

    monkeypatch.setattr(_http.asyncio, "sleep", _ns)


def _resource(doi=None, *, ident=None, links=()):
    r = DataResource(id="x:1", source="x", kind="dataset", title="t", doi=doi, links=list(links))
    if ident:
        r.identifiers["doi"] = ident
    return r


def _paper(target: str, rel: str = "described_in") -> Link:
    return Link(rel=rel, target_id=target)


async def _annotate(resource, answer=lambda doi: (200, _CLEAN)):
    """Annotate with Crossref answering ``answer(doi)``; return (signals, requests)."""
    from urllib.parse import unquote

    seen: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        status, body = answer(unquote(request.url.path.removeprefix("/works/")))
        return httpx.Response(status, json=body)

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as c:
        out, _ = await trust.annotate(c, resource)
    return out, seen


def _dois(seen: list[httpx.Request]) -> list[str]:
    from urllib.parse import unquote

    return [unquote(r.url.path.removeprefix("/works/")) for r in seen]


@pytest.mark.asyncio
async def test_the_request_is_a_plain_get_of_the_work():
    out, seen = await _annotate(_resource("10.1038/nature14539"))
    assert out.retracted is False
    (req,) = seen
    assert req.method == "GET"
    assert str(req.url) == "https://api.crossref.org/works/10.1038/nature14539"
    assert req.headers["User-Agent"] == (
        "data-aggregator-mcp (+https://github.com/musharna/data-aggregator-mcp)"
    )
    assert req.headers["Accept"] == "application/json"


@pytest.mark.asyncio
async def test_an_outage_is_tried_twice_and_logged_with_the_doi_and_the_error(caplog):
    caplog.set_level(logging.WARNING, logger="data_aggregator_mcp.trust")
    out, seen = await _annotate(_resource("10.1234/x"), lambda doi: (503, {}))
    assert (out.retracted, out.concern) == (None, None)
    assert len(seen) == 2
    assert [r.getMessage() for r in caplog.records] == [
        "trust annotate failed for 10.1234/x: UpstreamUnavailableError("
        "'Crossref retraction exhausted 2 retries (last HTTP 503)')"
    ]
    # positive control: an answered lookup logs nothing
    caplog.clear()
    out, _ = await _annotate(_resource("10.1234/x"))
    assert out.retracted is False and caplog.records == []


def _crossref(answer) -> httpx.AsyncClient:
    def handler(request: httpx.Request) -> httpx.Response:
        status, body = answer(request.url.path.removeprefix("/works/"))
        return httpx.Response(status, json=body)

    return httpx.AsyncClient(transport=httpx.MockTransport(handler))


_OUTAGE = (
    "UpstreamUnavailableError: [UpstreamUnavailableError] "
    "Crossref retraction exhausted 2 retries (last HTTP 503)"
)


@pytest.mark.asyncio
async def test_a_failed_lookup_is_told_apart_from_a_doi_crossref_does_not_register():
    """Both leave the verdict unknown, and the record said no more: a Crossref outage on
    the retraction check read exactly like "Crossref holds no such work", so a caller
    had no reason to check again. The failure now comes back beside the signals."""
    async with _crossref(lambda doi: (503, {})) as c:
        out = await trust.annotate(c, _resource("10.1234/x"))
    assert out == (TrustSignals(), f"Crossref lookup of 10.1234/x failed: {_OUTAGE}")

    # Each failed DOI is named, in the order checked; a found one adds nothing.
    record = _resource("10.1234/a", links=[_paper("10.1234/b"), _paper("10.1234/c")])
    answers = {"10.1234/a": (503, {}), "10.1234/b": (200, _CLEAN), "10.1234/c": (503, {})}
    async with _crossref(answers.__getitem__) as c:
        out = await trust.annotate(c, record)
    assert out == (
        TrustSignals(),
        f"Crossref lookup of 10.1234/a failed: {_OUTAGE}; "
        f"Crossref lookup of 10.1234/c failed: {_OUTAGE}",
    )

    # Positive controls: a DOI Crossref does not register (404) and a clean work are
    # answers, not failures, and carry no reason.
    async with _crossref(lambda doi: (404, {})) as c:
        assert await trust.annotate(c, _resource("10.1234/x")) == (TrustSignals(), None)
    async with _crossref(lambda doi: (200, _CLEAN)) as c:
        assert await trust.annotate(c, _resource("10.1234/x")) == (
            TrustSignals(retracted=False, concern=False),
            None,
        )


@pytest.mark.asyncio
async def test_a_paper_crossref_does_not_register_leaves_the_verdict_to_the_others():
    """A 404 is "not a Crossref work", not a failed lookup: a DataCite data DOI beside a
    clean paper is clean, while an outage on that DOI makes the verdict unknown."""
    record = _resource("10.5061/dryad.x", links=[_paper("10.1234/paper")])

    def answer(missing):
        return lambda doi: (missing, {}) if doi == "10.5061/dryad.x" else (200, _CLEAN)

    out, seen = await _annotate(record, answer(404))
    assert (out.retracted, out.concern, len(seen)) == (False, False, 2)
    out, _ = await _annotate(record, answer(503))
    assert (out.retracted, out.concern) == (None, None)


@pytest.mark.asyncio
async def test_a_retracted_record_keeps_a_concern_raised_on_another_doi():
    record = _resource("10.1234/own", links=[_paper("10.1234/paper")])
    retracted = {"message": {"DOI": "10.1234/own", "updated-by": [{"type": "retraction"}]}}
    concern = {
        "message": {"DOI": "10.1234/paper", "updated-by": [{"type": "expression_of_concern"}]}
    }

    def answer(paper):
        return lambda doi: (200, retracted) if doi == "10.1234/own" else paper

    out, _ = await _annotate(record, answer((200, concern)))
    assert (out.retracted, out.concern) == (True, True)
    out, _ = await _annotate(record, answer((200, _CLEAN)))
    assert (out.retracted, out.concern) == (True, False)
    out, _ = await _annotate(record, answer((503, {})))
    assert (out.retracted, out.concern) == (True, None)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "target",
    [
        "10.1234/Paper",
        "  10.1234/Paper ",
        "doi:10.1234/Paper",
        "DOI:10.1234/Paper",
        "https://doi.org/10.1234/Paper",
        "HTTPS://DOI.ORG/10.1234/Paper",
        "http://doi.org/10.1234/Paper",
        "https://dx.doi.org/10.1234/Paper",
    ],
)
async def test_a_described_in_paper_is_checked_in_every_doi_form(target):
    _, seen = await _annotate(_resource("10.1234/own", links=[_paper(target)]))
    assert _dois(seen) == ["10.1234/own", "10.1234/Paper"]


_RETRACTED_PAPER = {
    "message": {"DOI": "10.1234/paper", "updated-by": [{"type": "retraction", "DOI": "10.1/n"}]}
}


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "target",
    [
        "http://dx.doi.org/10.1234/paper",
        "HTTP://DX.DOI.ORG/10.1234/paper",
        "doi.org/10.1234/paper",
        "dx.doi.org/10.1234/paper",
        "https://www.doi.org/10.1234/paper",
        "info:doi/10.1234/paper",
        "doi: 10.1234/paper",
    ],
)
async def test_a_retracted_paper_in_any_resolver_spelling_is_retracted(target):
    """A described_in paper written ``http://dx.doi.org/…`` (or without a scheme, or as
    ``info:doi/``, or ``doi: `` with a space, as free-text BioStudies and NeuroVault
    fields carry it) was not read as a DOI, so it was never asked about: a record built
    on a retracted paper was reported ``retracted=False``, a false clean."""

    def answer(doi):
        return (200, _RETRACTED_PAPER) if doi == "10.1234/paper" else (200, _CLEAN)

    out, seen = await _annotate(_resource("10.1234/own", links=[_paper(target)]), answer)
    assert _dois(seen) == ["10.1234/own", "10.1234/paper"]
    assert (out.retracted, out.retraction_doi) == (True, "10.1/n")
    # positive control: the bare spelling of the same paper is read the same way
    out, seen = await _annotate(_resource("10.1234/own", links=[_paper("10.1234/paper")]), answer)
    assert (_dois(seen), out.retracted) == (["10.1234/own", "10.1234/paper"], True)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "own",
    [
        "https://doi.org/10.1234/Own",
        "http://dx.doi.org/10.1234/Own",
        "doi:10.1234/Own",
        "  10.1234/Own\n",
    ],
)
async def test_the_record_doi_is_asked_about_as_a_bare_doi(own):
    """The record's own DOI went to Crossref verbatim, so a source that spells it as a
    resolver URL, ``doi:`` or with whitespace asked Crossref about a string that is not
    the DOI, and the same paper linked bare was asked about a second time."""
    out, seen = await _annotate(_resource(own, links=[_paper("10.1234/own")]))
    assert _dois(seen) == ["10.1234/Own"]
    assert out.retracted is False
    # positive control: the bare DOI is asked about as it is
    _, seen = await _annotate(_resource("10.1234/Own"))
    assert _dois(seen) == ["10.1234/Own"]
    # a record DOI that is only a prefix or whitespace names no DOI: nothing is asked
    out, seen = await _annotate(_resource("https://doi.org/ "))
    assert (out.retracted, seen) == (None, [])


@pytest.mark.asyncio
async def test_only_a_described_in_doi_is_checked():
    links = [
        _paper("plant-genomics:taxid:4081"),
        _paper("10.1234/cites", rel="cites"),
        _paper("https://www.rcsb.org/structure/7MWH", rel="landing_page"),
        _paper("10.1234/paper"),
    ]
    _, seen = await _annotate(_resource("10.1234/own", links=links))
    assert _dois(seen) == ["10.1234/own", "10.1234/paper"]


@pytest.mark.asyncio
async def test_each_doi_is_checked_once_whatever_its_case():
    links = [_paper("10.1234/ABC"), _paper("https://doi.org/10.1234/abc"), _paper("10.1234/Other")]
    _, seen = await _annotate(_resource("10.1234/abc", links=links))
    assert _dois(seen) == ["10.1234/abc", "10.1234/Other"]


@pytest.mark.asyncio
async def test_the_record_doi_comes_before_the_identifiers_doi():
    _, seen = await _annotate(_resource("10.1234/doi", ident="10.1234/ident"))
    assert _dois(seen) == ["10.1234/doi"]
    _, seen = await _annotate(_resource(None, ident="10.1234/ident"))
    assert _dois(seen) == ["10.1234/ident"]
    # a record with no DOI anywhere asks nothing and is unknown
    out, seen = await _annotate(_resource(None, links=[_paper("not-a-doi")]))
    assert (out.retracted, seen) == (None, [])
