"""What render sends to doi.org, what it logs, and the CSL-JSON it builds without a DOI."""

from __future__ import annotations

import asyncio
import json
import logging

import httpx
import pytest

from data_aggregator_mcp import citation
from data_aggregator_mcp.models import Creator, DataResource

_DOI = "10.1038/x"


def _rec(**update) -> DataResource:
    base = DataResource(id="pubmed:1", source="literature", kind="publication", title="T", doi=_DOI)
    return base.model_copy(update=update)


def _answering(sent: list[httpx.Request], response: httpx.Response) -> httpx.AsyncClient:
    def handler(req: httpx.Request) -> httpx.Response:
        sent.append(req)
        return response

    return httpx.AsyncClient(transport=httpx.MockTransport(handler))


@pytest.mark.parametrize(
    ("fmt", "accept"),
    [
        ("bibtex", "application/x-bibtex"),
        ("ris", "application/x-research-info-systems"),
        ("csl-json", "application/vnd.citationstyles.csl+json"),
        ("apa", "text/x-bibliography; style=apa"),
        (" Vancouver ", "text/x-bibliography; style=vancouver"),
    ],
)
async def test_one_get_to_doi_org_asks_for_the_format(fmt, accept) -> None:
    sent: list[httpx.Request] = []
    answer = httpx.Response(200, headers={"Content-Type": accept.partition(";")[0]}, text="c")
    async with _answering(sent, answer) as client:
        assert await citation.render(client, _rec(), fmt) == ("c", None)
    [req] = sent
    assert req.method == "GET"
    assert str(req.url) == "https://doi.org/10.1038/x"
    assert req.headers["Accept"] == accept


async def test_a_blank_format_asks_nothing() -> None:
    sent: list[httpx.Request] = []
    answer = httpx.Response(200, headers={"Content-Type": "application/x-bibtex"}, text="c")
    async with _answering(sent, answer) as client:
        assert await citation.render(client, _rec(), " ") == (None, "cite names no format")
        assert sent == []
        # Positive control: a format asks.
        assert await citation.render(client, _rec(), "bibtex") == ("c", None)
    assert len(sent) == 1


async def test_a_format_that_needs_a_doi_says_so(caplog) -> None:
    caplog.set_level(logging.WARNING, logger="data_aggregator_mcp.citation")
    sent: list[httpx.Request] = []
    async with _answering(sent, httpx.Response(500)) as client:
        assert await citation.render(client, _rec(doi=None), "RIS") == (
            None,
            "format 'ris' needs a DOI; pubmed:1 has none",
        )
    assert sent == []
    assert [r.getMessage() for r in caplog.records] == [
        "citation: format 'ris' needs a DOI; pubmed:1 has none"
    ]


async def test_a_malformed_doi_is_refused_by_name(caplog) -> None:
    caplog.set_level(logging.WARNING, logger="data_aggregator_mcp.citation")
    sent: list[httpx.Request] = []
    async with _answering(sent, httpx.Response(500)) as client:
        assert (await citation.render(client, _rec(doi="10.1/a\x00b"), "bibtex"))[0] is None
    assert sent == []
    assert [r.getMessage() for r in caplog.records] == [
        "citation: DOI of pubmed:1 is malformed: '10.1/a\\x00b'"
    ]


async def test_a_failed_request_names_the_service_and_the_record(caplog) -> None:
    caplog.set_level(logging.WARNING, logger="data_aggregator_mcp.citation")
    sent: list[httpx.Request] = []
    async with _answering(sent, httpx.Response(404, text="DOI not found")) as client:
        assert (await citation.render(client, _rec(), "bibtex"))[0] is None
    assert len(sent) == 1
    assert [r.getMessage() for r in caplog.records] == [
        "citation render failed for pubmed:1 (bibtex): "
        "NotFoundError('DOI content negotiation → HTTP 404: DOI not found')"
    ]


_BIBTEX = {"Content-Type": "application/x-bibtex"}


@pytest.mark.parametrize(
    ("record", "fmt", "answer", "why"),
    [
        (_rec(), " ", None, "cite names no format"),
        (_rec(doi=None), "ris", None, "format 'ris' needs a DOI; pubmed:1 has none"),
        (_rec(doi="10.1/a\x00b"), "bibtex", None, "DOI of pubmed:1 is malformed: '10.1/a\\x00b'"),
        (
            _rec(),
            "bibtex",
            httpx.Response(200, headers={"Content-Type": "text/html"}, text="<html>"),
            "doi.org has no 'bibtex' citation of 10.1038/x (pubmed:1); it answered 'text/html'",
        ),
        (
            _rec(),
            "bibtex",
            httpx.Response(200, headers=_BIBTEX, text=" \n"),
            "doi.org answered an empty 'bibtex' citation of 10.1038/x (pubmed:1)",
        ),
        (
            _rec(),
            "bibtex",
            httpx.Response(404, text="DOI not found"),
            "citation render failed for pubmed:1 (bibtex): NotFoundError: [NotFoundError] "
            "DOI content negotiation → HTTP 404: DOI not found",
        ),
    ],
)
async def test_a_citation_that_is_not_rendered_says_why(record, fmt, answer, why) -> None:
    """Every one of these came back as a bare None, the reason in the server log alone,
    so ``resolve(cite=...)`` showed ``citation: null`` for an outage exactly as for a
    format the DOI's agency does not serve. The reason now comes back beside it."""
    async with _answering([], answer or httpx.Response(500)) as client:
        assert await citation.render(client, record, fmt) == (None, why)
        # Positive control: the same client renders a citation it can, with no reason.
        ok = _rec(doi=None)
        assert await citation.render(client, ok, "csl-json") == (
            '{"id": "pubmed:1", "type": "article-journal", "title": "T"}',
            None,
        )


@pytest.mark.parametrize(
    ("kind", "csl_type"),
    [
        ("publication", "article-journal"),
        ("dataset", "dataset"),
        ("software", "software"),
        ("study", "dataset"),
        ("sequencing_run", "dataset"),
        ("other", "dataset"),
    ],
)
async def test_csl_json_without_a_doi_is_built_from_the_record(kind, csl_type) -> None:
    sent: list[httpx.Request] = []
    rec = _rec(doi=None, kind=kind, id="geo:GSE1", title="My Study")
    async with _answering(sent, httpx.Response(500)) as client:
        bare, _ = await citation.render(client, rec, "csl-json")
        full, _ = await citation.render(
            client,
            rec.model_copy(update={"creators": [Creator(name="Doe, J"), Creator(name="Roe")]}),
            "csl-json",
        )
        dated, _ = await citation.render(client, rec.model_copy(update={"year": 2021}), "csl-json")
    assert sent == []
    head = {"id": "geo:GSE1", "type": csl_type, "title": "My Study"}
    assert json.loads(bare) == head
    assert json.loads(full) == {**head, "author": [{"literal": "Doe, J"}, {"literal": "Roe"}]}
    assert json.loads(dated) == {**head, "issued": {"date-parts": [[2021]]}}


class _Doi:
    """A real HTTP listener on 127.0.0.1 standing in for doi.org: it counts every TCP
    connection (a request httpx refuses to write still opens one) and answers each request
    it can read with a plain-text reference."""

    def __init__(self) -> None:
        self.connections = 0
        self.requests: list[bytes] = []

    async def handle(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        self.connections += 1
        head = await reader.readuntil(b"\r\n\r\n") if not reader.at_eof() else b""
        if head:
            self.requests.append(head)
            writer.write(
                b"HTTP/1.1 200 OK\r\nContent-Type: text/x-bibliography\r\n"
                b"Content-Length: 9\r\nConnection: close\r\n\r\nDoe, J. T"
            )
            await writer.drain()
        writer.close()


async def _closed(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
    writer.close()


@pytest.mark.parametrize(
    "fmt",
    [
        "apa\r\nX-Injected: 1",  # a header injection h11 refuses to write
        "apa\x00",
        "apa\x7f",  # DEL: h11 writes it, but RFC 9110 has no field value with one
        "apa\u2028x",  # a Unicode line separator
        "apa-\u00e9",  # not ASCII: no header value can carry it
    ],
)
async def test_a_malformed_format_is_refused_before_any_connection(
    fmt, monkeypatch, caplog
) -> None:
    """A style name goes into the Accept header as typed. One with CR, LF or NUL was handed
    to httpx, h11 refused to write it (``LocalProtocolError``, a transport error), ``_http``
    retried it twice with 1 s and 2 s of backoff and logged doi.org as unreachable: a typo
    in ``cite`` reported as an outage, after three connections. A non-ASCII one raised
    ``UnicodeEncodeError`` building the request. Refused by name like a malformed DOI.
    Positive control: a well-formed style, with the parameter doi.org reads after it, over
    the same real socket is asked for and read."""
    caplog.set_level(logging.WARNING, logger="data_aggregator_mcp.citation")
    doi = _Doi()
    server = await asyncio.start_server(doi.handle, "127.0.0.1", 0)
    port = server.sockets[0].getsockname()[1]
    monkeypatch.setattr(citation, "DOI_BASE", f"http://127.0.0.1:{port}")
    try:
        async with httpx.AsyncClient() as client:
            why = f"format {fmt.strip().lower()!r} is malformed; nothing was asked for pubmed:1"
            assert await citation.render(client, _rec(), fmt) == (None, why)
            assert doi.connections == 0
            assert [r.getMessage() for r in caplog.records] == [f"citation: {why}"]
            assert await citation.render(client, _rec(), "APA; locale=fr-FR") == ("Doe, J. T", None)
    finally:
        server.close()
        await server.wait_closed()
    [head] = doi.requests
    assert b"\r\nAccept: text/x-bibliography; style=apa; locale=fr-fr\r\n" in head
