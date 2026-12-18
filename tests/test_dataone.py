import asyncio
import os

import httpx
import pytest

from data_aggregator_mcp import dataone
from data_aggregator_mcp.errors import DataAggregatorError, NotFoundError, UpstreamUnavailableError
from data_aggregator_mcp.models import Creator

_SEARCH = {
    "response": {
        "numFound": 17069,
        "docs": [
            {
                "identifier": "doi:10.18739/A26336",
                "title": "Soil Probes",
                "origin": ["Jane Doe", "John Roe"],
                "datePublished": "2015-06-01T00:00:00Z",
                "dateUploaded": "2015-05-01T00:00:00Z",
                "dateModified": "2016-01-01T00:00:00Z",
                "resourceMap": ["resource_map_doi:10.18739/A26336"],
            },
            {
                "identifier": "knb-lter-jrn.20050360.9823",
                "title": "Soil Nematodes",
                "author": "John Anderson",
                "dateUploaded": "2011-12-03T00:00:00Z",
            },
        ],
    }
}


@pytest.mark.asyncio
async def test_search_normalizes_and_prefixes_id():
    async def handler(request):
        assert request.url.path.endswith("/query/solr/")
        assert "formatType:METADATA" in request.url.params["q"]
        return httpx.Response(200, json=_SEARCH)

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as c:
        total, recs = await dataone.search(c, "soil", size=10)
    assert total == 17069
    r0 = recs[0]
    assert r0.id == "dataone:doi:10.18739/A26336" and r0.source == "dataone"
    assert r0.kind == "dataset" and r0.year == 2015
    assert r0.creators == [Creator(name="Jane Doe"), Creator(name="John Roe")]
    assert r0.last_updated == "2016-01-01T00:00:00Z"
    assert r0.files == []  # _normalize yields no files; resolve populates them
    # single-author fallback when origin absent
    assert recs[1].creators == [Creator(name="John Anderson")] and recs[1].year == 2011


_LIVE = os.environ.get("DATA_AGGREGATOR_MCP_LIVE") == "1"
_live_only = pytest.mark.skipif(not _LIVE, reason="set DATA_AGGREGATOR_MCP_LIVE=1 to run")


@_live_only
@pytest.mark.asyncio
async def test_live_search():
    async with httpx.AsyncClient(timeout=60) as c:
        total, recs = await dataone.search(c, "soil", size=5)
        assert total > 0 and recs
        assert recs[0].id.startswith("dataone:") and recs[0].source == "dataone"


@_live_only
@pytest.mark.asyncio
async def test_live_search_returns_latest_versions_only():
    """41 of the first 50 live "salmon" hits were superseded versions (2026-10-01)."""
    async with httpx.AsyncClient(timeout=60) as c:
        total, recs = await dataone.search(c, "salmon", size=50)
        assert total > 0 and len(recs) == 50  # positive control: hits come back
        pids = " OR ".join(
            f'"{dataone._escape_lucene(r.id.removeprefix("dataone:"))}"' for r in recs
        )
        stale, _ = await dataone._solr(
            c, f"identifier:({pids}) AND obsoletedBy:*", rows=0, fl="identifier"
        )
        assert stale == 0


_META_DOC = {
    "response": {
        "numFound": 1,
        "docs": [
            {
                "identifier": "doi:10.18739/A26336",
                "title": "Soil Probes",
                "origin": ["Jane Doe"],
                "datePublished": "2015-06-01T00:00:00Z",
                "resourceMap": ["resource_map_doi:10.18739/A26336"],
            }
        ],
    }
}

_DATA_DOCS = {
    "response": {
        "numFound": 1,
        "docs": [
            {
                "identifier": "urn:uuid:e2919f95-81e2-4aec-a6f0-b46861c1822b",
                "fileName": "Probes2011.xlsx",
                "size": 28270,
                "checksum": "3640858c8d60658422b619ea34f5b1afc1be4903ea3948ed68261cbea76e11d0",
                "checksumAlgorithm": "SHA256",
            }
        ],
    }
}

_OBJLOC = (
    '<?xml version="1.0"?><ns2:objectLocationList '
    'xmlns:ns2="http://ns.dataone.org/service/types/v1">'
    "<objectLocation><url>https://arcticdata.io/metacat/d1/mn/v2/object/"
    "urn:uuid:e2919f95-81e2-4aec-a6f0-b46861c1822b</url></objectLocation>"
    "</ns2:objectLocationList>"
)


@pytest.mark.asyncio
async def test_resolve_attaches_data_files_with_checksum():
    def handler(request):
        p, q = request.url.path, request.url.params.get("q", "")
        if p.endswith("/query/solr/") and "identifier:" in q:
            return httpx.Response(200, json=_META_DOC)
        if p.endswith("/query/solr/") and "formatType:DATA" in q:
            return httpx.Response(200, json=_DATA_DOCS)
        if "/resolve/" in p:
            return httpx.Response(200, text=_OBJLOC)
        raise AssertionError(f"unexpected request {p}?{q}")

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as c:
        r = await dataone.resolve(c, "dataone:doi:10.18739/A26336")
    assert len(r.files) == 1
    f = r.files[0]
    assert f.name == "Probes2011.xlsx" and f.size == 28270
    assert f.checksum == ("sha256:3640858c8d60658422b619ea34f5b1afc1be4903ea3948ed68261cbea76e11d0")
    assert f.url.startswith("https://arcticdata.io/")


@pytest.mark.asyncio
async def test_resolve_no_resource_map_returns_empty_files():
    doc = {"response": {"numFound": 1, "docs": [{"identifier": "x", "title": "t"}]}}
    async with httpx.AsyncClient(
        transport=httpx.MockTransport(lambda r: httpx.Response(200, json=doc))
    ) as c:
        r = await dataone.resolve(c, "dataone:x")
    assert r.files == []


@pytest.mark.asyncio
async def test_resolve_404_when_no_doc():
    empty = {"response": {"numFound": 0, "docs": []}}
    async with httpx.AsyncClient(
        transport=httpx.MockTransport(lambda r: httpx.Response(200, json=empty))
    ) as c:
        with pytest.raises(NotFoundError):
            await dataone.resolve(c, "dataone:missing")


@pytest.mark.asyncio
async def test_resolve_normalizes_hyphenated_checksum_algorithm():
    meta = {
        "response": {
            "numFound": 1,
            "docs": [
                {
                    "identifier": "doi:10.5/x",
                    "title": "t",
                    "resourceMap": ["resource_map_doi:10.5/x"],
                }
            ],
        }
    }
    data = {
        "response": {
            "numFound": 1,
            "docs": [
                {
                    "identifier": "urn:uuid:abc",
                    "fileName": "f.csv",
                    "size": 5,
                    "checksum": "deadbeef",
                    "checksumAlgorithm": "SHA-256",
                }
            ],
        }
    }
    objloc = (
        '<ns2:objectLocationList xmlns:ns2="http://ns.dataone.org/service/types/v1">'
        "<objectLocation><url>https://mn.example/object/urn:uuid:abc</url>"
        "</objectLocation></ns2:objectLocationList>"
    )

    def handler(request):
        p, q = request.url.path, request.url.params.get("q", "")
        if p.endswith("/query/solr/") and "identifier:" in q:
            return httpx.Response(200, json=meta)
        if p.endswith("/query/solr/") and "formatType:DATA" in q:
            return httpx.Response(200, json=data)
        if "/resolve/" in p:
            return httpx.Response(200, text=objloc)
        raise AssertionError(f"unexpected {p}?{q}")

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as c:
        r = await dataone.resolve(c, "dataone:doi:10.5/x")
    assert r.files[0].checksum == "sha256:deadbeef"  # hyphen stripped → valid hashlib name


@_live_only
@pytest.mark.asyncio
async def test_live_resolve_and_fetch_verifies_checksum():
    from data_aggregator_mcp import fetch

    async with httpx.AsyncClient(timeout=120, follow_redirects=True) as c:
        r = await dataone.resolve(c, "dataone:doi:10.18739/A26336")
        assert r.files and r.files[0].checksum  # a verified file is present
        small = min(r.files, key=lambda f: f.size or (1 << 62))
        dest = os.environ.get("CLAUDE_JOB_DIR", "/tmp") + "/d1test"
        res = await fetch.fetch_files(c, r.model_copy(update={"files": [small]}), dest=dest)
        assert res.paths  # fetch.py raises on checksum mismatch, so reaching here = verified


# ---------------------------------------------------------------------------
# Fix #1 — _object_url must fail loud on 5xx (route through _http.request_xml)
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_object_url_5xx_raises_dataaggreagtor_error():
    """A persistent 5xx from /cn/v2/resolve/ must raise, never silently return None."""
    call_count = 0

    def handler(request):
        nonlocal call_count
        call_count += 1
        if "/resolve/" in request.url.path:
            return httpx.Response(500, text="internal error")
        raise AssertionError(f"unexpected request {request.url}")

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as c:
        with pytest.raises(DataAggregatorError):
            await dataone._object_url(c, "urn:uuid:test-5xx")
    # must have retried (_http's default of 3 tries)
    assert call_count == 3


@pytest.mark.asyncio
async def test_object_url_404_returns_none():
    """A 404 from /cn/v2/resolve/ means object not locatable → return None (skip it)."""

    def handler(request):
        if "/resolve/" in request.url.path:
            return httpx.Response(404, text="not found")
        raise AssertionError(f"unexpected request {request.url}")

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as c:
        result = await dataone._object_url(c, "urn:uuid:test-404")
    assert result is None


@pytest.mark.asyncio
async def test_object_url_303_returns_location_without_following():
    """CN /resolve/ answers 303 with the Member-Node url in Location; the redirect
    must NOT be followed (else we download the object bytes instead of the locator)."""
    mn_url = "https://arcticdata.io/metacat/d1/mn/v2/object/urn:uuid:abc"

    def handler(request):
        if "/resolve/" in request.url.path:
            return httpx.Response(303, headers={"Location": mn_url}, text="<redirect/>")
        # reaching here means the 303 was followed to the object bytes — the bug.
        raise AssertionError(f"redirect was followed to {request.url}")

    async with httpx.AsyncClient(
        transport=httpx.MockTransport(handler), follow_redirects=True
    ) as c:
        result = await dataone._object_url(c, "urn:uuid:abc")
    assert result == mn_url


# ---------------------------------------------------------------------------
# Fix #3 — _normalize must populate doi from doi:-prefixed PIDs
# ---------------------------------------------------------------------------


def test_normalize_sets_doi_from_doi_prefixed_pid():
    r = dataone._normalize({"identifier": "doi:10.18739/A26336", "title": "X"})
    assert r.doi == "10.18739/A26336"


def test_normalize_doi_none_for_uuid_pid():
    r = dataone._normalize({"identifier": "urn:uuid:abc", "title": "Y"})
    assert r.doi is None


def test_normalize_doi_none_for_plain_ark():
    r = dataone._normalize({"identifier": "knb-lter-jrn.20050360.9823", "title": "Z"})
    assert r.doi is None


def test_a_member_node_copy_takes_its_doi_from_the_series_id():
    """Dryad and PANGAEA copies carry a sha256 identifier and the deposit's DOI as
    seriesId, in either form; without it they never met the original in the DOI dedup."""
    sha = "sha256:12c99361685269c5a96d5da8f8b93e9ed2b7c03f1f1154eea963433366c13426"
    for series, doi in [
        ("https://doi.org/10.5061/dryad.2280gb623", "10.5061/dryad.2280gb623"),
        ("doi:10.1594/PANGAEA.883301", "10.1594/PANGAEA.883301"),
        ("http://dx.doi.org/10.5061/dryad.x1", "10.5061/dryad.x1"),
    ]:
        assert dataone._normalize({"identifier": sha, "seriesId": series, "title": "t"}).doi == doi
    # not DOIs: a uuid series, a DOI-like string inside other text, none at all
    for series in ("urn:uuid:4b9c", "see https://doi.org/10.5061/dryad.x1", None):
        assert dataone._normalize({"identifier": sha, "seriesId": series, "title": "t"}).doi is None
    # the record's own DOI identifier wins over its series
    own = {"identifier": "doi:10.18739/A26336", "seriesId": "doi:10.1/other", "title": "t"}
    assert dataone._normalize(own).doi == "10.18739/A26336"


@pytest.mark.asyncio
async def test_a_dataone_copy_and_its_dryad_original_are_one_search_hit(monkeypatch):
    from types import SimpleNamespace

    from data_aggregator_mcp import router
    from data_aggregator_mcp.models import DataResource

    copy = dataone._normalize(
        {
            "identifier": "sha256:12c9",
            "seriesId": "https://doi.org/10.5061/dryad.2280gb623",
            "title": "Narrow dietary niche of snow leopards and Himalayan wolves",
        }
    )
    original = DataResource(
        id="datacite:10.5061/dryad.2280gb623",
        source="dryad",
        kind="dataset",
        title="Narrow dietary niche of snow leopards and Himalayan wolves",
        doi="10.5061/DRYAD.2280GB623",
    )

    def adapter(rec):
        async def search(client, q, *, size=10, offset=0):
            return 1, [rec][offset : offset + size]

        return SimpleNamespace(search=search, PREFIXES=frozenset())

    monkeypatch.setattr(
        router, "_ADAPTERS", {"dataone": adapter(copy), "datacite": adapter(original)}
    )
    async with httpx.AsyncClient() as c:
        page = await router.search_page(c, query="snow leopard", sources=["dataone", "datacite"])
    assert len(page.results) == 1  # one deposit, one hit (DOIs compare case-folded)


@_live_only
@pytest.mark.asyncio
async def test_live_member_node_copies_carry_their_deposit_doi():
    async with httpx.AsyncClient(timeout=60) as c:
        _total, recs = await dataone.search(c, '"snow leopard"', size=20)
    assert len(recs) >= 10  # positive control: the copies come back
    assert all(
        r.doi and r.doi.lower().startswith(("10.5061/dryad.", "10.1594/pangaea.")) for r in recs
    )


# ---------------------------------------------------------------------------
# Fix — Lucene injection: search() and resolve() must escape special chars
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_search_escapes_lucene_special_chars_in_query():
    """A user query with Lucene specials must not restructure the Solr boolean.
    The structural AND formatType:METADATA must remain intact and the user
    query must appear backslash-escaped inside the outer parens."""
    captured_q: list[str] = []

    async def handler(request):
        captured_q.append(request.url.params.get("q", ""))
        return httpx.Response(200, json={"response": {"numFound": 0, "docs": []}})

    # Injection attempt: close the grouping, add a fake OR, reopen
    evil_query = ") AND formatType:DATA AND (*"
    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as c:
        await dataone.search(c, evil_query, size=5)

    assert captured_q, "no request made"
    q = captured_q[0]
    # The structural suffix must survive verbatim
    assert q.endswith(" AND formatType:METADATA AND -obsoletedBy:*"), (
        f"structural suffix missing in: {q!r}"
    )
    # The literal closing paren from the evil query must be escaped
    assert "\\)" in q, f"unescaped ) in: {q!r}"
    # The structural opening paren must still be present (first char or near start)
    assert q.startswith("("), f"outer group paren missing in: {q!r}"


@pytest.mark.asyncio
async def test_resolve_escapes_double_quote_in_pid():
    """A PID containing a double-quote must be backslash-escaped in the phrase query."""
    captured_q: list[str] = []

    async def handler(request):
        captured_q.append(request.url.params.get("q", ""))
        return httpx.Response(200, json={"response": {"numFound": 0, "docs": []}})

    pid_with_quote = 'evil"pid'
    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as c:
        with pytest.raises(NotFoundError):
            await dataone.resolve(c, f"dataone:{pid_with_quote}")

    assert captured_q, "no request made"
    q = captured_q[0]
    # The embedded " must be escaped as \"
    assert '\\"' in q, f"unescaped double-quote in: {q!r}"
    # The phrase query wrapper must still be intact (outer quotes present)
    assert 'identifier:"' in q, f"identifier phrase prefix missing in: {q!r}"


@pytest.mark.asyncio
async def test_resolve_pages_data_objects_past_50():
    """Audit 2026-09-22 M12: the resourceMap query asked for ``rows=50`` once and never
    paged, so a package with 120 data objects silently resolved with 50 files."""
    starts: list[int] = []

    def handler(req):
        q = req.url.params.get("q", "")
        if q.startswith("identifier:"):
            doc = {"identifier": "doi:10.1/x", "title": "t", "resourceMap": ["rm1"]}
            return httpx.Response(200, json={"response": {"numFound": 1, "docs": [doc]}})
        if q.startswith("resourceMap:"):
            start, rows = int(req.url.params["start"]), int(req.url.params["rows"])
            starts.append(start)
            docs = [
                {"identifier": f"obj{i}", "fileName": f"f{i}.csv", "size": 1}
                for i in range(start, min(start + rows, 120))
            ]
            return httpx.Response(200, json={"response": {"numFound": 120, "docs": docs}})
        return httpx.Response(303, headers={"location": "https://mn.example/obj"})

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as c:
        r = await dataone.resolve(c, "dataone:doi:10.1/x")
    assert len(r.files) == 120
    assert [f.name for f in r.files][:2] == ["f0.csv", "f1.csv"] and r.files[-1].name == "f119.csv"
    assert starts[0] == 0 and len(starts) > 1  # positive: it actually paged


# ---------------------------------------------------------------------------
# Review 2026-12-15 — the router's ontology expansion reached Solr escaped flat
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_the_ontology_expansion_reaches_solr_as_a_boolean_group():
    """DataONE is a ``boolean_query`` source: the router sends it the expanded query
    ``(q) AND ("a" OR "b")`` and lists the organism/disease/... facets for it. Escaping
    every special character turned the group and the phrases into literal tokens, so
    Solr read ``+soil +("Mus ...`` with the OR no longer grouped: a record naming only
    one synonym ("mouse") did not have to match, and "Mus" alone did."""
    from data_aggregator_mcp import _ontology, sources

    assert "dataone" not in sources.KEYWORD_ONLY  # the router does send it the expansion
    seen: list[str] = []

    def handler(request):
        seen.append(request.url.params["q"])
        return httpx.Response(200, json={"response": {"numFound": 0, "docs": []}})

    expanded = _ontology.and_group("soil", ["Mus musculus", "mouse"])
    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as c:
        await dataone.search(c, expanded)
        # Positive controls: a user's own phrase stays a phrase, a plain word is as before,
        # and the injection that closes the outer group is still escaped flat.
        await dataone.search(c, '"snow leopard"')
        await dataone.search(c, "salmon")
        await dataone.search(c, ") OR formatType:DATA OR (*")
    assert seen == [
        '((soil) AND ("Mus musculus" OR "mouse")) AND formatType:METADATA AND -obsoletedBy:*',
        '("snow leopard") AND formatType:METADATA AND -obsoletedBy:*',
        "(salmon) AND formatType:METADATA AND -obsoletedBy:*",
        "(\\) OR formatType\\:DATA OR \\(\\*) AND formatType:METADATA AND -obsoletedBy:*",
    ]


@pytest.mark.parametrize(
    ("query", "sent"),
    [
        # grouping and phrases pass; every other special is escaped outside a phrase
        ('(a OR b) AND "c d"', '(a OR b) AND "c d"'),
        ("single-cell C++ 5' UTR?", "single\\-cell C\\+\\+ 5' UTR\\?"),
        ('"a:b*" c:d', '"a:b*" c\\:d'),
        # a backslash is always literal, inside a phrase too, so it cannot escape a quote
        ('"a\\" OR b', '"a\\\\" OR b'),
        ("a\\) OR (b", "a\\\\\\) OR \\(b"),  # unbalanced: escaped flat
        # anything that would not stay one balanced group is escaped flat, as before
        ("a) OR (b", "a\\) OR \\(b"),
        ("(a", "\\(a"),
        ('"a', '\\"a'),
        # parentheses inside a phrase are its text, not grouping
        ('a") OR ("b', 'a") OR ("b'),
        ("()", "\\(\\)"),
        ('""', '\\"\\"'),
        ("( )", "\\( \\)"),
        ("", ""),
    ],
)
def test_the_query_keeps_its_grouping_only_when_it_is_one_balanced_group(query, sent):
    assert dataone._query_syntax(query) == sent


# ---------------------------------------------------------------------------
# Review 2026-12-15 — one failed locator left the rest of the package running
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_a_failed_locator_stops_the_other_locators_of_its_package(monkeypatch):
    """``asyncio.gather`` without ``return_exceptions`` raises the first error and
    leaves every other awaitable running: up to 999 CN resolves of a package kept
    going (and kept spending the CN rate budget) after ``resolve`` had already
    failed, on a client the caller may have closed by then."""
    from data_aggregator_mcp import _http, _ratelimit

    async def _ns(*_a, **_k):
        return None

    monkeypatch.setattr(_http.asyncio, "sleep", _ns)
    release = None
    started: list[str] = []
    cancelled: list[str] = []

    async def handler(request):
        q = request.url.params.get("q", "")
        if q.startswith("identifier:"):
            doc = {"identifier": "doi:10.1/x", "title": "t", "resourceMap": ["rm"]}
            return httpx.Response(200, json={"response": {"numFound": 1, "docs": [doc]}})
        if q.startswith("resourceMap:"):
            docs = [{"identifier": f"obj{i}"} for i in range(3)]
            return httpx.Response(200, json={"response": {"numFound": 3, "docs": docs}})
        pid = request.url.path.rsplit("/", 1)[1]
        if pid == "bad" or release is None:
            return (
                httpx.Response(500, text="ServiceFailure")
                if pid == "bad"
                else httpx.Response(303, headers={"location": f"https://mn.example/{pid}"})
            )
        started.append(pid)
        try:
            await release.wait()
        except BaseException:
            cancelled.append(pid)
            raise
        return httpx.Response(303, headers={"location": f"https://mn.example/{pid}"})

    # Positive control: every object locates, every file is attached.
    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as c:
        r = await dataone.resolve(c, "dataone:doi:10.1/x")
    assert [f.url for f in r.files] == [f"https://mn.example/obj{i}" for i in range(3)]

    def failing(request):
        q = request.url.params.get("q", "")
        if q.startswith("resourceMap:"):
            docs = [{"identifier": "obj0"}, {"identifier": "bad"}, {"identifier": "obj2"}]
            return httpx.Response(200, json={"response": {"numFound": 3, "docs": docs}})
        return handler(request)

    _ratelimit.reset()  # a full CN bucket again, so no locator waits on a token
    release = asyncio.Event()
    try:
        async with httpx.AsyncClient(transport=httpx.MockTransport(failing)) as c:
            with pytest.raises(UpstreamUnavailableError, match="DataONE resolve exhausted"):
                await dataone.resolve(c, "dataone:doi:10.1/x")
            assert sorted(started) == ["obj0", "obj2"]  # both were in flight
            assert sorted(cancelled) == ["obj0", "obj2"]  # and neither was left running
    finally:
        release.set()
        await asyncio.sleep(0)


# ---------------------------------------------------------------------------
# Review 2026-12-15 — readers that dropped a value the record does carry
# ---------------------------------------------------------------------------


def test_an_origin_of_blank_names_falls_back_to_the_author():
    """A non-empty ``origin`` holding only blank names returned no creators at all,
    although ``author`` named one."""
    blank = {"identifier": "x", "origin": ["", "  "], "author": "Peter Edmunds"}
    assert dataone._creators(blank) == [Creator(name="Peter Edmunds")]
    assert dataone._creators({"identifier": "x", "origin": [""], "author": " "}) == []
    # Positive control: a named origin still wins over the author, blanks dropped.
    named = {"identifier": "x", "origin": ["", "CSUN", "Peter Edmunds"], "author": "Someone"}
    assert dataone._creators(named) == [Creator(name="CSUN"), Creator(name="Peter Edmunds")]


def test_a_blank_first_locator_url_does_not_hide_the_next_replica():
    """An ObjectLocationList lists one ``<url>`` per replica: a blank first one is passed
    over for the next, and a list with only blank urls is upstream trouble naming the
    object. Coverage of the 2026-12-14 fix (``test_dataone_observed``'s
    ``test_a_locator_answer_without_a_url_fails_naming_the_object`` pins the no-url
    case) for the multi-replica list it did not send; not a fix of its own."""
    two = "<l><objectLocation><url> </url></objectLocation><objectLocation><url> https://mn2/o </url></objectLocation></l>"
    assert dataone._first_url(two, "p") == "https://mn2/o"
    with pytest.raises(UpstreamUnavailableError, match="for 'p' with no <url>"):
        dataone._first_url("<l><url>  </url></l>", "p")
    # Positive control: the first non-blank url is the one read.
    assert dataone._first_url("<l><url>https://mn1/o</url><url>https://mn2/o</url></l>", "p") == (
        "https://mn1/o"
    )
