"""Regressions from history: one test per past bug, read from ``git log`` and LESSONS.md.

Each test names the commit or the dated LESSONS.md line of the bug it guards, drives the
code path that bug lived in (no live network: ``httpx.MockTransport`` or a listener on
127.0.0.1), asserts exact values, and holds a positive control beside the refusal.

Tests marked ``xfail(strict=True)`` reproduce a bug of a class history already fixed
elsewhere and still open here; each fails on today's code for the reason its ``reason``
states, and turns the suite red (XPASS) once the bug is fixed, so the mark comes off then.
"""

from __future__ import annotations

import importlib.util
import logging
import math
import ssl
import statistics
from fractions import Fraction
from pathlib import Path

import httpx
import pytest

from data_aggregator_mcp import (
    _eutils,
    _http,
    biostudies,
    cellxgene,
    dandi,
    datacite,
    embeddings,
    figshare,
    neurovault,
    openaire,
    osf,
    pdb,
    router,
    skills,
    sourceio,
    uniprot,
)
from data_aggregator_mcp._relevance import balance_query, escape_stray_colons
from data_aggregator_mcp.errors import (
    NotFoundError,
    OperateNotSupportedError,
    UpstreamUnavailableError,
)
from data_aggregator_mcp.license_compat import normalize_spdx
from tests._listeners import listener, serve

_REPO = Path(__file__).resolve().parents[1]


@pytest.fixture
def no_sleep(monkeypatch: pytest.MonkeyPatch) -> None:
    """Retries back off with ``asyncio.sleep``; the retried-failure tests need no wait."""

    async def _instant(*_a: object, **_k: object) -> None:
        return None

    monkeypatch.setattr(_http.asyncio, "sleep", _instant)


def _answering(*responses: httpx.Response, seen: list[httpx.Request] | None = None):
    """A client whose every request gets the next of ``responses`` (the last repeats)."""
    queue = list(responses)

    def handler(request: httpx.Request) -> httpx.Response:
        if seen is not None:
            seen.append(request)
        return queue.pop(0) if len(queue) > 1 else queue[0]

    return httpx.AsyncClient(transport=httpx.MockTransport(handler))


def _malformed(service: str, tries: int) -> str:
    return (
        f"[UpstreamUnavailableError] {service} returned an unparseable 200 body after "
        f"{tries} tries: UpstreamEnvelopeError("
    )


# --- f8e5339 fix(duckquery): close the connection when _connect raises ------------------


def test_f8e5339_a_connection_whose_download_is_refused_is_closed(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    pytest.importorskip("duckdb")
    import duckdb

    from data_aggregator_mcp import duckquery

    # DuckDB reads sourceio's local copy, never the URL; INSTALL httpfs would download
    # the extension from extensions.duckdb.org, a live dependency this test does not need.
    monkeypatch.setattr(duckquery, "_LOAD_HTTPFS", "SELECT 1;")
    body = b"col\nlegit\n"
    with listener() as host:
        host.routes["/s.csv"] = serve(body)
        url = host.url("/s.csv")
        opened: list = []
        with pytest.raises(OperateNotSupportedError) as err:
            duckquery._connect(url, "s.csv", len(body) - 1, opened.append)
        assert str(err.value) == (
            f"[OperateNotSupportedError] operate source: {url} holds more than the operate "
            f"ceiling of {len(body) - 1} bytes; head/sql/peek load the whole file into "
            "memory — use fetch instead"
        )
        [refused] = opened
        with pytest.raises(duckdb.ConnectionException, match="Connection already closed"):
            refused.execute("SELECT 1")
        # Positive control: at the ceiling the source is read and the connection is open.
        con = duckquery._connect(url, "s.csv", len(body), opened.append)
        try:
            assert con.execute("SELECT col FROM data").fetchall() == [("legit",)]
        finally:
            con.close()


# --- ca81efe fix(_http): redact a secret before an error excerpt is cut, not after ------


async def test_ca81efe_a_key_straddling_the_excerpt_cut_leaves_no_character_behind(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    key = "sk-" + "Q7" * 40  # 83 characters, from 150 to 233: across the 200-character cut
    monkeypatch.setenv("EMBEDDING_API_BASE", "https://embed.test/v1")
    monkeypatch.setenv("EMBEDDING_API_KEY", key)
    filler = "e" * 150
    # embed() answers (None, why) and logs the same why; the caller shows it as
    # errors.semantic, so neither may hold any character of the key.
    why = f"[UpstreamUnavailableError] embeddings → HTTP 401: {filler}<EMBEDDING_API_KEY> tail"
    async with _answering(httpx.Response(401, text=filler + key + " tail")) as c:
        with caplog.at_level(logging.WARNING, logger="data_aggregator_mcp.embeddings"):
            assert await embeddings.embed(c, ["a"]) == (None, why)
    assert caplog.messages == [f"semantic re-rank skipped: {why}"]
    assert "Q7" not in caplog.text and "sk-" not in caplog.text
    # Positive control: with no key in it the answer is quoted to exactly 200 characters.
    caplog.clear()
    plain = "[UpstreamUnavailableError] embeddings → HTTP 401: " + "x" * 200
    async with _answering(httpx.Response(401, text="x" * 300)) as c:
        with caplog.at_level(logging.WARNING, logger="data_aggregator_mcp.embeddings"):
            assert await embeddings.embed(c, ["a"]) == (None, plain)
    assert caplog.messages == [f"semantic re-rank skipped: {plain}"]


# --- a5912d3 fix(embeddings): keep EMBEDDING_API_KEY out of the re-rank warning ---------


async def test_a5912d3_an_endpoint_echoing_the_key_is_logged_without_it(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    key = "sk-live-0123456789abcdef"
    monkeypatch.setenv("EMBEDDING_API_BASE", "https://embed.test/v1")
    monkeypatch.setenv("EMBEDDING_API_KEY", key)
    seen: list[httpx.Request] = []
    refusal = httpx.Response(401, text=f"Incorrect API key provided: {key}")
    why = (
        "[UpstreamUnavailableError] embeddings → HTTP 401: "
        "Incorrect API key provided: <EMBEDDING_API_KEY>"
    )
    async with _answering(refusal, seen=seen) as c:
        with caplog.at_level(logging.WARNING, logger="data_aggregator_mcp.embeddings"):
            assert await embeddings.embed(c, ["a"]) == (None, why)
    assert caplog.messages == [f"semantic re-rank skipped: {why}"]
    assert key not in caplog.text
    # Positive control: the key is the one sent, and a good answer is read.
    assert seen[0].headers["Authorization"] == f"Bearer {key}"
    ok = httpx.Response(200, json={"data": [{"index": 0, "embedding": [0.5, 1.0]}]})
    async with _answering(ok) as c:
        assert await embeddings.embed(c, ["a"]) == ([[0.5, 1.0]], None)


# --- b717e86 fix(operate): hold the source download to the ceiling ----------------------


def test_b717e86_a_download_declaring_no_size_is_refused_one_byte_past_the_ceiling() -> None:
    body = b"a,b\n1,2\n3,4\n"
    with listener() as host:
        host.routes["/n.csv"] = serve(body, length=False)
        url = host.url("/n.csv")
        assert sourceio.size(url) is None  # the server declares nothing to check first
        with (
            pytest.raises(OperateNotSupportedError, match=rf"ceiling of {len(body) - 1} bytes"),
            sourceio.local_copy(url, max_bytes=len(body) - 1),
        ):
            pass
        # Positive control: at the ceiling the whole body is copied, byte for byte.
        with sourceio.local_copy(url, max_bytes=len(body)) as path:
            assert Path(path).read_bytes() == body


# --- 789e377 fix(biostudies): a hit or study naming no accession is an outage -----------


async def test_789e377_a_biostudies_hit_without_an_accession_is_an_outage(no_sleep) -> None:
    good = {"hits": [{"accession": "S-BSST1", "title": "Bees"}], "totalHits": 1}
    async with _answering(httpx.Response(200, json=good)) as c:
        total, hits = await biostudies.search(c, "bees")
    assert (total, [h.id for h in hits]) == (1, ["biostudies:S-BSST1"])
    for hit in ({"title": "Bees"}, {"accession": "", "title": "Bees"}):
        seen: list[httpx.Request] = []
        bad = httpx.Response(200, json={"hits": [hit], "totalHits": 1})
        async with _answering(bad, seen=seen) as c:
            with pytest.raises(UpstreamUnavailableError) as err:
                await biostudies.search(c, "bees")
        assert str(err.value).startswith(_malformed("BioStudies search", 2))
        assert len(seen) == biostudies.MAX_RETRIES


# --- 97e3eae fix(cellxgene): a collection the readers cannot read is an outage ----------


async def test_97e3eae_a_cellxgene_collection_with_a_numeric_description_is_an_outage(
    no_sleep,
) -> None:
    good = {"collection_id": "c1", "name": "Tendon atlas", "description": "single nucleus"}
    async with _answering(httpx.Response(200, json=[good])) as c:
        total, hits = await cellxgene.search(c, "tendon")
    assert (total, [h.id for h in hits]) == (1, ["cellxgene:c1"])
    bad = httpx.Response(200, json=[{**good, "description": 5}])
    async with _answering(bad) as c:
        with pytest.raises(UpstreamUnavailableError) as err:
            await cellxgene.search(c, "tendon")
    assert str(err.value).startswith(_malformed("CELLxGENE search", 2))


# --- 2a9ddf6 fix(dandi): a malformed dandiset answer is an outage, not a bare error -----


async def test_2a9ddf6_a_dandi_search_with_a_null_count_is_an_outage_not_a_null_total(
    no_sleep,
) -> None:
    row = {"identifier": "000004", "draft_version": {"name": "Mouse cortex", "version": "draft"}}
    async with _answering(httpx.Response(200, json={"count": 1, "results": [row]})) as c:
        total, hits = await dandi.search(c, "mouse")
    assert (total, [h.id for h in hits]) == (1, ["dandi:000004"])
    for body in ({"count": None, "results": []}, {"count": 1, "results": [None]}):
        async with _answering(httpx.Response(200, json=body)) as c:
            with pytest.raises(UpstreamUnavailableError) as err:
                await dandi.search(c, "mouse")
        assert str(err.value).startswith(_malformed("DANDI search", 2))


# --- 16845bf fix(uniprot): a malformed entry is an outage, not a bare KeyError ----------


async def test_16845bf_a_uniprot_entry_without_an_accession_is_an_outage(no_sleep) -> None:
    entry = {
        "primaryAccession": "P01308",
        "entryType": "UniProtKB reviewed (Swiss-Prot)",
        "uniProtkbId": "INS_HUMAN",
        "organism": {"scientificName": "Homo sapiens", "taxonId": 9606},
    }
    async with _answering(httpx.Response(200, json={"results": [entry]})) as c:
        total, hits = await uniprot.search(c, "insulin")
    assert (total, [h.id for h in hits]) == (1, ["uniprot:P01308"])
    for body in ({"results": [{}]}, {}):  # KeyError before; no list read as no hits
        seen: list[httpx.Request] = []
        async with _answering(httpx.Response(200, json=body), seen=seen) as c:
            with pytest.raises(UpstreamUnavailableError) as err:
                await uniprot.search(c, "insulin")
        assert str(err.value).startswith(_malformed("UniProt search", 2))
        assert len(seen) == uniprot.MAX_RETRIES


# --- b6b9f62 / 15b2e86 fix(figshare): the load balancer's 403, its cause "likely" -------


def test_b6b9f62_figshare_names_the_load_balancer_403_and_its_cause_as_likely(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    elb = httpx.Response(403, headers={"Server": "awselb/2.0"})
    monkeypatch.setattr(ssl, "OPENSSL_VERSION_INFO", (3, 0, 13, 0, 15))
    monkeypatch.setattr(ssl, "OPENSSL_VERSION", "OpenSSL 3.0.13 30 Jan 2024")
    assert figshare._refused(elb) == (
        "Figshare's AWS load balancer answered; likely cause: it refuses the TLS handshake "
        "of Python on OpenSSL 3.0 (this process: OpenSSL 3.0.13 30 Jan 2024), so run the "
        "server under a Python built with a newer OpenSSL, such as a uv-managed one"
    )
    monkeypatch.setattr(ssl, "OPENSSL_VERSION_INFO", (3, 5, 0, 0, 0))
    assert figshare._refused(elb) is True  # on another OpenSSL no cause is guessed
    # Figshare's own 403 (no Server header, or another server) is not the load balancer.
    assert figshare._refused(httpx.Response(403)) is False
    assert figshare._refused(httpx.Response(403, headers={"Server": "nginx"})) is False
    assert figshare._refused(httpx.Response(404, headers={"Server": "awselb/2.0"})) is False


# --- 12e5d9a fix(neurovault): a repeated word once; only NeuroVault's 403 is private ----

_NV_ROW = ['<a href="/collections/41/">People who stutter</a>', 3, ""]


async def test_12e5d9a_a_repeated_word_is_sent_to_neurovault_once_not_as_a_phrase() -> None:
    table = {"result": "ok", "recordsFiltered": 1, "data": [_NV_ROW]}
    seen: list[httpx.Request] = []
    async with _answering(httpx.Response(200, json=table), seen=seen) as c:
        total, hits = await neurovault.search(c, "Stutter  STUTTER ")
        assert (total, [h.id for h in hits]) == (1, ["neurovault:41"])
        await neurovault.search(c, "stutter")  # positive control: the one word as typed
    assert [r.url.params["search[value]"] for r in seen] == ["stutter", "stutter"]


async def test_12e5d9a_only_neurovaults_permission_403_reads_as_a_private_collection() -> None:
    private = httpx.Response(
        403, json={"detail": "You do not have permission to perform this action."}
    )
    async with _answering(private) as c:
        with pytest.raises(NotFoundError) as err:
            await neurovault.resolve(c, "neurovault:9572")
    assert str(err.value) == (
        "[NotFoundError] NeuroVault collection 9572 is private: it opens only by the "
        "8-letter key of its private link (neurovault.org/collections/<key>/)"
    )
    throttled = httpx.Response(403, json={"detail": "Request was throttled."})
    async with _answering(throttled) as c:
        with pytest.raises(UpstreamUnavailableError) as err:
            await neurovault.resolve(c, "neurovault:9572")
    assert str(err.value) == (
        "[UpstreamUnavailableError] NeuroVault resolve refused this client (HTTP 403)"
    )


# --- 2c55b30 fix(skills): "---\n---\n" is an empty frontmatter, not an unclosed one -----


def test_2c55b30_an_empty_frontmatter_is_closed_and_then_asks_for_its_fields() -> None:
    path = Path("s/SKILL.md")
    with pytest.raises(skills.SkillError) as err:
        skills._parse_frontmatter(path, b"---\n---\nbody\n")
    assert str(err.value) == "s/SKILL.md: frontmatter needs a non-empty string 'name'"
    with pytest.raises(skills.SkillError) as err:
        skills._parse_frontmatter(path, b"---\nname: s\n")
    assert str(err.value) == "s/SKILL.md: frontmatter has no closing '---' line"
    # Positive control: two fields, closed, read as written.
    meta = skills._parse_frontmatter(path, b"---\nname: s\ndescription: Find data\n---\nx\n")
    assert meta == {"name": "s", "description": "Find data"}


# --- e956333 fix: frontmatter values are allow-listed, not checked against YAML forms ----


@pytest.mark.parametrize("value", ["2026-12-04", "0x1F", "1:20", "=", "<<", "yes", "Null"])
def test_e956333_a_value_yaml_reads_as_no_string_is_refused(value: str) -> None:
    path = Path("s/SKILL.md")
    text = f"---\nname: s\ndescription: {value}\n---\n".encode()
    with pytest.raises(skills.SkillError) as err:
        skills._parse_frontmatter(path, text)
    assert str(err.value) == (
        f"s/SKILL.md: frontmatter line 'description: {value}' is not a simple, unique "
        "'key: text' line (no quotes, lists, ': ' or ' #' in the text)"
    )
    ok = skills._parse_frontmatter(path, b"---\nname: s\ndescription: Dates 2026-12-04\n---\n")
    assert ok["description"] == "Dates 2026-12-04"


# --- ea86c54 fix(osf): a registration's lists are under /registrations/ -----------------


async def test_ea86c54_a_registrations_lists_are_read_where_osf_serves_them() -> None:
    api = "https://api.osf.io/v2"
    answers = {
        f"{api}/nodes/jyrua/children/": httpx.Response(404, text="no"),
        f"{api}/nodes/jyrua/files/": httpx.Response(404, text="no"),
        f"{api}/registrations/jyrua/children/": httpx.Response(
            200, json={"data": [{"id": "abcde"}], "links": {"meta": {"total": 2}}}
        ),
        f"{api}/registrations/jyrua/files/": httpx.Response(
            200,
            json={
                "data": [
                    {"attributes": {"provider": "osfstorage"}},
                    {"attributes": {"provider": "googledrive"}},
                ]
            },
        ),
    }
    seen: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        bare = str(request.url.copy_with(query=None))
        seen.append(bare)
        return answers.get(bare, httpx.Response(404, text="no"))

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as c:
        note = await osf.unlisted(c, "10.17605/OSF.IO/JYRUA")
        assert note == (
            "not listed: the files of its 2 components (osf.io/abcde, …); its files on "
            "googledrive. Only the node's own OSF storage is listed"
        )
        assert sorted(seen) == sorted(answers)
        # A guid neither path holds is still not found.
        with pytest.raises(NotFoundError) as err:
            await osf.unlisted(c, "10.17605/OSF.IO/ZZZZZ")
    assert "OSF has no node or registration zzzzz (HTTP 404 on both)" in str(err.value)


# --- ce75bdd fix(openaire): call Graph API v2; v1 answers 405 since 2026-11-25 ----------


async def test_ce75bdd_openaire_search_calls_graph_v2() -> None:
    seen: list[httpx.Request] = []
    page = {"header": {"numFound": 0}, "results": []}
    async with _answering(httpx.Response(200, json=page), seen=seen) as c:
        assert await openaire.search(c, "bees") == (0, [])
    [request] = seen
    assert str(request.url.copy_with(query=None)) == (
        "https://api.openaire.eu/graph/v2/researchProducts"
    )
    assert dict(request.url.params) == {"search": "bees", "type": "publication", "pageSize": "10"}


# --- 9cb73ae fix(h2h): compare_skills counts a tied task as a tie, not a loss -----------


def test_9cb73ae_equal_recall_sums_are_a_tie_on_exact_decimal_means() -> None:
    spec = importlib.util.spec_from_file_location(
        "_audit_compare_skills", _REPO / "benchmarks" / "h2h" / "compare_skills.py"
    )
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    a, b = [0.333, 0.5, 0.5], [0.25, 0.583, 0.5]
    assert statistics.mean(a) != statistics.mean(b)  # the float means that called it a loss
    assert mod._exact_mean(a) == mod._exact_mean(b) == Fraction(1333, 3000)
    # Positive control: a real loss of 0.001 in one run is lower, not a tie.
    assert mod._exact_mean([0.333, 0.5, 0.499]) < mod._exact_mean(a)


# --- LESSONS 2026-09-30/10-01: Retry-After went through float() -------------------------


def test_lesson_2026_10_01_retry_after_reads_an_http_date_and_refuses_nan() -> None:
    from datetime import UTC, datetime

    now = datetime(2026, 12, 15, 12, 0, 0, tzinfo=UTC)
    assert _http._retry_after("Tue, 15 Dec 2026 12:00:30 GMT", now) == 30.0
    assert _http._retry_after("Tue, 15 Dec 2026 11:00:00 GMT", now) == 0.0  # passed
    assert _http._retry_after(" 7 ", now) == 7.0
    for unreadable in ("nan", "inf", "-1", "1.5", "soon", None):
        assert _http._retry_after(unreadable, now) is None


# --- LESSONS 2026-09-22: NCBI's in-200 ERROR envelope read as count 0 ---------------------


async def test_lesson_2026_09_22_an_esearch_error_inside_a_200_is_an_outage(no_sleep) -> None:
    ok = {"esearchresult": {"count": "2", "idlist": ["1", "2"]}}
    async with _answering(httpx.Response(200, json=ok)) as c:
        assert await _eutils.esearch(c, "pubmed", "bees", retmax=2) == (2, ["1", "2"])
    zero = {"esearchresult": {"count": "0", "idlist": [], "errorlist": {"phrasesnotfound": ["q"]}}}
    async with _answering(httpx.Response(200, json=zero)) as c:
        assert await _eutils.esearch(c, "pubmed", "q", retmax=2) == (0, [])
    failed = {"esearchresult": {"ERROR": "Search Backend failed"}}
    async with _answering(httpx.Response(200, json=failed)) as c:
        with pytest.raises(UpstreamUnavailableError) as err:
            await _eutils.esearch(c, "pubmed", "bees", retmax=2)
    assert str(err.value) == (
        "[UpstreamUnavailableError] NCBI esearch (pubmed) returned an unparseable 200 body "
        "after 3 tries: UpstreamEnvelopeError('NCBI esearch ERROR: Search Backend failed')"
    )


# --- LESSONS 2026-09-30: `true` is no hit count; RCSB answers zero hits with 204 ---------


async def test_lesson_2026_09_30_pdb_takes_204_as_no_hits_and_true_as_no_count(
    no_sleep,
) -> None:
    async with _answering(httpx.Response(204)) as c:
        assert await pdb.search(c, "zzzz") == (0, [])
    bad = httpx.Response(200, json={"total_count": True, "result_set": []})
    async with _answering(bad) as c:
        with pytest.raises(UpstreamUnavailableError) as err:
            await pdb.search(c, "zzzz")
    assert str(err.value).startswith(_malformed("RCSB PDB search", 2))


# --- LESSONS 2026-10-17: CACHE_TTL_SECONDS=nan cached resolves for good -----------------


def test_lesson_2026_10_17_a_nan_cache_lifetime_falls_back_to_an_hour(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    monkeypatch.setenv("CACHE_TTL_SECONDS", "nan")
    with caplog.at_level(logging.WARNING, logger="data_aggregator_mcp.router"):
        assert router._cache_ttl() == 3600.0
    assert caplog.messages == ["CACHE_TTL_SECONDS='nan' is not a number of seconds; using 3600"]
    # Positive controls: the operator's numbers are kept as given.
    for raw, ttl in (("0", 0.0), ("90", 90.0), ("inf", math.inf), ("-1", -1.0)):
        monkeypatch.setenv("CACHE_TTL_SECONDS", raw)
        assert router._cache_ttl() == ttl


# --- LESSONS 2026-10-17: an unmatched quote read as eight upstream outages --------------


def test_lesson_2026_10_17_an_unmatched_quote_or_parenthesis_is_dropped_once() -> None:
    assert balance_query('"snow leopard') == ("snow leopard", ['"'])
    assert balance_query("(wolf OR dog") == ("wolf OR dog", ["("])
    assert balance_query("wolf) dog") == ("wolf dog", [")"])
    assert balance_query('"a (b" c') == ('"a (b" c', [])  # a parenthesis inside quotes
    assert balance_query('"snow leopard" (a OR b)') == ('"snow leopard" (a OR b)', [])


# --- LESSONS 2026-10-15: a pasted title's "BEEHIVE:" searched a field -------------------


def test_lesson_2026_10_15_a_colon_ending_a_word_is_escaped_and_a_field_is_not() -> None:
    assert escape_stray_colons("BEEHIVE: a public dataset") == r"BEEHIVE\: a public dataset"
    assert escape_stray_colons("ends with:") == r"ends with\:"
    for kept in ("title:wolf", "https://x.org/a", "12:30 meeting", r"x\: y"):
        assert escape_stray_colons(kept) == kept


# --- LESSONS 2026-10-18: a Creative Commons port folded onto the unported licence -------


def test_lesson_2026_10_18_a_cc_igo_port_keeps_its_port() -> None:
    assert normalize_spdx("CC BY-NC-SA 3.0 IGO") == "CC-BY-NC-SA-3.0-IGO"
    assert normalize_spdx("https://creativecommons.org/licenses/by/3.0/igo/") == "CC-BY-3.0-IGO"
    assert normalize_spdx("CC BY 4.0") == "CC-BY-4.0"  # positive control: unported


# --- LESSONS 2026-12-14: an OGL URL with no version is not guessed ----------------------


def test_lesson_2026_12_14_an_ogl_url_without_a_version_names_no_licence() -> None:
    base = "http://www.nationalarchives.gov.uk/doc/open-government-licence/"
    assert normalize_spdx(base) is None
    assert normalize_spdx(base + "version/3/") == "OGL-UK-3.0"


# --- Bugs still open: the same classes, at sites the earlier fixes did not reach -------


@pytest.mark.xfail(
    strict=True,
    reason="biostudies._check_hits accepts a 200 with no hits list, read as an empty page",
)
async def test_open_biostudies_a_page_without_a_hit_list_is_an_outage(no_sleep) -> None:
    """The class of 16845bf (UniProt: "a search page with no results list read as zero
    hits") and LESSONS 2026-09-22 ("upstream failure became an empty success"): a 200
    whose body names 120 hits but carries no hit list comes back as (120, []), page 1
    empty with no error, where UniProt, DANDI and OpenAIRE now raise."""
    good = {"hits": [{"accession": "S-BSST1"}], "totalHits": 1}
    async with _answering(httpx.Response(200, json=good)) as c:
        assert (await biostudies.search(c, "bees"))[0] == 1
    async with _answering(httpx.Response(200, json={"totalHits": 120, "page": 1})) as c:
        with pytest.raises(UpstreamUnavailableError) as err:
            await biostudies.search(c, "bees")
    assert str(err.value).startswith(_malformed("BioStudies search", 2))


@pytest.mark.xfail(
    strict=True,
    reason="cellxgene._year reads publisher_metadata.published_year true as the year 1",
)
def test_open_cellxgene_a_boolean_published_year_is_no_year() -> None:
    """The class of LESSONS 2026-09-30 (pdb: ``isinstance`` admits ``true`` as an int) and
    of the zenodo/dataverse ``_opt`` fixes: ``isinstance(y, int)`` passes ``True``, so the
    collection is published in year 1."""
    collection = {"collection_id": "c1", "name": "Atlas", "published_at": "2021-03-04"}
    assert cellxgene._normalize(collection).year == 2021  # positive control
    pm = {"published_year": 2020}
    assert cellxgene._normalize({**collection, "publisher_metadata": pm}).year == 2020
    flagged = {**collection, "publisher_metadata": {"published_year": True}}
    # Fixed either way: the check refuses the collection, or the reader falls back to
    # ``published_at``. Today the check takes it and the reader answers 1.
    assert not cellxgene._is_collection(flagged) or cellxgene._normalize(flagged).year == 2021


@pytest.mark.xfail(
    strict=True,
    reason="datacite._year reads publicationYear true as the year 1; _is_record never checks it",
)
def test_open_datacite_a_boolean_publication_year_is_no_year() -> None:
    """Same class as the cellxgene case: ``isinstance(value, int)`` passes ``True``, and
    ``_is_record`` does not check ``publicationYear``, so the record's year is 1."""
    item = {"id": "10.1/x", "attributes": {"doi": "10.1/x", "publicationYear": 2021}}
    assert datacite._normalize(item).year == 2021  # positive control
    flagged = {"id": "10.1/x", "attributes": {"doi": "10.1/x", "publicationYear": True}}
    # Fixed either way: ``_is_record`` refuses it, or the reader names no year.
    assert not datacite._is_record(flagged) or datacite._normalize(flagged).year is None


@pytest.mark.xfail(
    strict=True,
    reason="skills._plain_scalar checks ': ' and ' #' with a space only; a tab passes "
    "though YAML reads it as the same separator and refuses the frontmatter",
)
def test_open_skills_a_tab_separator_yaml_refuses_is_refused_too() -> None:
    """The class of LESSONS 2026-12-04 (the frontmatter reader admitted values a YAML
    client reads differently): ``description: a:<TAB>b`` and ``description: a<TAB>#b``
    are accepted, while PyYAML refuses both lines, so a client parsing SKILL.md with YAML
    cannot read the frontmatter this server serves."""
    yaml = pytest.importorskip("yaml")
    path = Path("s/SKILL.md")
    ok = skills._parse_frontmatter(path, b"---\nname: s\ndescription: a b\n---\n")
    assert ok == yaml.safe_load("name: s\ndescription: a b\n")  # positive control
    for value in ("a:\tb", "a\t#b"):
        with pytest.raises(yaml.YAMLError):
            yaml.safe_load(f"name: s\ndescription: {value}\n")
        with pytest.raises(skills.SkillError):
            skills._parse_frontmatter(path, f"---\nname: s\ndescription: {value}\n---\n".encode())
