"""Numerics audit: float precision, rounding, integer parsing, division, unit conversion
and accumulation order in the numeric code paths, each pinned to exact values.

No live network: every upstream is an ``httpx.MockTransport`` and every clock is injected.
A test marked ``xfail(strict=True)`` reproduces a defect in the current code; its reason
names the defect, and its positive control runs first in the same test so the xfail can
only come from the defect, never from a broken fixture.
"""

from __future__ import annotations

import base64
import json
import math
from datetime import UTC, datetime
from decimal import Decimal
from types import SimpleNamespace

import httpx
import pytest

from data_aggregator_mcp import (
    _cache,
    _http,
    _ratelimit,
    _relevance,
    biostudies,
    datacite,
    duckquery,
    embeddings,
    fair,
    fetch,
    health,
    huggingface,
    kaggle,
    massive,
    models,
    omics,
    osf,
    pride,
    query_understanding,
    router,
)
from data_aggregator_mcp._http import UpstreamEnvelopeError
from data_aggregator_mcp.errors import (
    FetchTooLargeError,
    UpstreamUnavailableError,
    ValidationError,
)
from data_aggregator_mcp.models import Creator, DataResource, FileEntry, Link

# --- fair.assess: weighted ratios and two roundings ------------------------------------


def _res(**kw) -> DataResource:
    return DataResource(id="x:1", source="x", kind="dataset", title="T", **kw)


def test_fair_scores_are_the_rounded_weighted_ratios_of_each_dimension():
    """Weights are ESSENTIAL=3, IMPORTANT=2. A bare record passes only the two constant
    indicators: F4 (3 of findable's 12) and A2 (3 of accessible's 7)."""
    bare = fair.assess(_res())
    # 100*3/12 = 25 exactly; 100*3/7 = 42.857 -> 43; overall (25+43+0+0)/4 = 17.0.
    assert (bare.findable, bare.accessible, bare.interoperable, bare.reusable) == (25, 43, 0, 0)
    assert bare.score == 17
    assert bare.assessed == 14 and len(bare.gaps) == 12

    # Interoperable 4 of 6 = 66.67 -> 67 (rounds up, not truncated to 66); reusable
    # licence 3 + machine-readable id 2 + community format 3 = 8 of 10 = 80.
    part = fair.assess(
        _res(
            subjects=["soil"], files=[FileEntry(name="a.csv", mime="text/csv")], license="CC-BY-4.0"
        )
    )
    assert (part.findable, part.accessible, part.interoperable, part.reusable) == (25, 43, 67, 80)
    # (25 + 43 + 67 + 80) / 4 = 53.75 -> 54.
    assert part.score == 54

    # Positive control: every indicator passing is exactly 100 everywhere, no 99 from a
    # float ratio such as 7/7 or 12/12 landing a hair under 1.
    full = fair.assess(
        _res(
            doi="10.1234/x",
            description="d",
            creators=[Creator(name="A")],
            files=[FileEntry(name="a.csv", mime="text/csv", url="https://h.test/a.csv")],
            subjects=["s"],
            links=[Link(rel="cites", target_id="y")],
            license="CC-BY-4.0",
        )
    )
    assert (full.score, full.findable, full.accessible, full.interoperable, full.reusable) == (
        100,
        100,
        100,
        100,
        100,
    )
    assert full.gaps == []


def test_fair_overall_is_the_mean_of_the_published_dimension_scores():
    """``score`` is documented as round(mean of the 4 dimension scores): the integers the
    caller sees, so a reader can recompute it. Interoperable 1 of 3 = 33.33 -> 33."""
    a = fair.assess(_res(subjects=["soil"]))
    assert (a.findable, a.accessible, a.interoperable, a.reusable) == (25, 43, 33, 0)
    # (25 + 43 + 33 + 0) / 4 = 25.25 -> 25
    assert a.score == 25
    assert a.score == round((a.findable + a.accessible + a.interoperable + a.reusable) / 4)


# --- embeddings.cosine_rank: scale invariance -------------------------------------------


def test_cosine_rank_orders_by_angle_at_ordinary_scales():
    q = [1.0, 0.0]
    cands = [[0.0, 1.0], [1.0, 1.0], [1.0, 0.0], [-1.0, 0.0]]
    # cosines 0, 0.7071, 1, -1
    assert embeddings.cosine_rank(q, cands) == [2, 1, 0, 3]
    # Cosine is scale-invariant: the same ranking at 1e3 and 1e-3.
    for k in (1e3, 1e-3):
        assert embeddings.cosine_rank([x * k for x in q], [[x * k for x in c] for c in cands]) == [
            2,
            1,
            0,
            3,
        ]
    # A zero candidate ranks last (the -1.0 sentinel), ties broken by original order.
    assert embeddings.cosine_rank(q, [[0.0, 0.0], [1.0, 0.0], [-1.0, 0.0]]) == [1, 0, 2]
    # ...and below an orthogonal candidate (cosine 0), which it would tie at a 0 sentinel.
    assert embeddings.cosine_rank(q, [[0.0, 0.0], [0.0, 1.0]]) == [1, 0]


def test_cosine_rank_is_scale_invariant_at_float_extremes():
    q = [1.0, 0.0]
    cands = [[0.0, 1.0], [1.0, 0.0]]
    assert embeddings.cosine_rank(q, cands) == [1, 0]  # positive control
    # _is_vector admits every finite float, so an endpoint's vector can be this large.
    for k in (1e200, 1e-200):
        got = embeddings.cosine_rank([x * k for x in q], [[x * k for x in c] for c in cands])
        assert got == [1, 0], f"scale {k}: {got}"


# --- integer parsing: str.isdigit admits digits int() refuses --------------------------
#
# taxonomy.py already records the trap ("Not str.isdigit(): it accepts '²', which int()
# rejects"); these sites guarded int() with isdigit, so an upstream date or count
# carrying a superscript digit raised a bare ValueError out of the adapter.

_SUPERSCRIPT_YEAR = "²⁰²⁰-01-01"


def test_year_from_superscript_digits_is_none_not_a_crash():
    assert models.year_from("2020-05-01") == 2020  # positive control
    assert models.year_from("R/P1D", "1999") == 1999
    assert models.year_from(_SUPERSCRIPT_YEAR) is None


def test_omics_year_from_superscript_digits_is_none_not_a_crash():
    assert omics._year_from("2020/01/01 00:00") == 2020  # positive control
    assert omics._year_from(_SUPERSCRIPT_YEAR) is None


@pytest.mark.xfail(
    strict=True,
    reason="biostudies._normalize_hit guards int() with str.isdigit, so a release_date "
    "starting with superscript digits raises ValueError out of search",
)
def test_biostudies_release_date_superscript_digits_is_no_year():
    ok = biostudies._normalize_hit({"accession": "S-1", "title": "t", "release_date": "2020-01-01"})
    assert ok.year == 2020  # positive control
    hit = {"accession": "S-1", "title": "t", "release_date": _SUPERSCRIPT_YEAR}
    assert biostudies._normalize_hit(hit).year is None


@pytest.mark.xfail(
    strict=True,
    reason="huggingface._normalize guards int() with str.isdigit, so a createdAt "
    "starting with superscript digits raises ValueError out of search",
)
def test_huggingface_created_at_superscript_digits_is_no_year():
    assert huggingface._normalize({"id": "a/b", "createdAt": "2021-03-04T00:00:00Z"}).year == 2021
    assert huggingface._normalize({"id": "a/b", "createdAt": _SUPERSCRIPT_YEAR}).year is None


def _datacite_record(doi: str, year: object) -> dict:
    return {
        "id": doi,
        "attributes": {
            "doi": doi,
            "titles": [{"title": "t"}],
            "publicationYear": year,
            "types": {},
        },
    }


async def _datacite_search_years(years: list[object]) -> list[int | None]:
    def handler(request: httpx.Request) -> httpx.Response:
        data = [_datacite_record(f"10.1234/r{i}", y) for i, y in enumerate(years)]
        return httpx.Response(200, json={"data": data, "meta": {"total": len(years)}})

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        _, recs = await datacite.search(client, "q", size=10)
    return [r.year for r in recs]


@pytest.mark.xfail(
    strict=True,
    reason="datacite._year guards int() with str.isdigit, so one record whose "
    "publicationYear is '²⁰²⁰' makes datacite.search raise ValueError for the whole page",
)
async def test_datacite_search_survives_a_superscript_publication_year():
    # Positive control: int and digit-string years both read.
    assert await _datacite_search_years([2020, "2021", None]) == [2020, 2021, None]
    assert await _datacite_search_years([2020, "²⁰²⁰"]) == [2020, None]


@pytest.mark.xfail(
    strict=True,
    reason="datacite._year accepts a bool as an int (isinstance(True, int)), so "
    "a record with publicationYear: true is returned with year 1 (pydantic coerces True)",
)
async def test_datacite_search_reads_a_boolean_publication_year_as_no_year():
    assert datacite._year(2020) == 2020 and datacite._year("2020") == 2020  # positive control
    assert datacite._year(True) is None
    assert await _datacite_search_years([2020, True]) == [2020, None]


async def _massive_query(total_rows: str) -> tuple[int, list[dict]]:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"total_rows": total_rows, "row_data": []})

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        return await massive._query(client, "q", size=1, offset=0, service="MassIVE search")


async def test_massive_check_refuses_a_count_its_reader_cannot_read(monkeypatch):
    async def instant(_seconds: float) -> None:
        return None

    monkeypatch.setattr(massive._http.asyncio, "sleep", instant)
    assert await _massive_query("12") == (12, [])  # positive control
    with pytest.raises(UpstreamEnvelopeError):  # what the check already does for "x"
        massive._check({"total_rows": "x", "row_data": []})
    with pytest.raises(UpstreamEnvelopeError):
        massive._check({"total_rows": "²", "row_data": []})
    # What the caller should see: the upstream failure _http raises for a refused body.
    with pytest.raises(UpstreamUnavailableError, match="unparseable 200 body"):
        await _massive_query("²")


# --- query_understanding: coercion of the LLM's numbers --------------------------------


def test_clean_int_and_clean_float_exact_coercions():
    ci, cf = query_understanding._clean_int, query_understanding._clean_float
    assert ci(2020) == 2020 and ci(" 2021 ") == 2021 and ci(2019.0) == 2019
    assert ci(2020.9) == 2020  # int() truncates toward zero
    assert ci(True) is None and ci(math.inf) is None and ci(math.nan) is None
    assert ci("2020.0") is None and ci("twenty") is None
    assert cf("0.25") == 0.25 and cf(0) == 0.0 and cf(1) == 1.0
    assert cf(5) == 1.0 and cf(-0.5) == 0.0  # clamped into [0, 1]
    assert cf(True) is None and cf("nan") is None and cf(math.inf) is None


def _llm_transport(content: str) -> httpx.MockTransport:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"choices": [{"message": {"content": content}}]})

    return httpx.MockTransport(handler)


async def test_rewrite_survives_an_integer_confidence_too_large_for_a_float(monkeypatch):
    """``_clean_float`` called float() on an int with no overflow guard, so an LLM answering
    confidence as a 400-digit integer made rewrite raise OverflowError into search; the
    int is now clamped before it is converted (#459)."""
    monkeypatch.setenv("LLM_API_BASE", "https://llm.test/v1")
    # Positive control: an in-range integer confidence is clamped to 1.0.
    async with httpx.AsyncClient(
        transport=_llm_transport('{"keyword_core": "rna", "confidence": 5}')
    ) as c:
        ok, why = await query_understanding.rewrite(c, "rna please")
    assert ok is not None and why is None
    assert ok.keyword_core == "rna" and ok.confidence == 1.0
    # json.loads reads a long digit run as an exact int; float() of it overflows.
    huge = '{"keyword_core": "rna", "confidence": 1' + "0" * 400 + "}"
    async with httpx.AsyncClient(transport=_llm_transport(huge)) as c:
        out, why = await query_understanding.rewrite(c, "rna please")
    assert out is not None and why is None and out.keyword_core == "rna"
    assert out.confidence == 1.0


# --- _relevance.holding_words: accumulation order --------------------------------------


def _fill_items(first: str, second: str) -> list[dict]:
    """Four terms t1..t4. X holds t1,t2,t3 and Y holds t2,t3,t4; one-word pads set the
    document frequencies to t1=2, t2=2, t3=6, t4=2, so X and Y each hold three words of
    frequencies {2, 2, 6}: as many and as rare. Pads hold one word and rank below both."""
    xy = {"X": {"t1", "t2", "t3"}, "Y": {"t2", "t3", "t4"}}
    pads = [{"t1"}, {"t3"}, {"t3"}, {"t3"}, {"t3"}, {"t4"}]
    return [{"name": first, "w": xy[first]}, {"name": second, "w": xy[second]}] + [
        {"name": f"pad{i}", "w": w} for i, w in enumerate(pads)
    ]


def test_holding_words_keeps_the_order_of_hits_tied_on_count_and_rarity():
    terms = ["t1", "t2", "t3", "t4"]

    def names(items: list[dict]) -> list[str]:
        out = _relevance.holding_words(items, lambda it, t: t in it["w"], terms, some_words=True)
        return [it["name"] for it in out]

    # Positive control: a hit holding rarer words ranks first, whatever its input place.
    rare = {"name": "rare", "w": {"t1", "t4"}}  # df 1 each
    common = {"name": "common", "w": {"t2", "t3"}}  # df 2 each
    assert names([common, rare, {"name": "c2", "w": {"t2", "t3"}}]) == ["rare", "common", "c2"]
    # Tied hits must keep their input order in both orders.
    assert names(_fill_items("X", "Y"))[:2] == ["X", "Y"]
    assert names(_fill_items("Y", "X"))[:2] == ["Y", "X"]


# --- _ratelimit: documented windows and the shared schedule -----------------------------


async def _grants_until(bucket_name: str, horizon: float) -> tuple[list[float], float]:
    """Grant times within [0, horizon] for a documented bucket on a simulated clock, and
    the time of the first grant past it."""
    requests, window, burst = _ratelimit._DOCUMENTED[bucket_name]
    t = [0.0]

    async def advance(d: float) -> None:
        t[0] += d

    bucket = _ratelimit.TokenBucket(
        (requests - burst) / window, burst, now=lambda: t[0], sleep=advance
    )
    grants: list[float] = []
    while True:
        await bucket.acquire()
        if t[0] > horizon:
            return grants, t[0]
        grants.append(t[0])


@pytest.mark.parametrize(
    ("name", "limit", "window", "burst"),
    [("zenodo-search", 27, 60.0, 4), ("datacite", 450, 300.0, 10)],
)
async def test_documented_bucket_grants_exactly_its_limit_per_window(name, limit, window, burst):
    assert _ratelimit._DOCUMENTED[name] == (limit, window, burst)
    # The bucket acquire() builds for the host refills (limit - burst) per window.
    url = {
        "zenodo-search": "https://zenodo.org/api/records",
        "datacite": "https://api.datacite.org/dois",
    }
    await _ratelimit.acquire("svc", url[name])  # one token of the burst: no wait
    built = _ratelimit._BUCKETS[name]
    assert isinstance(built, _ratelimit.TokenBucket)
    assert (built.rate, built.capacity) == ((limit - burst) / window, burst)
    grants, next_grant = await _grants_until(name, window)
    # The burst goes at t=0, then one per (window / (limit - burst)) seconds: the float
    # refill must land the limit-th grant inside the window, not just past it.
    assert len(grants) == limit
    assert grants[:burst] == [0.0] * burst
    assert grants[-1] <= window
    step = window / (limit - burst)
    assert next_grant == pytest.approx(window + step, abs=1e-9)
    assert next_grant > window


@pytest.mark.parametrize(
    ("name", "limit", "window", "burst"),
    [("zenodo-search", 27, 60.0, 4), ("datacite", 450, 300.0, 10)],
)
@pytest.mark.parametrize(
    "lag",
    [lambda k: 0.0, lambda k: 1e-3, lambda k: (k % 7) * 1.3e-4],
    ids=["back-at-once", "back-1ms-late", "back-at-varying-lags"],
)
async def test_documented_bucket_keeps_its_window_whenever_callers_come_back(
    name, limit, window, burst, lag
):
    """A real caller is never back at the instant its token was due: the event loop and
    the request itself take time. Grants must stay on the documented schedule anyway:
    the burst at once, then the k-th paced token at exactly k * window / (limit - burst),
    so the limit-th lands inside the window. Back-at-once is the positive control."""
    t = [0.0]

    async def advance(d: float) -> None:
        t[0] += d

    bucket = _ratelimit.TokenBucket(
        (limit - burst) / window, burst, now=lambda: t[0], sleep=advance
    )
    grants: list[float] = []
    for k in range(2 * limit):
        await bucket.acquire()
        if t[0] > window:
            break
        grants.append(t[0])
        t[0] += lag(k)
    assert len(grants) == limit
    assert grants[-1] <= window
    step = window / (limit - burst)
    paced = grants[burst:]
    assert paced == pytest.approx([step * (j + 1) for j in range(len(paced))], abs=1e-9)


def test_ncbi_rate_is_two_thirds_of_the_documented_ceiling(monkeypatch):
    monkeypatch.delenv("NCBI_API_KEY", raising=False)
    assert _ratelimit._ncbi_rate() == 2.0  # 3 req/s * 2/3, exact in binary
    monkeypatch.setenv("NCBI_API_KEY", "k")
    assert _ratelimit._ncbi_rate() == pytest.approx(20 / 3, abs=1e-12)


@pytest.mark.parametrize(
    ("stored", "wait", "written"),
    [
        (None, 0.0, 100.5),  # first use: the slot is now
        ("100.25", 0.25, 100.75),  # queued 0.25 s ahead
        ("130.0", 30.0, 130.5),  # exactly _MAX_AHEAD ahead is still a queue
        ("130.5", 0.0, 100.5),  # past it: a clock jump or corrupt file, reset
        ("99.0", 0.0, 100.5),  # a slot in the past is now
        ("nan", 0.0, 100.5),  # corrupt: never a NaN wait
        ("inf", 0.0, 100.5),
        ("-inf", 0.0, 100.5),
        ("garbage", 0.0, 100.5),
    ],
)
async def test_shared_schedule_claim_waits_exactly_until_the_free_slot(
    tmp_path, stored, wait, written
):
    path = tmp_path / "ncbi.schedule"
    if stored is not None:
        path.write_text(stored)
    sched = _ratelimit.SharedSchedule(path, 2.0, now=lambda: 100.0)
    got = sched._claim()
    assert got == wait and not math.isnan(got)
    assert float(path.read_text()) == written


# --- _http._retry_after: RFC 9110 delay-seconds and HTTP-date ---------------------------

_NOW = datetime(2026, 1, 1, 0, 0, 0, tzinfo=UTC)


@pytest.mark.parametrize(
    ("header", "seconds"),
    [
        ("120", 120.0),
        (" 7 ", 7.0),
        ("0", 0.0),
        ("Thu, 01 Jan 2026 00:00:30 GMT", 30.0),
        ("Thu Jan  1 00:01:00 2026", 60.0),  # asctime form: no zone, read as GMT
        ("Wed, 31 Dec 2025 23:59:00 GMT", 0.0),  # already passed
        ("1.5", None),  # delay-seconds is an integer
        ("-5", None),
        ("nan", None),
        ("inf", None),
        (None, None),
    ],
)
def test_retry_after_seconds_are_exact(header, seconds):
    assert _http._retry_after(header, _NOW) == seconds


# --- _cache.TTLCache and router._cache_ttl ----------------------------------------------


def test_ttl_cache_expires_at_exactly_set_time_plus_ttl():
    t = [0.0]
    c = _cache.TTLCache(maxsize=2, ttl=10.0, now=lambda: t[0])
    c.set("k", None)  # a stored None is a hit, distinct from MISS
    t[0] = 9.999
    assert c.get("k") is None
    t[0] = 10.0
    assert c.get("k") is _cache.MISS
    forever = _cache.TTLCache(maxsize=1, ttl=math.inf, now=lambda: t[0])
    forever.set("k", 1)
    t[0] = 1e300
    assert forever.get("k") == 1
    for ttl in (0.0, -5.0):
        off = _cache.TTLCache(maxsize=1, ttl=ttl, now=lambda: t[0])
        off.set("k", 1)
        assert off.get("k") is _cache.MISS


@pytest.mark.parametrize(
    ("raw", "ttl"),
    [
        (None, 3600.0),
        ("60", 60.0),
        ("0.5", 0.5),
        ("0", 0.0),
        ("-5", -5.0),
        ("nan", 3600.0),
        ("ten", 3600.0),
    ],
)
def test_cache_ttl_env_parses_to_exact_seconds(monkeypatch, raw, ttl):
    if raw is None:
        monkeypatch.delenv("CACHE_TTL_SECONDS", raising=False)
    else:
        monkeypatch.setenv("CACHE_TTL_SECONDS", raw)
    assert router._cache_ttl() == ttl


def test_cache_ttl_env_infinity_never_expires(monkeypatch):
    monkeypatch.setenv("CACHE_TTL_SECONDS", "inf")
    assert router._cache_ttl() == math.inf


# --- offset -> page arithmetic ---------------------------------------------------------


async def test_datacite_mid_page_offset_reads_the_page_holding_it_and_drops_its_head():
    sent: list[dict[str, str]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        params = dict(request.url.params)
        sent.append(params)
        size = int(params["page[size]"])
        first = (int(params.get("page[number]", "1")) - 1) * size
        data = [_datacite_record(f"10.1234/r{i}", 2020) for i in range(first, first + size)]
        return httpx.Response(200, json={"data": data, "meta": {"total": 100}})

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        total, recs = await datacite.search(client, "q", size=10, offset=25)
        assert total == 100
        # Page 3 holds rows 20..29; the first 25 % 10 = 5 are dropped.
        assert sent[-1]["page[number]"] == "3" and sent[-1]["page[size]"] == "10"
        assert [r.doi for r in recs] == [f"10.1234/r{i}" for i in range(25, 30)]
        # Positive control: a page-aligned offset keeps the whole page.
        _, recs = await datacite.search(client, "q", size=10, offset=30)
        assert sent[-1]["page[number]"] == "4"
        assert [r.doi for r in recs] == [f"10.1234/r{i}" for i in range(30, 40)]
        # Offset 0 sends no page number at all (byte-identical first page).
        await datacite.search(client, "q", size=10)
        assert "page[number]" not in sent[-1]


def _kaggle_rows(start: int, n: int) -> list[dict]:
    return [{"ref": f"o/d{i}", "title": f"d{i}"} for i in range(start, start + n)]


async def test_kaggle_offset_and_lower_bound_total_are_exact():
    pages: list[int] = []
    page_rows = {1: _kaggle_rows(0, 20), 2: _kaggle_rows(20, 20), 3: _kaggle_rows(40, 7)}

    def handler(request: httpx.Request) -> httpx.Response:
        page = int(request.url.params["page"])
        pages.append(page)
        return httpx.Response(200, json=page_rows.get(page, []))

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        total, recs = await kaggle.search(client, "q", size=10, offset=25)
        # offset 25 is page 2 (rows 20..39), position 5 in it; a full page adds one.
        assert pages[-1] == 2
        assert [r.id for r in recs] == [f"kaggle:o/d{i}" for i in range(25, 35)]
        assert total == 20 + 20 + 1
        # The short last page ends the count exactly: 40 + 7, nothing added.
        total, recs = await kaggle.search(client, "q", size=10, offset=45)
        assert pages[-1] == 3
        assert [r.id for r in recs] == ["kaggle:o/d45", "kaggle:o/d46"]
        assert total == 47


@pytest.mark.parametrize(
    ("count", "pages"),
    [(0, []), (1, [0]), (100, [0]), (101, [0, 1]), (200, [0, 1]), (201, [0, 1, 2])],
)
async def test_pride_page_count_is_the_ceiling_of_count_over_100(count, pages):
    served: list[int] = []
    entries = [
        {
            "fileName": f"f{i}.raw",
            "fileSizeBytes": i,
            "publicFileLocations": [
                {"name": "FTP Protocol", "value": f"ftp://ftp.pride.ebi.ac.uk/p/f{i}.raw"}
            ],
        }
        for i in range(count)
    ]

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/files/count"):
            return httpx.Response(200, json=count)
        page = int(request.url.params["page"])
        served.append(page)
        return httpx.Response(200, json=entries[page * 100 : (page + 1) * 100])

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        files = await pride.files(client, "PXD000001")
    assert served == pages
    assert len(files) == count
    assert sum(f.size or 0 for f in files) == count * (count - 1) // 2


def test_osf_cursor_and_search_window_boundary():
    raw = base64.urlsafe_b64decode(osf._cursor(10, 9990))
    # SHARE writes an uncounted total as the JSON token Infinity; Python reads it back.
    assert raw == b'["OC", 10, Infinity, 9990]'
    assert json.loads(raw) == ["OC", 10, math.inf, 9990]


async def test_osf_search_refuses_a_page_ending_past_the_window_and_sends_the_last_one():
    sent: list[dict[str, str]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        sent.append(dict(request.url.params))
        return httpx.Response(200, json={"data": [], "meta": {"total": 10000}})

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        with pytest.raises(ValidationError, match="offset 9991"):
            await osf.search(client, "q", size=10, offset=9991)
        assert sent == []  # refused before any request
        # Positive control: the page ending exactly at record 10,000 is asked for.
        assert await osf.search(client, "q", size=10, offset=9990) == (10000, [])
    assert len(sent) == 1 and sent[0]["page[size]"] == "10"
    cursor = json.loads(base64.urlsafe_b64decode(sent[0]["page[cursor]"]))
    assert cursor == ["OC", 10, math.inf, 9990]


# --- health: seconds -> milliseconds ------------------------------------------------------


async def test_health_latency_is_elapsed_seconds_times_1000(monkeypatch):
    ticks = iter([1000.0, 1002.5])
    monkeypatch.setattr(health, "time", SimpleNamespace(monotonic=lambda: next(ticks)))

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={})

    target = health._Target("https://up.test/", dict, lambda body: None)
    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        r = await health._probe_one(client, "zenodo", target)
    assert r == {"name": "zenodo", "status": "up", "latency_ms": 2500, "detail": None}


# --- duckquery: Decimal null percentage, real DuckDB SUMMARIZE ---------------------------------------


def test_summary_row_coerces_decimal_and_keeps_none():
    row = {
        "column_name": "c",
        "column_type": "DOUBLE",
        "null_percentage": Decimal("33.33"),
        "approx_unique": 3,
        "min": 1.5,
        "max": None,
        "avg": Decimal("2.25"),
        "std": None,
        "q25": 1,
        "q50": 2,
        "q75": 3,
    }
    out = duckquery._normalize_summary_row(row)
    assert out["null_percentage"] == 33.33 and type(out["null_percentage"]) is float
    assert out["approx_unique"] == 3 and out["min"] == "1.5" and out["max"] is None
    assert out["avg"] == "2.25"
    assert (
        duckquery._normalize_summary_row({**row, "null_percentage": None})["null_percentage"]
        is None
    )


def test_summarize_null_percentage_is_exact_from_real_duckdb():
    """The profile ``run_peek`` returns, computed by DuckDB's own ``SUMMARIZE`` over an
    in-memory table (``run_peek`` itself needs the httpfs extension, a download)."""
    duckdb = pytest.importorskip("duckdb")
    con = duckdb.connect(database=":memory:")
    try:
        # 4 rows: `v` has one null (25 %), `k` none; 3 rows in 3 of 7 null is 42.857... %.
        con.execute(
            "CREATE TABLE data AS SELECT * FROM (VALUES (1, 1.5), (2, NULL), (3, 2.5), (4, 3.5)) t(k, v)"
        )
        rel = con.execute(duckquery._SUMMARIZE)
        raw = duckquery._records([d[0] for d in rel.description], rel.fetchall())
        assert con.execute(duckquery._ROW_COUNT).fetchone()[0] == 4
        con.execute(
            "CREATE OR REPLACE TABLE data AS SELECT * FROM range(7) r(i), LATERAL (SELECT CASE WHEN i < 3 THEN NULL ELSE i END AS x)"
        )
        rel = con.execute(duckquery._SUMMARIZE)
        thirds = duckquery._records([d[0] for d in rel.description], rel.fetchall())
    finally:
        con.close()
    cols = {c["column_name"]: c for c in map(duckquery._normalize_summary_row, raw)}
    assert cols["v"]["null_percentage"] == 25.0
    assert cols["k"]["null_percentage"] == 0.0
    assert cols["v"]["avg"] == "2.5"  # (1.5 + 2.5 + 3.5) / 3, nulls not counted as 0
    x = {c["column_name"]: c for c in map(duckquery._normalize_summary_row, thirds)}["x"]
    # DuckDB rounds the percentage to two places (a DECIMAL); the float keeps them.
    assert x["null_percentage"] == 42.86 and x["approx_unique"] == 4


# --- fetch: the byte budget at its boundary ---------------------------------------------


async def test_fetch_budget_allows_exactly_the_cap_and_refuses_one_byte_more():
    b = fetch._Budget(remaining=10, force=False, cap=10)
    await b.debit(4, "a")
    await b.debit(6, "a")  # lands exactly on the cap
    assert await b.headroom() == 0
    with pytest.raises(FetchTooLargeError, match="exceeded max_bytes while fetching b"):
        await b.debit(1, "b")
    assert await b.headroom() == 0  # a refused debit takes nothing
    forced = fetch._Budget(remaining=1, force=True, cap=1)
    await forced.debit(5, "c")
    assert await forced.headroom() == -4


async def test_fetch_refuses_a_declared_total_one_byte_over_max_bytes(tmp_path):
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, content=b"x" * 5)

    res = DataResource(
        id="zenodo:1",
        source="zenodo",
        kind="dataset",
        title="t",
        files=[
            FileEntry(name="a.bin", size=6, url="https://h.test/a.bin"),
            FileEntry(name="b.bin", size=5, url="https://h.test/b.bin"),
        ],
    )
    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        with pytest.raises(FetchTooLargeError, match="total 11 bytes exceed max_bytes=10"):
            await fetch.fetch_files(client, res, dest=str(tmp_path / "over"), max_bytes=10)
        # Positive control: at exactly max_bytes the declared check passes and the
        # stream budget, debited by the bytes actually read (5 + 5), allows both.
        res.files[0].size = 5
        out = await fetch.fetch_files(client, res, dest=str(tmp_path / "at"), max_bytes=10)
    assert out.bytes == 10 and len(out.paths) == 2
