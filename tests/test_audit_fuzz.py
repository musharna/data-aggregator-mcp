"""Fuzz audit of the parsers and decoders that read external input.

Each test drives one decoder with generated input (Hypothesis, derandomized, no example
database) or with a pinned hostile input, and holds it to the package's own contract: an
answer of the documented shape, or one of the package's own refusals
(``DataAggregatorError`` and its leaves), never a bare ``ValueError``, ``OSError`` or
``csv.Error`` from whatever library the input reached. Every test pairs its negative
assertion with a positive control on the legitimate path.

Upstream answers are served by ``httpx.MockTransport``, except one check that serves raw
response bytes from a loopback socket, so the header decoding is the real h11 parser's.
No live network.

The tests marked ``xfail(strict=True, raises=...)`` reproduce bugs found by this audit;
``raises`` names the exception the bug raises, so a test that fails for any other reason
(its positive control, say) is reported as a failure, not as the expected one. Each turns
into an unexpected pass, and so a red run, when its bug is fixed.
"""

from __future__ import annotations

import asyncio
import codecs
import contextlib
import csv
import io
import json
import math
import socket
import string
import tarfile
import threading
import zipfile
from collections import Counter
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import UTC, datetime, timedelta
from email.utils import format_datetime
from pathlib import Path
from typing import Any
from unittest import mock

import httpx
import pytest
from defusedxml.common import DefusedXmlException
from hypothesis import HealthCheck, example, given, settings
from hypothesis import strategies as st

from data_aggregator_mcp import (
    _http,
    _ratelimit,
    _relevance,
    archive,
    biostudies,
    datacite,
    dataone,
    egress,
    ena,
    fetch,
    huggingface,
    llm,
    massive,
    models,
    omics,
    openml,
    pubmed,
    query_understanding,
    sourceio,
    tabular,
    taxonomy,
    uniprot,
    zenodo,
)
from data_aggregator_mcp.errors import (
    DataAggregatorError,
    FetchTooLargeError,
    NotFoundError,
    UpstreamUnavailableError,
    ValidationError,
)
from data_aggregator_mcp.models import DataResource

_FUZZ = settings(
    max_examples=150,
    derandomize=True,
    database=None,
    deadline=None,
    suppress_health_check=[HealthCheck.function_scoped_fixture, HealthCheck.too_slow],
)
# A digit to str.isdigit() that int() refuses: the superscripts (and circled digits) are
# Unicode category No, not Nd. "²⁰²⁰" is what a year in superscript reads as.
_SUPERSCRIPT_YEAR = "²⁰²⁰-01-02"


async def _no_sleep(*_a: object, **_k: object) -> None:
    return None


def _run_search(module: Any, body: Any, query: str = "coral reef", **headers: str) -> Any:
    """``module.search`` against an upstream answering every request 200 with ``body``."""
    raw = json.dumps(body).encode()

    def answer(_r: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200, content=raw, headers={"content-type": "application/json", **headers}
        )

    async def go() -> Any:
        async with httpx.AsyncClient(transport=httpx.MockTransport(answer)) as client:
            return await module.search(client, query, size=10)

    _ratelimit.reset()
    with mock.patch.object(_http.asyncio, "sleep", _no_sleep):
        return asyncio.run(go())


# --- years read from upstream dates ------------------------------------------------------


@_FUZZ
@given(st.from_regex(r"[0-9]{4}[\s\S]{0,12}", fullmatch=True))
def test_year_from_reads_the_leading_ascii_year(value: str) -> None:
    assert models.year_from(value) == int(value[:4])
    assert models.year_from(None, "", value) == int(value[:4])  # the first that has one
    assert omics._year_from(value) == int(value[:4])


@_FUZZ
@given(st.text(max_size=12).filter(lambda v: not v[:4].isdigit()))
def test_a_date_without_a_leading_year_reads_as_none(value: str) -> None:
    assert models.year_from(value) is None
    assert omics._year_from(value) is None
    assert models.year_from(value, "2021-05-06") == 2021  # control: the next value is read


@pytest.mark.xfail(
    strict=True,
    raises=ValueError,
    reason="models.year_from tests str.isdigit() and then int(): a superscript year raises",
)
def test_year_from_reads_a_superscript_year_as_none() -> None:
    assert models.year_from("2020-01-02") == 2020  # control
    assert models.year_from(_SUPERSCRIPT_YEAR) is None


@pytest.mark.xfail(
    strict=True,
    raises=ValueError,
    reason="omics._year_from tests str.isdigit() and then int(): a superscript year raises",
)
def test_ncbi_year_reads_a_superscript_year_as_none() -> None:
    doc = {"uid": "1", "title": "t", "sortpubdate": "2020/01/01 00:00"}
    assert pubmed._normalize_pubmed(doc).year == 2020  # control
    assert pubmed._normalize_pubmed({**doc, "sortpubdate": "²⁰²⁰/01/01 00:00"}).year is None


@_FUZZ
@given(st.integers(0, 9999) | st.from_regex(r"[0-9]{1,6}", fullmatch=True))
def test_datacite_year_reads_an_int_or_ascii_digits(value: int | str) -> None:
    assert datacite._year(value) == int(value)
    assert datacite._year(None) is None and datacite._year("20x0") is None


@pytest.mark.xfail(
    strict=True,
    raises=ValueError,
    reason="datacite._year tests str.isdigit() and then int(): publicationYear '²⁰²³' raises",
)
def test_datacite_year_reads_a_superscript_year_as_none() -> None:
    assert datacite._year("2023") == 2023  # control
    assert datacite._year("²⁰²³") is None


def _datacite_page(year: object) -> dict:
    item = {
        "id": "10.1/x",
        "type": "dois",
        "attributes": {
            "doi": "10.1/x",
            "titles": [{"title": "coral reef"}],
            "publicationYear": year,
            "types": {"resourceTypeGeneral": "Dataset"},
        },
    }
    return {"data": [item], "meta": {"total": 1}}


def _zenodo_page(date: str) -> dict:
    rec = {"id": 1, "metadata": {"title": "coral reef", "publication_date": date}}
    return {"hits": {"hits": [rec], "total": 1}}


def _biostudies_page(date: str) -> dict:
    hit = {"accession": "S-BSST1", "title": "coral reef", "release_date": date}
    return {"hits": [hit], "totalHits": 1}


def _hf_page(date: str) -> list:
    return [{"id": "owner/name", "createdAt": date}]


def _massive_page(total: str, date: str = "2015-04-01 11:50:09.0") -> dict:
    row = {"dataset": "MSV000079091", "title": "coral reef study", "create_time": date}
    return {"total_rows": total, "row_data": [row]}


# Per source: (a page whose date (or count) is ASCII, the same page in superscript digits,
# the id and year the ASCII page reads as).
_SEARCH_YEARS = {
    "zenodo": (zenodo, _zenodo_page("2022-06-01"), _zenodo_page("²⁰²²-06-01"), "zenodo:1", 2022),
    "datacite": (datacite, _datacite_page("2023"), _datacite_page("²⁰²³"), "datacite:10.1/x", 2023),
    "biostudies": (
        biostudies,
        _biostudies_page("2021-01-02"),
        _biostudies_page("²⁰²¹-01-02"),
        "biostudies:S-BSST1",
        2021,
    ),
    "huggingface": (
        huggingface,
        _hf_page("2022-06-09"),
        _hf_page("²⁰²²-06-09"),
        "hf:owner/name",
        2022,
    ),
    "massive-total": (
        massive,
        _massive_page("1"),
        _massive_page("²"),
        "massive:MSV000079091",
        2015,
    ),
    "massive-create-time": (
        massive,
        _massive_page("1"),
        _massive_page("1", "²⁰¹⁵-04-01 11:50:09.0"),
        "massive:MSV000079091",
        2015,
    ),
}


@pytest.mark.parametrize("case", list(_SEARCH_YEARS), ids=list(_SEARCH_YEARS))
@pytest.mark.xfail(
    strict=True,
    raises=ValueError,
    reason="a search page whose date or count is in superscript digits raises a bare "
    "ValueError out of search, so the source's whole page is reported failed",
)
def test_a_superscript_year_or_count_does_not_sink_a_search_page(case: str) -> None:
    module, good, bad, rid, year = _SEARCH_YEARS[case]
    total, recs = _run_search(module, good)
    assert (total, [(r.id, r.year) for r in recs]) == (1, [(rid, year)])  # control
    total, recs = _run_search(module, bad)
    assert [r.id for r in recs] == [rid]


@pytest.mark.xfail(
    strict=True,
    raises=ValueError,
    reason="biostudies._normalize_study tests str.isdigit() on ReleaseDate, then int()",
)
def test_a_biostudies_study_with_a_superscript_release_date_resolves() -> None:
    body = {"accno": "S-BSST1", "attributes": [{"name": "ReleaseDate", "value": "2021-01-02"}]}
    rec = biostudies._normalize_study(body)
    assert (rec.id, rec.year) == ("biostudies:S-BSST1", 2021)  # control
    body["attributes"][0]["value"] = "²⁰²¹-01-02"
    assert biostudies._normalize_study(body).year is None


# --- UniProt's hit count header, over a real socket ----------------------------------------


@contextmanager
def _raw_http_server(response: bytes) -> Iterator[int]:
    """A loopback server that answers every connection with ``response`` verbatim."""
    sock = socket.socket()
    sock.bind(("127.0.0.1", 0))
    sock.listen(8)
    stop = threading.Event()

    def serve() -> None:
        while not stop.is_set():
            try:
                conn, _ = sock.accept()
            except OSError:
                return
            with conn:
                buf = b""
                while b"\r\n\r\n" not in buf:
                    chunk = conn.recv(65536)
                    if not chunk:
                        break
                    buf += chunk
                conn.sendall(response)

    thread = threading.Thread(target=serve, daemon=True)
    thread.start()
    try:
        yield sock.getsockname()[1]
    finally:
        stop.set()
        sock.close()
        thread.join(timeout=5)


class _ToLoopback(httpx.AsyncBaseTransport):
    """Send every request to ``127.0.0.1:port`` over a real HTTP/1.1 connection."""

    def __init__(self, port: int) -> None:
        self._port = port
        self._inner = httpx.AsyncHTTPTransport()

    async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
        request.url = request.url.copy_with(scheme="http", host="127.0.0.1", port=self._port)
        return await self._inner.handle_async_request(request)

    async def aclose(self) -> None:
        await self._inner.aclose()


def _uniprot_search_over_socket(total_header: bytes) -> tuple[int, list[str]]:
    body = json.dumps({"results": [{"primaryAccession": "P01308"}]}).encode()
    response = (
        b"HTTP/1.1 200 OK\r\nContent-Type: application/json\r\nX-Total-Results: "
        + total_header
        + b"\r\nContent-Length: "
        + str(len(body)).encode()
        + b"\r\nConnection: close\r\n\r\n"
        + body
    )
    with _raw_http_server(response) as port:

        async def go() -> tuple[int, list[DataResource]]:
            async with httpx.AsyncClient(transport=_ToLoopback(port)) as client:
                return await uniprot.search(client, "insulin", size=10)

        total, recs = asyncio.run(go())
    return total, [r.id for r in recs]


@pytest.mark.xfail(
    strict=True,
    raises=ValueError,
    reason="uniprot.search tests str.isdigit() on X-Total-Results, then int(): b'\\xb2' raises",
)
def test_uniprot_reads_a_non_ascii_hit_count_header_as_absent() -> None:
    """h11 passes obs-text header bytes through (it refuses the same byte in a
    Content-Length), and httpx decodes them as Latin-1: 0xB2 arrives as '²'."""
    assert _uniprot_search_over_socket(b"1887") == (1887, ["uniprot:P01308"])  # control
    assert _uniprot_search_over_socket(b"\xb2") == (1, ["uniprot:P01308"])


# --- the HTTP layer's own decoders -------------------------------------------------------

_NOW = datetime(2026, 1, 2, 3, 4, 5, tzinfo=UTC)


@_FUZZ
@given(st.text(max_size=40))
@example(value="nan")
@example(value="1e5")
@example(value="Mon, 01 Jan 99999 00:00:00 GMT")
@example(value="Sun, 06 Nov 1994 08:49:37 +9999")
def test_retry_after_is_a_finite_non_negative_delay_or_none(value: str) -> None:
    delay = _http._retry_after(value, _NOW)
    assert delay is None or (math.isfinite(delay) and delay >= 0), (value, delay)
    assert _http._retry_after("120", _NOW) == 120.0  # control


@_FUZZ
@given(st.integers(0, 10**9), st.sampled_from(["", " ", "\t"]))
def test_retry_after_reads_delay_seconds_exactly(seconds: int, pad: str) -> None:
    assert _http._retry_after(f"{pad}{seconds}{pad}", _NOW) == float(seconds)
    assert _http._retry_after(f"-{seconds}", _NOW) is None


@_FUZZ
@given(st.datetimes(min_value=datetime(1970, 1, 1), max_value=datetime(9999, 1, 1)))
def test_retry_after_reads_an_http_date_as_the_seconds_until_it(when: datetime) -> None:
    when = when.replace(microsecond=0, tzinfo=UTC)
    header = format_datetime(when, usegmt=True)
    assert _http._retry_after(header, _NOW) == max(0.0, (when - _NOW).total_seconds())
    later = format_datetime(_NOW + timedelta(seconds=30), usegmt=True)
    assert _http._retry_after(later, _NOW) == 30.0  # control


_JSON = st.recursive(
    st.none() | st.booleans() | st.integers() | st.floats(allow_nan=False) | st.text(max_size=8),
    lambda inner: (
        st.lists(inner, max_size=3) | st.dictionaries(st.text(max_size=4), inner, max_size=3)
    ),
    max_leaves=12,
)


@_FUZZ
@given(st.binary(max_size=40) | _JSON.map(lambda v: json.dumps(v).encode()))
def test_a_json_body_is_its_value_or_a_parse_error(raw: bytes) -> None:
    """``_json_parser(dict)`` on any 200 body: the object, or an error ``_retrying``
    retries and then reports (``_PARSE_ERRORS``), never another exception."""
    parse = _http._json_parser(dict, None)
    resp = httpx.Response(200, content=raw, headers={"content-type": "application/json"})
    try:
        body = parse(resp)
    except _http._PARSE_ERRORS:
        try:
            value = json.loads(raw)
        except ValueError:
            return
        assert not isinstance(value, dict), raw  # a JSON object is never refused
        return
    assert body == json.loads(raw)
    assert isinstance(body, dict)
    ok = httpx.Response(200, content=b'{"a": [1]}')
    assert parse(ok) == {"a": [1]}  # control


@_FUZZ
@given(st.text(alphabet=st.characters(max_codepoint=255), max_size=12))
@example(latin="café")
def test_a_latin1_body_is_read_in_the_charset_it_declares(latin: str) -> None:
    """MassIVE's servlets send ISO-8859-1 under that label. The documented rule: bytes
    that are UTF-8 are read as UTF-8 (a servlet's default label on a UTF-8 body), any
    other bytes in the charset declared."""
    raw = json.dumps({"t": latin}, ensure_ascii=False).encode("iso-8859-1")
    resp = httpx.Response(
        200, content=raw, headers={"content-type": "application/json; charset=ISO-8859-1"}
    )
    try:
        want = json.loads(raw.decode("utf-8"))
    except UnicodeDecodeError:
        want = {"t": latin}
    assert _http._json_parser(dict, None)(resp) == want
    cafe = httpx.Response(200, content=b'{"t": "caf\xe9"}', headers=resp.headers)
    assert _http._json_parser(dict, None)(cafe) == {"t": "café"}  # control


_BILLION_LAUGHS = (
    '<?xml version="1.0"?><!DOCTYPE lolz [<!ENTITY lol "lol">'
    '<!ENTITY lol2 "&lol;&lol;&lol;&lol;&lol;&lol;&lol;&lol;&lol;&lol;">]><lolz>&lol2;</lolz>'
)


@_FUZZ
@given(
    st.text(max_size=30)
    | st.lists(
        st.sampled_from(["<a>", "</a>", "<b/>", "x", "&amp;", "&lt;", "<!--c-->"]), max_size=8
    ).map("".join)
)
@example(text=_BILLION_LAUGHS)
def test_an_xml_body_is_accepted_or_a_parse_error(text: str) -> None:
    """``request_xml``'s validator on any body: the response, or an error ``_retrying``
    catches (a DTD is ``DefusedXmlException``, a ``ValueError``)."""
    resp = httpx.Response(200, text=text)
    with contextlib.suppress(_http._PARSE_ERRORS):
        assert _http._validate_xml(resp) is resp
    good = httpx.Response(200, text="<r><a>1</a></r>")
    assert _http._validate_xml(good) is good  # control


def test_request_xml_reports_an_entity_payload_as_an_outage() -> None:
    def run(body: str) -> Any:
        async def go() -> Any:
            transport = httpx.MockTransport(lambda _r: httpx.Response(200, text=body))
            async with httpx.AsyncClient(transport=transport) as client:
                return await _http.request_xml(
                    client, "GET", "https://x.test/", service="X", max_retries=2
                )

        _ratelimit.reset()
        with mock.patch.object(_http.asyncio, "sleep", _no_sleep):
            return asyncio.run(go())

    assert run("<r>ok</r>").text == "<r>ok</r>"  # control
    with pytest.raises(UpstreamUnavailableError, match=r"X returned an unparseable 200 body"):
        run(_BILLION_LAUGHS)
    assert issubclass(DefusedXmlException, ValueError)  # what lets _PARSE_ERRORS catch it


# --- XML readers -------------------------------------------------------------------------


@_FUZZ
@given(st.text(max_size=40))
@example(xml_text=_BILLION_LAUGHS)
@example(xml_text="<a><url>  </url></a>")
def test_dataone_first_url_is_a_url_or_none(xml_text: str) -> None:
    out = dataone._first_url(xml_text)
    assert out is None or (isinstance(out, str) and out == out.strip())
    located = "<o xmlns='http://ns.dataone.org/service/types/v1'><url> https://mn/a </url></o>"
    assert dataone._first_url(located) == "https://mn/a"  # control


@_FUZZ
@given(
    st.lists(
        st.tuples(
            st.integers(1, 10**7),
            st.text(alphabet=string.ascii_letters + " ", min_size=1, max_size=8).filter(str.strip),
            st.booleans(),
        ),
        max_size=4,
    )
)
def test_a_taxa_set_reads_each_taxon_exactly(taxa: list[tuple[int, str, bool]]) -> None:
    xml = (
        "<TaxaSet>"
        + "".join(
            f"<Taxon><TaxId>{tid}</TaxId><ScientificName>{name}</ScientificName>"
            f"<Lineage>cellular organisms; {'Viridiplantae' if plant else 'Metazoa'}; x</Lineage>"
            "</Taxon>"
            for tid, name, plant in taxa
        )
        + "</TaxaSet>"
    )
    got = [(t.taxid, t.canonical_name, t.is_plant) for t in taxonomy._parse_taxa(xml)]
    assert got == taxa


@pytest.mark.parametrize("taxid", ["²", "9606x", "", "①"])
def test_a_non_numeric_taxid_is_an_upstream_failure(taxid: str) -> None:
    good = "<TaxaSet><Taxon><TaxId>9606</TaxId><ScientificName>H</ScientificName></Taxon></TaxaSet>"
    assert taxonomy._parse_taxon(good).taxid == 9606  # control
    bad = good.replace("9606", taxid)
    with pytest.raises(
        UpstreamUnavailableError, match=r"^\[UpstreamUnavailableError\] NCBI taxonomy"
    ):
        taxonomy._parse_taxa(bad)


# --- record URLs and checksums -------------------------------------------------------------


@_FUZZ
@given(st.text(max_size=30) | st.text(alphabet="htps:/[]0123456789a.@%-", max_size=30))
@example(url="http://[::1")
@example(url="http://h:99999/")
@example(url="http://h:-1/")
def test_a_record_url_parses_or_is_refused_by_name(url: str) -> None:
    try:
        parts = egress.split_url(url, what="file a.csv")
    except ValidationError as err:
        assert str(err).startswith("[ValidationError] file a.csv: malformed URL ("), err
        assert url in str(err)
    else:
        assert parts.port is None or 0 <= parts.port <= 65535
    ok = egress.split_url("https://Example.org:8443/a?b", what="x")
    assert (ok.scheme, ok.hostname, ok.port, ok.path) == ("https", "example.org", 8443, "/a")


@_FUZZ
@given(st.text(alphabet=string.printable.replace(":", ""), max_size=10), st.text(max_size=20))
def test_a_checksum_splits_at_its_first_colon_case_folded(algo: str, digest: str) -> None:
    assert fetch._split_checksum(f"{algo}:{digest}") == (
        algo.strip().lower(),
        digest.strip().lower(),
    )


@_FUZZ
@given(st.none() | st.text(max_size=20))
@example(checksum="MD5:AA")
@example(checksum=" SHA-256 :x")
def test_a_hasher_is_known_or_none(checksum: str | None) -> None:
    h = fetch._hasher(checksum)
    assert h is None or hasattr(h, "update")
    assert fetch._hasher("MD5:ABC").name == "md5"  # control: either case
    assert fetch._hasher("SHA-256:ab").name == "sha256"
    assert fetch._hasher("md5") is None and fetch._hasher("crc32:1") is None


# --- model output read as JSON -------------------------------------------------------------


@_FUZZ
@given(_JSON | st.text(max_size=20) | st.integers())
def test_llm_content_is_an_object_or_none(value: Any) -> None:
    content = json.dumps(value) if not isinstance(value, str) else value
    out = llm._parse_object(content)
    try:
        parsed = json.loads(content)
    except ValueError:
        parsed = None
    assert out == (parsed if isinstance(parsed, dict) else None)
    assert llm._parse_object(123) is None  # not text
    assert llm._parse_object('{"organism": "Apis"}') == {"organism": "Apis"}  # control


def test_llm_content_nested_past_the_stack_is_none() -> None:
    assert llm._parse_object("[" * 200_000) is None
    assert llm._parse_object('{"a": ' * 50 + "1" + "}" * 50) is not None  # control


@_FUZZ
@given(
    _JSON
    | st.just(float("inf"))
    | st.just(float("nan"))
    | st.from_regex(r" ?-?[0-9]{1,6} ?", fullmatch=True)
)
def test_rewrite_fields_coerce_or_drop(value: Any) -> None:
    n = query_understanding._clean_int(value)
    f = query_understanding._clean_float(value)
    assert n is None or type(n) is int
    assert f is None or (type(f) is float and 0.0 <= f <= 1.0)
    if isinstance(value, bool):
        assert (n, f) == (None, None)
    elif isinstance(value, int):
        assert n == value
    elif (
        isinstance(value, str)
        and value.strip().lstrip("-").isascii()
        and value.strip().lstrip("-").isdecimal()
    ):
        assert n == int(value)
    assert query_understanding._clean_int(" 2019 ") == 2019  # control
    assert query_understanding._clean_float("0.5") == 0.5


# --- the query text ----------------------------------------------------------------------

_QUERY = st.text(max_size=30) | st.text(alphabet='ab ()":;*\\ORANDNOT-', max_size=16)


@_FUZZ
@given(_QUERY)
def test_query_rewriters_are_total(query: str) -> None:
    _relevance.query_terms(query)
    _relevance.query_phrase(query)
    _relevance.with_plurals(query)
    _relevance.drop_stray_marks(query, ":;")
    _relevance.title_clause(query, "title")
    _relevance.any_word(query)
    escaped = _relevance.escape_stray_colons(query)
    assert _relevance.escape_stray_colons(escaped) == escaped  # idempotent
    assert _relevance.escape_stray_colons("BEEHIVE: bees") == "BEEHIVE\\: bees"  # control


@_FUZZ
@given(st.text(alphabet='ab ()"', max_size=20))
def test_a_balanced_query_has_no_mark_left_to_drop(query: str) -> None:
    """Without a backslash: the output is balanced, its marks are those of the query less
    the ones dropped, and a balanced query is kept as written."""
    out, dropped = _relevance.balance_query(query)
    assert _balanced(out), (query, out)
    assert _relevance.balance_query(out) == (out, [])
    marks = Counter(c for c in query if c in '"()')
    assert Counter(c for c in out if c in '"()') == marks - Counter(dropped)
    if not dropped:
        assert out == query
    assert _relevance.balance_query('a "b c" (d)') == ('a "b c" (d)', [])  # control
    assert _relevance.balance_query('a (b "c') == ("a b c", ["(", '"'])


def _balanced(query: str) -> bool:
    """An even count of quotes, and outside them every ")" closing an open "("."""
    depth, quoted = 0, False
    for c in query:
        if c == '"':
            quoted = not quoted
        elif not quoted and c in "()":
            depth += 1 if c == "(" else -1
            if depth < 0:
                return False
    return depth == 0 and not quoted


@pytest.mark.xfail(
    strict=True,
    raises=AssertionError,
    reason="balance_query drops a mark after a backslash, so the backslash then escapes "
    "the next quote and the query it returns holds an unmatched quote",
)
def test_balance_query_never_hands_back_an_unmatched_quote() -> None:
    assert _relevance.balance_query('x("y"') == ('x"y"', ["("])  # control
    out, dropped = _relevance.balance_query('x\\("y"')
    assert dropped == ["("]
    assert _relevance.balance_query(out) == (out, [])  # out is 'x\\"y"': one open quote


# --- delimited text read by operate's schema and preview -----------------------------------

_CELL = st.text(alphabet=string.ascii_letters + string.digits + " ._", min_size=1, max_size=6)


@_FUZZ
@given(
    st.integers(1, 4).flatmap(
        lambda w: st.lists(st.lists(_CELL, min_size=w, max_size=w), min_size=1, max_size=4)
    ),
    st.sampled_from(["\n", "\r\n"]),
    st.sampled_from(["f.csv", "f.tsv"]),
)
def test_schema_and_preview_read_a_delimited_file_exactly(
    tmp_path: Path, rows: list[list[str]], newline: str, name: str
) -> None:
    sep = "\t" if name.endswith(".tsv") else ","
    path = tmp_path / name
    path.write_bytes(newline.join(sep.join(r) for r in rows).encode() + newline.encode())
    header, body = rows[0], rows[1:]
    if len(set(header)) < len(header):
        return  # DictReader keeps the last of a repeated column name
    schema = asyncio.run(tabular.schema(str(path), name))
    assert [c["name"] for c in schema["columns"]] == header
    preview = asyncio.run(tabular.preview(str(path), name, n=10))
    assert preview["rows"] == [dict(zip(header, r, strict=True)) for r in body]


@pytest.mark.parametrize("op", ["schema", "preview"])
@pytest.mark.xfail(
    strict=True,
    raises=csv.Error,
    reason="tabular reads the sniffed text through io.StringIO without newline='', so a "
    "CSV with CR line endings raises csv.Error",
)
def test_a_csv_with_cr_line_endings_is_read(tmp_path: Path, op: str) -> None:
    def read(data: bytes) -> dict:
        path = tmp_path / "f.csv"
        path.write_bytes(data)
        if op == "schema":
            return asyncio.run(tabular.schema(str(path), "f.csv"))
        return asyncio.run(tabular.preview(str(path), "f.csv", n=5))

    cols = [{"name": "a", "type": "string"}, {"name": "b", "type": "string"}]
    assert read(b"a,b\r\n1,2\r\n")["columns"] == cols  # control: CRLF
    assert read(b"a,b\r1,2\r")["columns"] == cols


# --- UTF-16 sources transcoded for DuckDB --------------------------------------------------


@_FUZZ
@given(st.text(max_size=40), st.sampled_from(["le", "be"]))
def test_a_utf16_source_is_copied_as_the_same_text(tmp_path: Path, text: str, order: str) -> None:
    bom, codec = (
        (codecs.BOM_UTF16_LE, "utf-16-le") if order == "le" else (codecs.BOM_UTF16_BE, "utf-16-be")
    )
    path = tmp_path / "s.csv"
    path.write_bytes(bom + text.encode(codec))
    with sourceio.utf8_copy(str(path)) as copy:
        assert copy != str(path)
        assert Path(copy).read_bytes() == text.encode("utf-8")
    path.write_bytes(b"a,b\n")
    with sourceio.utf8_copy(str(path)) as copy:
        assert copy == str(path)  # control: UTF-8 is read in place


@pytest.mark.parametrize(
    "raw",
    [codecs.BOM_UTF16_LE + "a,b\n".encode("utf-16-le")[:-1], codecs.BOM_UTF16_LE + b"\x00\xd8"],
    ids=["odd-byte-count", "lone-surrogate"],
)
@pytest.mark.xfail(
    strict=True,
    raises=UnicodeDecodeError,
    reason="sourceio.utf8_copy transcodes UTF-16 strictly, so a truncated or malformed "
    "UTF-16 source raises a bare UnicodeDecodeError out of operate head/sql/peek",
)
def test_a_malformed_utf16_source_is_refused_as_the_sources(tmp_path: Path, raw: bytes) -> None:
    path = tmp_path / "s.csv"
    path.write_bytes(codecs.BOM_UTF16_LE + "a,b\n".encode("utf-16-le"))
    with sourceio.utf8_copy(str(path)) as copy:
        assert Path(copy).read_text("utf-8") == "a,b\n"  # control
    path.write_bytes(raw)
    with pytest.raises(DataAggregatorError), sourceio.utf8_copy(str(path)):
        pass


# --- archives fetch extracts ---------------------------------------------------------------


def _zip(path: Path, members: dict[str, bytes]) -> Path:
    with zipfile.ZipFile(path, "w") as zf:
        for name, data in members.items():
            zf.writestr(name, data)
    return path


def _tar(path: Path, members: dict[str, bytes]) -> Path:
    with tarfile.open(path, "w") as tf:
        for name, data in members.items():
            info = tarfile.TarInfo(name)
            info.size = len(data)
            tf.addfile(info, io.BytesIO(data))
    return path


def _extracted(dest: Path) -> dict[str, bytes]:
    return {p.relative_to(dest).as_posix(): p.read_bytes() for p in dest.rglob("*") if p.is_file()}


def _extracted_names(paths: list[Path]) -> list[str]:
    return [p.name for p in paths]


# Directory names and file names from disjoint sets, so no member is another's directory.
_MEMBERS = st.dictionaries(
    st.tuples(
        st.sampled_from(["", "d0/", "d1/", "d0/e/"]), st.sampled_from(["f0", "f1.csv", "g"])
    ).map("".join),
    st.binary(max_size=20),
    max_size=5,
)


@_FUZZ
@given(_MEMBERS, st.sampled_from(["a.zip", "a.tar"]))
def test_an_archive_extracts_exactly_its_members(
    tmp_path_factory: Any, members: dict[str, bytes], name: str
) -> None:
    tmp = tmp_path_factory.mktemp("arc")
    path = (_zip if name.endswith(".zip") else _tar)(tmp / name, members)
    written = archive.extract_archive(path, tmp / "out", max_bytes=10_000)
    root = (tmp / "out").resolve()
    assert sorted(p.relative_to(root).as_posix() for p in written) == sorted(members)
    assert _extracted(tmp / "out") == members


@_FUZZ
@given(
    st.binary(max_size=200), st.sampled_from(["a.zip", "a.tar", "a.tar.gz", "a.tgz", "a.tar.xz"])
)
def test_archive_garbage_is_refused_as_the_archives(
    tmp_path_factory: Any, raw: bytes, name: str
) -> None:
    tmp = tmp_path_factory.mktemp("arc")
    path = tmp / name
    path.write_bytes(raw)
    try:
        written = archive.extract_archive(path, tmp / "out", max_bytes=10_000)
    except UpstreamUnavailableError as err:
        assert f"{name} could not be read as an archive" in str(err)
        assert _extracted(tmp / "out") == {}
    else:
        assert written == []  # an empty archive (an all-zero tar block, say)
    good = _zip(tmp / "good.zip", {"x.txt": b"1"})
    assert _extracted_names(archive.extract_archive(good, tmp / "ok", max_bytes=10)) == ["x.txt"]


@pytest.mark.parametrize(
    "member", ["../x", "a/../../x", "/etc/x"], ids=["dotdot", "nested", "abs"]
)  # a NUL in a PAX path: tests/test_archive.py
def test_an_escaping_member_is_refused_and_nothing_stays(tmp_path: Path, member: str) -> None:
    path = _tar(tmp_path / "a.tar", {"ok.txt": b"1", member: b"2"})
    with pytest.raises(
        UpstreamUnavailableError, match=r"^\[UpstreamUnavailableError\] archive member "
    ):
        archive.extract_archive(path, tmp_path / "out", max_bytes=100)
    assert _extracted(tmp_path / "out") == {}
    good = _tar(tmp_path / "b.tar", {"ok.txt": b"1"})
    assert _extracted_names(archive.extract_archive(good, tmp_path / "ok", max_bytes=10)) == [
        "ok.txt"
    ]


def test_an_archive_past_its_budget_is_refused_and_nothing_stays(tmp_path: Path) -> None:
    path = _zip(tmp_path / "a.zip", {"a": b"x" * 60, "b": b"y" * 60})
    with pytest.raises(FetchTooLargeError, match=r"extracted size exceeds max_bytes=100 for a.zip"):
        archive.extract_archive(path, tmp_path / "out", max_bytes=100)
    assert _extracted(tmp_path / "out") == {}
    assert len(archive.extract_archive(path, tmp_path / "ok", max_bytes=120)) == 2  # control


@pytest.mark.parametrize(
    "members",
    [["a", "a/b"], ["a/b", "a"], ["x" * 300]],
    ids=["file-then-dir", "dir-then-file", "name-too-long"],
)
@pytest.mark.parametrize("kind", ["a.zip", "a.tar"])
@pytest.mark.xfail(
    strict=True,
    raises=OSError,
    reason="archive.extract_archive writes members outside its _reading guard, so a member "
    "that cannot be written (a file where a directory must go, a name too long) raises a "
    "bare OSError naming a local path instead of refusing the archive",
)
def test_an_unwritable_member_is_refused_as_the_archives(
    tmp_path: Path, members: list[str], kind: str
) -> None:
    make = _zip if kind == "a.zip" else _tar
    ok = make(tmp_path / f"ok-{kind}", {"a": b"1", "b/c": b"2"})
    archive.extract_archive(ok, tmp_path / "ok", max_bytes=10)
    assert _extracted(tmp_path / "ok") == {"a": b"1", "b/c": b"2"}  # control
    path = make(tmp_path / kind, dict.fromkeys(members, b"1"))
    with pytest.raises(UpstreamUnavailableError):
        archive.extract_archive(path, tmp_path / "out", max_bytes=100)
    assert _extracted(tmp_path / "out") == {}


# --- digit runs past int()'s limit ---------------------------------------------------------


@pytest.mark.xfail(
    strict=True,
    raises=ValueError,
    reason="ena._columns accepts any run of digits as fastq_bytes; int() of over 4300 "
    "digits raises out of _entries_from_record",
)
def test_an_ena_size_past_ints_digit_limit_is_an_envelope_error() -> None:
    rec = {
        "run_accession": "SRR1",
        "fastq_ftp": "ftp.sra.ebi.ac.uk/vol1/a.fastq.gz",
        "fastq_bytes": "12",
        "fastq_md5": "0" * 32,
    }
    assert [f.size for f in ena._entries_from_record(rec)] == [12]  # control
    with pytest.raises(_http.UpstreamEnvelopeError):
        ena._entries_from_record({**rec, "fastq_bytes": "9" * 4301})


@pytest.mark.xfail(
    strict=True,
    raises=ValueError,
    reason="openml.resolve's id pattern takes any run of digits, then int() of over 4300 "
    "digits raises instead of NotFoundError",
)
def test_an_openml_id_past_ints_digit_limit_is_not_found() -> None:
    def resolve(rid: str) -> Any:
        async def go() -> Any:
            transport = httpx.MockTransport(lambda _r: httpx.Response(404, json={}))
            async with httpx.AsyncClient(transport=transport) as client:
                return await openml.resolve(client, rid)

        _ratelimit.reset()
        with mock.patch.object(_http.asyncio, "sleep", _no_sleep):
            return asyncio.run(go())

    with pytest.raises(NotFoundError):  # control: an ordinary id the upstream lacks
        resolve("openml:61")
    with pytest.raises(NotFoundError):
        resolve("openml:" + "1" * 4301)


# --- source pages beyond the ones test_fuzz_properties drives ------------------------------


_TEXTS = ["coral reef", "2020-01-02", "2021", "10.1/x", "owner/name", "CC-BY-4.0", "x:y", "é"]
_LEAF = (
    st.none()
    | st.booleans()
    | st.integers(-2, 3)
    | st.sampled_from(_TEXTS)
    | st.text(alphabet=string.ascii_letters + string.digits + " -:/.", max_size=6)
)

_PAGE_KEYS = {
    zenodo: ["hits", "total", "id", "metadata", "title", "publication_date", "creators", "name",
             "doi", "license", "access_right", "resource_type", "type", "files", "key", "size",
             "links", "self", "checksum", "keywords", "description", "related_identifiers",
             "relation", "identifier", "version", "updated", "conceptrecid", "stats"],
    datacite: ["data", "meta", "total", "id", "type", "attributes", "doi", "titles", "title",
               "creators", "name", "publicationYear", "types", "resourceTypeGeneral", "rightsList",
               "rights", "rightsIdentifier", "rightsUri", "url", "publisher", "subjects", "subject",
               "descriptions", "description", "relatedIdentifiers", "relatedIdentifier",
               "relationType", "relationships", "client", "updated", "version"],
    huggingface: ["id", "author", "createdAt", "lastModified", "tags", "gated", "private",
                  "downloads", "likes", "description", "siblings", "rfilename", "cardData"],
}  # fmt: skip
_PAGE_ROW = {
    zenodo: lambda rows: st.fixed_dictionaries(
        {"hits": st.fixed_dictionaries({"hits": rows, "total": st.integers(0, 5)})}
    ),
    datacite: lambda rows: st.fixed_dictionaries(
        {"data": rows, "meta": st.fixed_dictionaries({"total": st.integers(0, 5)})}
    ),
    huggingface: lambda rows: rows,
}
_PAGE_NAMED = {zenodo: ("id", 1), datacite: ("id", "10.1/x"), huggingface: ("id", "owner/name")}
_PAGE_PREFIX = {zenodo: "zenodo:", datacite: "datacite:", huggingface: "hf:"}


def _page_case(module: Any) -> st.SearchStrategy[tuple[Any, Any]]:
    keys = _PAGE_KEYS[module]
    values = st.recursive(
        _LEAF,
        lambda inner: (
            st.lists(inner, max_size=3) | st.dictionaries(st.sampled_from(keys), inner, max_size=6)
        ),
        max_leaves=20,
    )
    key, value = _PAGE_NAMED[module]
    row = st.fixed_dictionaries(
        {key: st.just(value)}, optional={k: values for k in keys if k != key}
    )
    return st.tuples(
        st.just(module), _PAGE_ROW[module](st.lists(row | values, max_size=3)) | values
    )


@_FUZZ
@given(st.one_of([_page_case(m) for m in _PAGE_KEYS]))
def test_a_search_page_of_zenodo_datacite_or_hf_is_records_or_an_outage(
    case: tuple[Any, Any],
) -> None:
    """Any 200 body of a Zenodo, DataCite or Hugging Face search (ASCII text; the
    superscript dates above are pinned on their own): ``(int, records of the source)``,
    or the retried-then-named ``UpstreamUnavailableError``."""
    module, body = case
    try:
        total, recs = _run_search(module, body)
    except UpstreamUnavailableError as err:
        assert "returned an unparseable 200 body" in str(err), err
        return
    assert type(total) is int
    assert len(recs) <= 10
    for r in recs:
        assert isinstance(r, DataResource) and r.id.startswith(_PAGE_PREFIX[module]), r
    assert _run_search(module, _SEARCH_YEARS_GOOD[module])[0] == 1  # control


_SEARCH_YEARS_GOOD = {
    zenodo: _zenodo_page("2022-06-01"),
    datacite: _datacite_page(2023),
    huggingface: _hf_page("2022-06-09"),
}
