"""What uniprot sends and reports, pinned (#88 burn-down of `uniprot`).

The existing tests checked that a field was present and that a request reached the
host; 97 mutants survived: a name fallback, the landing link, the inactive-entry
message, and every parameter, header and timeout of both requests could change
unseen. Each test here drives the adapter against a server that records the request.
"""

from __future__ import annotations

import httpx
import pytest

from data_aggregator_mcp import _http, uniprot
from data_aggregator_mcp.errors import NotFoundError, UpstreamUnavailableError

_ENTRY = {
    "primaryAccession": "P01308",
    "uniProtkbId": "INS_HUMAN",
    "entryType": "UniProtKB reviewed (Swiss-Prot)",
    "proteinDescription": {"recommendedName": {"fullName": {"value": "Insulin"}}},
    "organism": {"scientificName": "Homo sapiens", "taxonId": 9606},
    "entryAudit": {"lastAnnotationUpdateDate": "2026-06-10"},
}


@pytest.fixture(autouse=True)
def no_sleep(monkeypatch: pytest.MonkeyPatch) -> None:
    async def _no_sleep(*_a: object) -> None:
        return None

    monkeypatch.setattr(_http.asyncio, "sleep", _no_sleep)


class _Server:
    def __init__(self, response: httpx.Response) -> None:
        self.response = response
        self.requests: list[httpx.Request] = []

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        return self.response

    def client(self) -> httpx.AsyncClient:
        return httpx.AsyncClient(transport=httpx.MockTransport(self))


@pytest.mark.parametrize(
    ("entry", "title"),
    [
        ({"proteinDescription": {"submissionNames": [{"fullName": {}}]}}, "X_ARATH"),
        ({"uniProtkbId": None}, "Q9XYZ1"),
    ],
)
def test_the_title_falls_back_to_the_entry_name_then_the_accession(entry, title):
    base = {"primaryAccession": "Q9XYZ1", "uniProtkbId": "X_ARATH"}
    assert uniprot._normalize({**base, **entry}).title == title
    assert uniprot._protein_name({}) == ""


def test_normalize_keeps_the_update_date_and_links_the_landing_page():
    r = uniprot._normalize(_ENTRY)
    assert r.last_updated == "2026-06-10"
    assert [(link.rel, link.target_id) for link in r.links] == [
        ("landing_page", "https://www.uniprot.org/uniprotkb/P01308/entry")
    ]
    assert r.subjects == ["Homo sapiens", "Swiss-Prot"]


@pytest.mark.parametrize("entry_type", [None, "", "UniProtKB unknown"])
def test_an_entry_type_naming_no_curation_adds_no_subject(entry_type):
    """Positive control: the Swiss-Prot entry above gets its curation subject."""
    r = uniprot._normalize({**_ENTRY, "entryType": entry_type})
    assert r.subjects == ["Homo sapiens"]


@pytest.mark.parametrize(
    ("reason", "message"),
    [
        ({}, "UniProtKB entry P1 is inactive (unknown reason)"),
        (
            {"inactiveReasonType": "DELETED", "deletedReason": "Deleted from sequence source"},
            "UniProtKB entry P1 is inactive (DELETED): Deleted from sequence source",
        ),
        (
            {"inactiveReasonType": "MERGED", "mergeDemergeTo": ["P2", "P3"]},
            "UniProtKB entry P1 is inactive (MERGED); now uniprot:P2, uniprot:P3",
        ),
    ],
)
def test_the_inactive_message_names_the_reason_and_where_the_entry_went(reason, message):
    assert uniprot._inactive_message("P1", reason) == message


async def test_search_sends_the_query_as_json_capped_at_25_rows():
    server = _Server(
        httpx.Response(200, json={"results": [_ENTRY]}, headers={"x-total-results": "7"})
    )
    async with server.client() as c:
        assert (await uniprot.search(c, "insulin", size=100))[0] == 7
    (sent,) = server.requests
    assert sent.method == "GET"
    assert str(sent.url).startswith("https://rest.uniprot.org/uniprotkb/search?")
    assert dict(sent.url.params) == {
        "query": "(insulin OR insulins)",
        "format": "json",
        "size": "25",
    }
    assert sent.headers["Accept"] == "application/json"
    assert sent.extensions["timeout"]["read"] == 30.0


async def test_resolve_sends_the_canonical_accession_as_json():
    server = _Server(httpx.Response(200, json=_ENTRY))
    async with server.client() as c:
        r = await uniprot.resolve(c, "uniprot: p01308 ")
    (sent,) = server.requests
    assert str(sent.url) == "https://rest.uniprot.org/uniprotkb/P01308?format=json"
    assert sent.headers["Accept"] == "application/json"
    assert sent.extensions["timeout"]["read"] == 30.0
    assert [(f.name, f.url, f.mime, f.source) for f in r.files] == [
        (
            "P01308.fasta",
            "https://rest.uniprot.org/uniprotkb/P01308.fasta",
            "text/x-fasta",
            "uniprot",
        )
    ]


@pytest.mark.parametrize(
    ("call", "message"),
    [
        (
            uniprot.search,
            "[UpstreamUnavailableError] UniProt search exhausted 2 retries (last HTTP 503)",
        ),
        (
            uniprot.resolve,
            "[UpstreamUnavailableError] UniProt resolve exhausted 2 retries (last HTTP 503)",
        ),
    ],
)
async def test_an_outage_is_retried_twice_and_named(call, message):
    server = _Server(httpx.Response(503))
    async with server.client() as c:
        with pytest.raises(UpstreamUnavailableError) as err:
            await call(c, "uniprot:P01308")
    assert str(err.value) == message
    assert len(server.requests) == uniprot.MAX_RETRIES


async def test_resolve_names_the_entry_it_could_not_find():
    """A malformed id fails before the network; a 404 and an inactive stub name the
    canonical accession."""
    async with _Server(httpx.Response(404)).client() as c:
        with pytest.raises(NotFoundError) as err:
            await uniprot.resolve(c, "uniprot:p99999")
        assert str(err.value) == "[NotFoundError] UniProtKB has no entry P99999"
        with pytest.raises(NotFoundError) as err:
            await uniprot.resolve(c, "uniprot:P0/1")
        assert str(err.value) == "[NotFoundError] malformed UniProt id 'uniprot:P0/1'"
    stub = {"entryType": "Inactive", "inactiveReason": {"inactiveReasonType": "DELETED"}}
    async with _Server(httpx.Response(200, json=stub)).client() as c:
        with pytest.raises(NotFoundError) as err:
            await uniprot.resolve(c, "uniprot:q12345")
    assert str(err.value) == "[NotFoundError] UniProtKB entry Q12345 is inactive (DELETED)"


@pytest.mark.parametrize(
    ("call", "body"),
    [
        (uniprot.search, {"results": [{}]}),
        (uniprot.search, {"results": [1]}),
        (uniprot.search, {"results": [{**_ENTRY, "organism": "Homo sapiens"}]}),
        (uniprot.search, {"results": [{**_ENTRY, "genes": [{"geneName": {"value": 7}}]}]}),
        (uniprot.search, {}),
        (uniprot.resolve, {}),
        (uniprot.resolve, {**_ENTRY, "proteinDescription": "Insulin"}),
        (uniprot.resolve, {"entryType": "Inactive", "inactiveReason": "DELETED"}),
        (
            uniprot.resolve,
            {"entryType": "Inactive", "primaryAccession": "P01308", "inactiveReason": "DELETED"},
        ),
    ],
    ids=[
        "search-no-accession-KeyError",
        "search-row-not-an-object-TypeError",
        "search-organism-a-string-AttributeError",
        "search-gene-name-not-text-pydantic",
        "search-no-result-list-read-as-no-hits",
        "resolve-no-accession-KeyError",
        "resolve-description-a-string-AttributeError",
        "resolve-inactive-reason-a-string-AttributeError",
        "resolve-inactive-with-accession-reason-a-string-AttributeError",
    ],
)
async def test_a_body_that_is_not_an_entry_is_retried_then_an_outage(call, body):
    """A 200 whose entry lacks its accession, or holds a field at a type ``_normalize`` does
    not read, is a malformed answer: retried, then an outage that names the service. Found
    by the property fuzz: each escaped as the bare error its id names, so a search reported
    ``uniprot: KeyError: 'primaryAccession'`` and a resolve over MCP answered only
    ``'primaryAccession'``; a page with no ``results`` list read as zero hits. Positive
    control: the same request answered with a well-formed entry succeeds."""
    service = "UniProt search" if call is uniprot.search else "UniProt resolve"
    server = _Server(httpx.Response(200, json=body))
    async with server.client() as c:
        with pytest.raises(UpstreamUnavailableError) as err:
            await call(c, "uniprot:P01308")
    assert str(err.value).startswith(
        f"[UpstreamUnavailableError] {service} returned an unparseable 200 body after 2 tries: "
        "UpstreamEnvelopeError("
    )
    assert len(server.requests) == uniprot.MAX_RETRIES
    good = {"results": [_ENTRY]} if call is uniprot.search else _ENTRY
    async with _Server(httpx.Response(200, json=good)).client() as c:
        out = await call(c, "uniprot:P01308")
    rec = out[1][0] if call is uniprot.search else out
    assert (rec.id, rec.title) == ("uniprot:P01308", "Insulin")


@pytest.mark.parametrize(
    ("header", "total"),
    [
        ([(b"x-total-results", b"1887")], 1887),  # positive control: the corpus count
        ([], 1),  # absent: the page length
        ([(b"x-total-results", b"")], 1),
        ([(b"x-total-results", b"1,887")], 1),
        # Latin-1 superscripts are digits to str.isdigit but not to int(): the header
        # check passed and int() raised a bare ValueError out of search.
        ([(b"x-total-results", "²".encode())], 1),
        ([(b"x-total-results", b"\xb2")], 1),
        ([(b"x-total-results", "1²".encode())], 1),
    ],
    ids=["count", "absent", "empty", "comma", "utf8-superscript", "latin1-superscript", "mixed"],
)
async def test_a_hit_count_int_cannot_read_falls_back_to_the_page_length(header, total):
    server = _Server(httpx.Response(200, json={"results": [_ENTRY]}, headers=header))
    async with server.client() as c:
        got, recs = await uniprot.search(c, "insulin")
    assert (got, [r.id for r in recs]) == (total, ["uniprot:P01308"])


_TREMBL = {
    "primaryAccession": "A0A123",
    "entryType": "UniProtKB unreviewed (TrEMBL)",
    "proteinDescription": {"submissionNames": [{"fullName": {"value": "Uncharacterized"}}]},
}


async def test_a_row_that_is_not_an_entry_is_dropped_not_the_page(caplog):
    """One malformed row in a page of 25 made the whole page an outage, retried, and every
    good row was lost with it. The row is dropped and logged; the rest of the page is
    answered on the first try. Positive control: a page none of whose rows is an entry is
    still retried, then an outage (``test_a_body_that_is_not_an_entry_...`` above)."""
    rows = [_ENTRY, {}, 1, {**_ENTRY, "organism": "Homo sapiens"}, _TREMBL, None]
    server = _Server(httpx.Response(200, json={"results": rows}, headers={"x-total-results": "40"}))
    with caplog.at_level("WARNING", logger="data_aggregator_mcp.uniprot"):
        async with server.client() as c:
            total, recs = await uniprot.search(c, "insulin")
    assert (total, [r.id for r in recs]) == (40, ["uniprot:P01308", "uniprot:A0A123"])
    assert [r.title for r in recs] == ["Insulin", "Uncharacterized"]
    assert len(server.requests) == 1  # answered, not retried
    (warning,) = [r for r in caplog.records if r.name == "data_aggregator_mcp.uniprot"]
    assert warning.getMessage().startswith("UniProt search dropped 4 of 6 rows that are not ")
    all_bad = _Server(httpx.Response(200, json={"results": [{}, None]}))
    async with all_bad.client() as c:
        with pytest.raises(UpstreamUnavailableError, match="unparseable 200 body"):
            await uniprot.search(c, "insulin")
    assert len(all_bad.requests) == uniprot.MAX_RETRIES


@pytest.mark.parametrize(
    ("targets", "now"),
    [
        (["P2", "P3"], "; now uniprot:P2, uniprot:P3"),  # positive control
        ([None, "P2"], "; now uniprot:P2"),  # was "uniprot:None, uniprot:P2"
        (["", "P2", ""], "; now uniprot:P2"),  # was "uniprot:, uniprot:P2, uniprot:"
        (["P2", "P3", "P2"], "; now uniprot:P2, uniprot:P3"),
        ([None, ""], ""),  # was "; now uniprot:None, uniprot:"
    ],
)
async def test_the_inactive_message_names_only_real_targets_once(targets, now):
    """``_is_inactive_stub`` admits a null target (``_text``), and the message printed it
    as ``uniprot:None``: an id that names no entry, offered as where the entry went."""
    stub = {
        "entryType": "Inactive",
        "inactiveReason": {"inactiveReasonType": "MERGED", "mergeDemergeTo": targets},
    }
    async with _Server(httpx.Response(200, json=stub)).client() as c:
        with pytest.raises(NotFoundError) as err:
            await uniprot.resolve(c, "uniprot:P1")
    assert str(err.value) == f"[NotFoundError] UniProtKB entry P1 is inactive (MERGED){now}"
