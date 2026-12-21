"""Work-count guards for the hot paths: requests, lock-file slots, Range reads, bytes and
adapter calls, counted and bounded. Never milliseconds; no live network (MockTransport,
or real listeners on 127.0.0.1 where the boundary is a real HTTP read by pyarrow).

The defects this audit found were strict xfails until their fixes; none is left here. A
positive control raises ``ControlFailed`` (not an ``AssertionError``), so a control that
broke is told apart from the bound the test is about.

Seen to fail: each former xfail was run on the unfixed code and failed on its bound.
The other guards were each seen to fail against a local, uncommitted mutation of the
line they guard (named in each docstring), then the source was restored.
"""

from __future__ import annotations

import asyncio
import contextlib
import io
from collections import Counter
from pathlib import Path

import httpx
import pytest

from data_aggregator_mcp import (
    _http,
    _ratelimit,
    datacite,
    fetch,
    query_understanding,
    router,
    taxonomy,
)
from data_aggregator_mcp.errors import FetchTooLargeError, UpstreamUnavailableError
from data_aggregator_mcp.models import DataResource, FileEntry


class ControlFailed(Exception):
    """A positive control did not hold: the test proves nothing, so it must not xfail."""


def control(ok: bool, what: str) -> None:
    if not ok:
        raise ControlFailed(what)


# --- shared fakes ---------------------------------------------------------------------

_EUTILS = "eutils.ncbi.nlm.nih.gov"


def _taxa_xml(taxid: int, name: str) -> str:
    return (
        f"<TaxaSet><Taxon><TaxId>{taxid}</TaxId><ScientificName>{name}</ScientificName>"
        "<Lineage>cellular organisms; Eukaryota; Metazoa</Lineage></Taxon></TaxaSet>"
    )


class _Ncbi:
    """NCBI esearch/efetch for taxonomy, counting each endpoint. One taxid per name."""

    TAXA = {"homo sapiens": (9606, "Homo sapiens"), "mus musculus": (10090, "Mus musculus")}

    def __init__(self, status: int = 200) -> None:
        self.status = status
        self.calls: Counter[str] = Counter()
        self._by_id = {str(t): (t, n) for t, n in self.TAXA.values()}

    def __call__(self, request: httpx.Request) -> httpx.Response:
        assert request.url.host == _EUTILS, f"unexpected host {request.url}"
        endpoint = request.url.path.rsplit("/", 1)[-1]
        self.calls[endpoint] += 1
        if self.status != 200:
            return httpx.Response(self.status, text="refused")
        if endpoint == "esearch.fcgi":
            term = request.url.params["term"].lower()
            hit = next((str(t) for k, (t, _n) in self.TAXA.items() if f'"{k}"' in term), None)
            return httpx.Response(
                200,
                json={"esearchresult": {"count": "1" if hit else "0", "idlist": [hit] * bool(hit)}},
            )
        taxid, name = self._by_id[request.url.params["id"]]
        return httpx.Response(200, text=_taxa_xml(taxid, name))


# Bound at import: a test that patches ``asyncio.sleep`` to count backoffs must not count
# the fake limiter's yield as one.
_yield = asyncio.sleep


@pytest.fixture
def acquires(monkeypatch: pytest.MonkeyPatch) -> Counter[str]:
    """Count every rate-limiter token by bucket, and spend no time: the NCBI schedule
    paces at 2/s in real time, which a counting test must not wait on. It still yields to
    the loop once, as the real one always does (the NCBI slot is claimed in a thread):
    a fake that never suspends runs a gather's tasks one after another and hides every
    race between them."""
    spent: Counter[str] = Counter()

    async def acquire(service: str, url: str) -> None:
        spent[_ratelimit._bucket_for(service, url)] += 1
        await _yield(0)

    monkeypatch.setattr(_ratelimit, "acquire", acquire)
    return spent


class _Adapter:
    """A plain search adapter (no title/deposit/fill streams, no pushdown) whose calls are
    recorded as ``(query, size, offset)``."""

    def __init__(self, records: list[DataResource], total: int) -> None:
        self.records, self.total = records, total
        self.calls: list[tuple[str, int, int]] = []

    async def search(
        self, client: httpx.AsyncClient, query: str, *, size: int, offset: int = 0
    ) -> tuple[int, list[DataResource]]:
        self.calls.append((query, size, offset))
        return self.total, self.records[offset : offset + size]


def _rec(i: int, **kw) -> DataResource:
    return DataResource(id=f"fake:{i}", source="fake", kind="dataset", title=f"coral {i}", **kw)


# --- 1. taxon enrichment of a search page ---------------------------------------------


async def test_a_page_of_hits_naming_one_organism_costs_one_taxon_lookup(
    monkeypatch: pytest.MonkeyPatch, acquires: Counter[str]
) -> None:
    adapter = _Adapter([_rec(i, organism=["Homo sapiens"]) for i in range(6)], total=6)
    monkeypatch.setitem(router._ADAPTERS, "fake", adapter)
    ncbi = _Ncbi()
    async with httpx.AsyncClient(transport=httpx.MockTransport(ncbi)) as client:
        page = await router.search_page(client, query="coral", sources=["fake"], size=10)
    control(len(page.results) == 6, f"page holds {len(page.results)} hits, not 6")
    control(
        all([t.taxid for t in r.taxa] == [9606] for r in page.results),
        "a hit was not enriched with taxid 9606",
    )
    control("taxonomy" not in page.errors, f"taxonomy failed: {page.errors}")
    assert dict(ncbi.calls) == {"esearch.fcgi": 1, "efetch.fcgi": 1}
    assert acquires["ncbi"] == 2


async def test_sequential_taxon_lookups_of_one_name_cost_one_round_trip(
    acquires: Counter[str],
) -> None:
    """The cache path the concurrent case misses: spellings of one name looked up one
    after another cost one esearch + one efetch; a second name costs its own pair.
    Seen to fail with ``_CACHE.set(key, info)`` removed (3 + 3)."""
    ncbi = _Ncbi()
    async with httpx.AsyncClient(transport=httpx.MockTransport(ncbi)) as client:
        for name in ("Homo sapiens", "homo sapiens", "  HOMO SAPIENS "):
            info = await taxonomy.resolve_taxon(client, name)
            assert info is not None and info.taxid == 9606
        assert dict(ncbi.calls) == {"esearch.fcgi": 1, "efetch.fcgi": 1}
        # One record naming the organism twice enriches without another request.
        one = _rec(0, organism=["Homo sapiens", "homo sapiens"])
        (enriched,) = await router._enrich(client, [one], {})
        assert [t.taxid for t in enriched.taxa] == [9606]
        assert dict(ncbi.calls) == {"esearch.fcgi": 1, "efetch.fcgi": 1}
        # Positive control: a name not yet seen does go upstream.
        mouse = await taxonomy.resolve_taxon(client, "Mus musculus")
    assert mouse is not None and mouse.taxid == 10090
    assert dict(ncbi.calls) == {"esearch.fcgi": 2, "efetch.fcgi": 2}
    assert acquires == Counter({"ncbi": 4})


# --- 2. the machine-wide NCBI schedule ------------------------------------------------


async def _claims(path: Path, n: int, *, processes: int = 1) -> list[float]:
    """``n`` NCBI acquisitions at one frozen instant, alternating over ``processes``
    schedules sharing ``path`` (each server process opens its own); the wait each got,
    in claim order. A frozen clock is the gather: a page's claims land within
    milliseconds, long before the first slot passes."""
    rate = 3.0 * _ratelimit._NCBI_HEADROOM  # keyless: 2 a second
    t0 = 1000.0
    pending: list[float] = []

    async def sleep(dt: float) -> None:
        pending.append(dt)

    schedules = [
        _ratelimit.SharedSchedule(path, rate, now=lambda: t0, sleep=sleep) for _ in range(processes)
    ]
    waits: list[float] = []
    for i in range(n):
        before = len(pending)
        await schedules[i % processes].acquire()
        waits.append(pending[-1] if len(pending) > before else 0.0)
    return waits


async def test_a_queue_of_60_ncbi_requests_is_spaced_half_a_second_apart(tmp_path: Path) -> None:
    """60 requests at once (two sessions' pages of 30 organisms) wait 0, 0.5, ... 29.5 s:
    no two share a second's budget of 2. Seen to fail with ``1.0 / self.rate`` replaced
    by ``0.0`` in ``_claim`` (every wait 0)."""
    waits = await _claims(tmp_path / "ncbi.schedule", 60, processes=2)
    assert waits == [0.5 * k for k in range(60)]
    assert float((tmp_path / "ncbi.schedule").read_bytes()) == 1000.0 + 30.0


async def test_a_deep_ncbi_queue_never_sends_more_than_two_requests_a_second(
    tmp_path: Path,
) -> None:
    # Two sessions, each enriching a page of 35 distinct organisms: 70 esearch claims.
    waits = await _claims(tmp_path / "ncbi.schedule", 70, processes=2)
    control(
        waits[:61] == [0.5 * k for k in range(61)],
        f"the first 61 claims are not 0.5 s apart: {waits[:61]}",
    )
    first_second = sum(w < 1.0 for w in waits)
    assert first_second == 2, f"{first_second} requests in the first second: {waits}"
    assert waits == [0.5 * k for k in range(70)]


# --- 3/4. remote Parquet preview through operate --------------------------------------


def _parquet(columns: int, rows: int, row_group: int) -> bytes:
    """A Parquet file of int columns ``c0..``; skips where the [operate] extra is absent."""
    pa = pytest.importorskip("pyarrow")
    pq = pytest.importorskip("pyarrow.parquet")
    table = pa.table({f"c{i}": list(range(rows)) for i in range(columns)})
    out = io.BytesIO()
    pq.write_table(table, out, row_group_size=row_group)
    return out.getvalue()


def _bytes_served(hits: list[tuple[str, str, str | None]], size: int) -> int:
    """Body bytes the listener sent: each Range GET clipped at the end of the file, a GET
    without Range the whole file, HEAD nothing."""
    total = 0
    for method, _path, rng in hits:
        if method != "GET":
            continue
        if rng is None:
            total += size
            continue
        first, last = (int(x) for x in rng.removeprefix("bytes=").split("-"))
        total += max(0, min(last, size - 1) - first + 1)
    return total


async def test_a_parquet_preview_costs_a_few_requests_however_wide_the_file() -> None:
    """The column chunks of the first rows' row groups are read together, not one request
    each. Seen to fail with ``pre_buffer`` left out of ``tabular._preview_parquet`` (302
    Range GETs for the wide file, and 5 requests instead of 3 for the narrow one)."""
    from data_aggregator_mcp import tabular
    from tests._listeners import listener, serve

    narrow = _parquet(columns=3, rows=10, row_group=10)
    wide = _parquet(columns=300, rows=2000, row_group=500)
    with listener() as host:
        host.routes["/narrow.parquet"] = serve(narrow)
        host.routes["/wide.parquet"] = serve(wide)
        out = await tabular.preview(host.url("/narrow.parquet"), "narrow.parquet", n=5)
        control([r["c0"] for r in out["rows"]] == [0, 1, 2, 3, 4], f"narrow rows: {out['rows']}")
        # A HEAD, the footer read (here the whole 3-column file) and one GET for the row
        # group's three column chunks together.
        control(len(host.hits) == 1 + 1 + 1, f"narrow preview hits: {host.hits}")
        host.hits.clear()
        out = await tabular.preview(host.url("/wide.parquet"), "wide.parquet", n=5)
        control(len(out["columns"]) == 300, f"{len(out['columns'])} columns, not 300")
        control([r["c299"] for r in out["rows"]] == [0, 1, 2, 3, 4], "wide rows wrong")
        gets = [h for h in host.hits if h[0] == "GET"]
    # Footer (one or two reads, as the schema op costs) plus the row group's data in one.
    assert len(gets) <= 3, f"{len(gets)} Range GETs for 5 rows"


async def test_a_parquet_preview_reads_no_row_group_past_its_first_rows() -> None:
    """Joining the column chunks' reads must not widen them: of four row groups, a
    preview of 5 rows reads the first and the footer. Seen to fail with ``row_groups``
    left out of ``iter_batches`` in ``tabular._preview_parquet`` (every row group was
    buffered: 3,370,511 bytes against 958,811)."""
    pq = pytest.importorskip("pyarrow.parquet")
    from data_aggregator_mcp import tabular
    from tests._listeners import listener, serve

    wide = _parquet(columns=300, rows=2000, row_group=500)
    meta = pq.ParquetFile(io.BytesIO(wide)).metadata
    control(meta.num_row_groups == 4, f"{meta.num_row_groups} row groups, not 4")
    footer = int.from_bytes(wide[-8:-4], "little") + 8
    start = meta.row_group(1).column(0)
    second = min(o for o in (start.dictionary_page_offset, start.data_page_offset) if o)
    with listener() as host:
        host.routes["/wide.parquet"] = serve(wide)
        out = await tabular.preview(host.url("/wide.parquet"), "wide.parquet", n=5)
        served = _bytes_served(host.hits, len(wide))
        control([r["c299"] for r in out["rows"]] == [0, 1, 2, 3, 4], f"rows: {out['rows']}")
        assert served <= footer + second, f"preview read {served} bytes for 5 rows"
        host.hits.clear()
        # Positive control: rows that lie in the second group are read from it.
        out = await tabular.preview(host.url("/wide.parquet"), "wide.parquet", n=501)
        assert [r["c299"] for r in out["rows"]] == list(range(501))
        assert _bytes_served(host.hits, len(wide)) > footer + second


async def test_a_parquet_preview_counts_the_gaps_it_reads_through(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """pyarrow 17 left ~94 bytes between one column chunk and the next, in no chunk's
    size, and a read that joins two chunks takes the gap between them too: it counts
    against the ceiling. The fixture is a file pyarrow 17.0.0 wrote (4 columns, 2 row
    groups of 2 rows), since later writers leave no gap. Seen to fail with the gaps left
    out of ``tabular._row_groups_bytes`` (one byte over the ceiling was read)."""
    from data_aggregator_mcp import sourceio, tabular
    from data_aggregator_mcp.errors import OperateNotSupportedError
    from tests._listeners import listener, serve

    body = (Path(__file__).parent / "fixtures" / "pyarrow17_gaps.parquet").read_bytes()
    with listener() as host:
        host.routes["/gaps.parquet"] = serve(body)
        url = host.url("/gaps.parquet")
        out = await tabular.preview(url, "gaps.parquet", n=4)
        control([r["c3"] for r in out["rows"]] == [0, 1, 2, 3], f"rows: {out['rows']}")
        cost = _bytes_served(host.hits, len(body))
        # Positive control: a ceiling of exactly what the preview reads lets it through.
        monkeypatch.setattr(sourceio, "SOURCE_BYTE_CEILING", cost)
        assert await tabular.preview(url, "gaps.parquet", n=4) == out
        host.hits.clear()
        monkeypatch.setattr(sourceio, "SOURCE_BYTE_CEILING", cost - 1)
        with pytest.raises(OperateNotSupportedError, match="over the operate ceiling"):
            await tabular.preview(url, "gaps.parquet", n=4)
        served = _bytes_served(host.hits, len(body))
    assert served < cost, f"preview read {served} bytes before refusing"


async def test_a_parquet_schema_reads_the_footer_only() -> None:
    """The schema op of the same wide file reads only its footer: a HEAD and at most two
    Range GETs, all in the file's last tenth. Seen to fail with ``pf.metadata.num_rows``
    replaced by ``pf.read().num_rows`` in ``_schema_parquet`` (1,202 Range GETs)."""
    from data_aggregator_mcp import tabular
    from tests._listeners import listener, serve

    wide = _parquet(columns=300, rows=2000, row_group=500)
    with listener() as host:
        host.routes["/wide.parquet"] = serve(wide)
        out = await tabular.schema(host.url("/wide.parquet"), "wide.parquet")
        hits = list(host.hits)
    assert out["row_estimate"] == 2000 and len(out["columns"]) == 300  # positive control
    assert hits[0] == ("HEAD", "/wide.parquet", None)
    gets = [h for h in hits if h[0] == "GET"]
    assert 1 <= len(gets) <= 2
    assert _bytes_served(hits, len(wide)) <= len(wide) // 10


async def test_operate_preview_reads_no_more_than_the_operate_ceiling(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from data_aggregator_mcp import operate, sourceio
    from data_aggregator_mcp.errors import OperateNotSupportedError
    from tests._listeners import listener, serve

    ceiling = 50_000
    monkeypatch.setattr(operate, "SOURCE_BYTE_CEILING", ceiling)
    monkeypatch.setattr(sourceio, "SOURCE_BYTE_CEILING", ceiling)
    monkeypatch.setattr(operate, "OPERATE_AVAILABLE", True)
    body = _parquet(columns=40, rows=1000, row_group=1000)  # one row group
    control(len(body) > 4 * ceiling, f"fixture is {len(body)} bytes, too small to show it")
    with listener() as host:
        host.routes["/one.parquet"] = serve(body)
        res = DataResource(
            id="zenodo:1",
            source="zenodo",
            kind="dataset",
            title="t",
            files=[FileEntry(name="one.parquet", url=host.url("/one.parquet"))],
        )

        async def resolve(client: httpx.AsyncClient, rid: str) -> DataResource:
            return res

        monkeypatch.setattr(router, "resolve", resolve)
        async with httpx.AsyncClient() as client:
            # Positive control: head is held to the ceiling before a byte is read.
            try:
                await operate.run(client, "zenodo:1", "head", n=5)
            except OperateNotSupportedError as exc:
                control("over the operate ceiling" in str(exc), f"head refused: {exc}")
            else:
                raise ControlFailed("head of an over-ceiling source was not refused")
            control(host.hits == [("HEAD", "/one.parquet", None)], f"head read: {host.hits}")
            host.hits.clear()
            # A fix may refuse preview too, or read less: either keeps the bound.
            with contextlib.suppress(OperateNotSupportedError):
                await operate.run(client, "zenodo:1", "preview", n=5)
        served = _bytes_served(host.hits, len(body))
    assert served <= ceiling, f"preview read {served} bytes for 5 rows"


async def test_a_parquet_preview_reads_no_footer_longer_than_the_ceiling(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A footer past the first read's tail is read in a second request only when it fits
    the ceiling: the length it claims is checked before that read. Seen to fail with the
    check in ``tabular._read_footer`` removed (the 156,611-byte footer was read, and the
    row-group check refused only after it)."""
    from data_aggregator_mcp import sourceio, tabular
    from data_aggregator_mcp.errors import OperateNotSupportedError
    from tests._listeners import listener, serve

    wide = _parquet(columns=300, rows=2000, row_group=500)  # a footer of ~150 kB
    with listener() as host:
        host.routes["/wide.parquet"] = serve(wide)
        # Positive control: under the default ceiling the same file is previewed.
        out = await tabular.preview(host.url("/wide.parquet"), "wide.parquet", n=2)
        control([r["c299"] for r in out["rows"]] == [0, 1], f"rows: {out['rows']}")
        host.hits.clear()
        ceiling = 20_000
        monkeypatch.setattr(sourceio, "SOURCE_BYTE_CEILING", ceiling)
        with pytest.raises(OperateNotSupportedError, match="over the operate ceiling"):
            await tabular.preview(host.url("/wide.parquet"), "wide.parquet", n=2)
        served = _bytes_served(host.hits, len(wide))
    assert served <= ceiling, f"preview read {served} bytes before refusing"


def test_a_parquet_preview_counts_every_row_group_its_rows_are_read_from(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The first batch is filled across row groups, so a preview of more rows than the
    first group holds reads the next groups too, and all of them count against the
    ceiling. Seen to fail with only the first row group counted (``n=3`` was read)."""
    pq = pytest.importorskip("pyarrow.parquet")
    from data_aggregator_mcp import sourceio, tabular
    from data_aggregator_mcp.errors import OperateNotSupportedError

    path = tmp_path / "rg.parquet"
    path.write_bytes(_parquet(columns=4, rows=6, row_group=2))
    meta = pq.ParquetFile(path).metadata
    group = meta.row_group(0)
    one = sum(group.column(j).total_compressed_size for j in range(group.num_columns))
    control(meta.num_row_groups == 3, f"{meta.num_row_groups} row groups, not 3")
    # The footer's read counts too: here the whole small file, as its tail.
    tail = min(tabular._FOOTER_GUESS, path.stat().st_size)
    monkeypatch.setattr(sourceio, "SOURCE_BYTE_CEILING", tail + one + one // 2)
    # Positive control: the rows of the first group fit the ceiling.
    out = tabular._preview_parquet(path.as_uri(), 2)
    control([r["c0"] for r in out["rows"]] == [0, 1], f"rows: {out['rows']}")
    with pytest.raises(OperateNotSupportedError, match="over the operate ceiling"):
        tabular._preview_parquet(path.as_uri(), 3)


async def test_a_parquet_preview_holds_its_footer_and_row_groups_together_to_the_ceiling(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The footer and the row groups are one preview's reads: a footer and a first row
    group that each fit the ceiling, but not together, are refused before the row groups
    are read. Seen to fail with each checked alone against the whole ceiling (the
    footer and the row group were both read, 297,983 bytes against 223,249)."""
    pq = pytest.importorskip("pyarrow.parquet")
    from data_aggregator_mcp import sourceio, tabular
    from data_aggregator_mcp.errors import OperateNotSupportedError
    from tests._listeners import listener, serve

    body = _parquet(columns=100, rows=3000, row_group=300)
    footer = int.from_bytes(body[-8:-4], "little") + 8
    group = pq.ParquetFile(io.BytesIO(body)).metadata.row_group(0)
    rows = sum(group.column(j).total_compressed_size for j in range(group.num_columns))
    ceiling = max(footer, rows) + min(footer, rows) // 2
    control(footer <= ceiling and rows <= ceiling < footer + rows, f"{footer=} {rows=}")
    with listener() as host:
        host.routes["/t.parquet"] = serve(body)
        # Positive control: under a ceiling the two fit together, the rows are previewed.
        monkeypatch.setattr(sourceio, "SOURCE_BYTE_CEILING", footer + rows)
        out = await tabular.preview(host.url("/t.parquet"), "t.parquet", n=5)
        control([r["c99"] for r in out["rows"]] == [0, 1, 2, 3, 4], f"rows: {out['rows']}")
        host.hits.clear()
        monkeypatch.setattr(sourceio, "SOURCE_BYTE_CEILING", ceiling)
        with pytest.raises(OperateNotSupportedError, match="over the operate ceiling"):
            await tabular.preview(host.url("/t.parquet"), "t.parquet", n=5)
        served = _bytes_served(host.hits, len(body))
    assert served <= ceiling, f"preview read {served} bytes against a ceiling of {ceiling}"


async def test_a_parquet_preview_reads_no_first_tail_longer_than_the_ceiling(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The first read of the footer is the one made before anything is known: under a
    ceiling below its usual 16 KiB it takes only the ceiling's worth. Seen to fail with
    the first read left at 16 KiB (16,384 bytes read against 10,000)."""
    from data_aggregator_mcp import sourceio, tabular
    from data_aggregator_mcp.errors import OperateNotSupportedError
    from tests._listeners import listener, serve

    ceiling = 10_000
    monkeypatch.setattr(sourceio, "SOURCE_BYTE_CEILING", ceiling)
    small = _parquet(columns=3, rows=10, row_group=10)
    big = _parquet(columns=40, rows=1000, row_group=1000)  # a footer of ~7.6 kB
    with listener() as host:
        host.routes["/small.parquet"] = serve(small)
        host.routes["/big.parquet"] = serve(big)
        # Positive control: a file that fits the ceiling is previewed under it.
        out = await tabular.preview(host.url("/small.parquet"), "small.parquet", n=2)
        control([r["c0"] for r in out["rows"]] == [0, 1], f"rows: {out['rows']}")
        host.hits.clear()
        with pytest.raises(OperateNotSupportedError, match="over the operate ceiling"):
            await tabular.preview(host.url("/big.parquet"), "big.parquet", n=2)
        served = _bytes_served(host.hits, len(big))
    assert served <= ceiling, f"preview read {served} bytes against a ceiling of {ceiling}"


# --- 5. multi-query facet expansion ---------------------------------------------------


async def _search_with_organism(
    monkeypatch: pytest.MonkeyPatch, ncbi: _Ncbi, *, multi_query: bool
) -> tuple[router.SearchResult, _Adapter]:
    adapter = _Adapter([_rec(0)], total=1)
    monkeypatch.setitem(router._ADAPTERS, "fake", adapter)

    async def expand(
        client: httpx.AsyncClient, query: str, *, n: int
    ) -> tuple[list[str] | None, str | None]:
        # (variants, why-unavailable), as query_understanding.expand answers.
        return ["reef bleaching", "thermal stress corals", "coral heat tolerance"], None

    monkeypatch.setattr(query_understanding, "expand", expand)
    async with httpx.AsyncClient(transport=httpx.MockTransport(ncbi)) as client:
        page = await router.search_page(
            client,
            query="coral",
            sources=["fake"],
            organism="Homo sapiens",
            multi_query=multi_query,
        )
    return page, adapter


async def test_multi_query_reuses_a_resolved_facet_for_every_variant(
    monkeypatch: pytest.MonkeyPatch, acquires: Counter[str]
) -> None:
    """Four variants, one organism: one esearch + one efetch, and every variant carries
    the expansion. Seen to fail with ``taxonomy._CACHE.set(key, info)`` removed (4 + 4)."""
    ncbi = _Ncbi()
    page, adapter = await _search_with_organism(monkeypatch, ncbi, multi_query=True)
    assert len(adapter.calls) == 4  # positive control: four variants were searched
    assert all('"Homo sapiens"' in q for q, _s, _o in adapter.calls)
    assert dict(ncbi.calls) == {"esearch.fcgi": 1, "efetch.fcgi": 1}
    assert acquires["ncbi"] == 2


async def test_multi_query_asks_a_failing_facet_lookup_once(
    monkeypatch: pytest.MonkeyPatch, acquires: Counter[str]
) -> None:
    # Single query: the failure is reported, at the cost of one esearch (HTTP 400 is not
    # retried, so each lookup is exactly one request).
    single = _Ncbi(status=400)
    page, _ = await _search_with_organism(monkeypatch, single, multi_query=False)
    control("taxonomy" in page.errors, f"single-query errors: {page.errors}")
    control(dict(single.calls) == {"esearch.fcgi": 1}, f"single query: {dict(single.calls)}")
    multi = _Ncbi(status=400)
    page, adapter = await _search_with_organism(monkeypatch, multi, multi_query=True)
    control(len(adapter.calls) == 4, f"{len(adapter.calls)} variant searches, not 4")
    control("taxonomy" in page.errors, f"multi-query errors: {page.errors}")
    assert dict(multi.calls) == {"esearch.fcgi": 1}


# --- passing guards on the request path -----------------------------------------------


async def test_retry_work_per_status_is_bounded_and_every_try_spends_a_token(
    monkeypatch: pytest.MonkeyPatch, acquires: Counter[str]
) -> None:
    """503 forever: exactly max_retries requests, tokens and max_retries - 1 backoffs; a
    404/400 one request, no backoff; a 200 one request. Seen to fail with
    ``retry = attempt < max_retries`` changed to ``<=`` (4 tries)."""
    naps: list[float] = []

    async def nap(dt: float) -> None:
        naps.append(dt)

    monkeypatch.setattr("data_aggregator_mcp._http.asyncio.sleep", nap)
    status = {"/a": 503, "/b": 404, "/c": 400, "/d": 200}
    sent: Counter[str] = Counter()

    def handler(request: httpx.Request) -> httpx.Response:
        sent[request.url.path] += 1
        return httpx.Response(status[request.url.path], json={})

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        with pytest.raises(UpstreamUnavailableError, match=r"exhausted 3 retries"):
            await _http.request_json(client, "GET", "https://u.example/a", service="u", expect=dict)
        assert (sent["/a"], acquires["u.example"], naps) == (3, 3, [1.0, 2.0])
        got = await _http.request_json(
            client, "GET", "https://u.example/b", service="u", expect=dict, not_found_returns=None
        )
        assert got is None
        with pytest.raises(UpstreamUnavailableError, match=r"HTTP 400"):
            await _http.request_json(client, "GET", "https://u.example/c", service="u", expect=dict)
        assert (
            await _http.request_json(client, "GET", "https://u.example/d", service="u", expect=dict)
            == {}
        )
    assert sent == Counter({"/a": 3, "/b": 1, "/c": 1, "/d": 1})
    assert acquires == Counter({"u.example": 6})
    assert naps == [1.0, 2.0]  # nothing after the 503s backed off


async def test_a_search_page_calls_each_stream_once_even_when_the_filter_drops_all(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """One adapter call per stream per page, at the stored offset, whatever the post-filter
    keeps: no refill loop re-asking the upstream. Seen to fail with the cursor's offset
    advance ``base[s.key] + p`` changed to ``base[s.key]`` (page 2 repeats page 1)."""
    adapter = _Adapter([_rec(i, year=2020) for i in range(25)], total=25)
    monkeypatch.setitem(router._ADAPTERS, "fake", adapter)
    async with httpx.AsyncClient(transport=httpx.MockTransport(lambda r: httpx.Response(500))) as c:
        page = await router.search_page(c, query="coral", sources=["fake"], size=10)
        assert [r.id for r in page.results] == [f"fake:{i}" for i in range(10)]
        assert adapter.calls == [("coral", 10, 0)]
        page = await router.search_page(c, cursor=page.next_cursor)
        assert [r.id for r in page.results] == [f"fake:{i}" for i in range(10, 20)]
        assert adapter.calls == [("coral", 10, 0), ("coral", 10, 10)]
        adapter.calls.clear()
        # Every record is filtered out: still one call a page, and the offset advances.
        page = await router.search_page(
            c, query="coral", sources=["fake"], size=10, published_after=2021
        )
        assert page.results == [] and page.next_cursor is not None
        assert adapter.calls == [("coral", 10, 0)]
        page = await router.search_page(c, cursor=page.next_cursor)
        assert page.results == []
        assert adapter.calls == [("coral", 10, 0), ("coral", 10, 10)]


async def test_resolve_spellings_of_one_doi_reach_the_adapter_once(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """``doi:``, ``https://doi.org/``, ``http://dx.doi.org/`` and the bare DOI share one
    resolve-cache entry. Seen to fail with the cache keyed on ``resource_id`` instead of
    ``rid`` (4 calls)."""
    seen: list[str] = []

    async def resolve(client: httpx.AsyncClient, rid: str) -> DataResource:
        seen.append(rid)
        return DataResource(id=f"datacite:{rid}", source="datacite", kind="dataset", title="t")

    monkeypatch.setattr(datacite, "resolve", resolve)
    async with httpx.AsyncClient() as client:
        for spelling in (
            "10.9999/abc",
            "doi:10.9999/abc",
            "https://doi.org/10.9999/abc",
            " http://dx.doi.org/10.9999/abc ",
        ):
            assert (await router.resolve(client, spelling)).id == "datacite:10.9999/abc"
        assert seen == ["10.9999/abc"]
        await router.resolve(client, "10.9999/other")  # positive control: a new DOI
    assert seen == ["10.9999/abc", "10.9999/other"]


# --- passing guards on fetch ----------------------------------------------------------


async def test_fetch_downloads_at_most_four_files_at_once(tmp_path: Path) -> None:
    """Ten files: ten requests, never more than ``_MAX_CONCURRENCY`` (4) in flight. Seen
    to fail with ``asyncio.Semaphore(_MAX_CONCURRENCY)`` replaced by ``Semaphore(100)``
    (peak 10)."""
    state = {"now": 0, "peak": 0}
    paths: list[str] = []

    async def handler(request: httpx.Request) -> httpx.Response:
        state["now"] += 1
        state["peak"] = max(state["peak"], state["now"])
        paths.append(request.url.path)
        for _ in range(5):  # let every other task that can start, start
            await asyncio.sleep(0)
        state["now"] -= 1
        return httpx.Response(200, content=b"x" * 10)

    files = [FileEntry(name=f"f{i}.txt", url=f"https://files.example/f{i}.txt") for i in range(10)]
    res = DataResource(id="zenodo:7", source="zenodo", kind="dataset", title="t", files=files)
    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        out = await fetch.fetch_files(client, res, dest=str(tmp_path))
    assert fetch._MAX_CONCURRENCY == 4
    assert state["peak"] == 4
    assert sorted(paths) == sorted(f"/f{i}.txt" for i in range(10))
    assert out.bytes == 100 and len(out.paths) == 10  # positive control: all written


async def test_fetch_stops_reading_a_body_at_the_first_chunk_past_max_bytes(
    tmp_path: Path,
) -> None:
    """An undeclared 1 MiB body against max_bytes=1000: one 64 KiB chunk is pulled, then
    the fetch is refused and nothing is left on disk; under a budget that fits, all 16
    are. Seen to fail with the ``n > self.remaining`` check in ``_Budget.debit`` removed
    (no refusal)."""
    pulled = Counter[str]()

    def handler(request: httpx.Request) -> httpx.Response:
        async def body():
            for _ in range(16):
                pulled[request.url.path] += 1
                yield b"y" * 65536

        return httpx.Response(200, content=body())

    def resource(rid: str) -> DataResource:
        f = FileEntry(name="big.bin", url=f"https://files.example/{rid}/big.bin")
        return DataResource(
            id=f"zenodo:{rid}", source="zenodo", kind="dataset", title="t", files=[f]
        )

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        with pytest.raises(FetchTooLargeError, match=r"exceeded max_bytes while fetching big\.bin"):
            await fetch.fetch_files(client, resource("8"), dest=str(tmp_path), max_bytes=1000)
        assert pulled == Counter({"/8/big.bin": 1})
        assert [p for p in (tmp_path / "zenodo" / "8").rglob("*") if p.is_file()] == []
        out = await fetch.fetch_files(client, resource("9"), dest=str(tmp_path), max_bytes=2**21)
    assert pulled == Counter({"/8/big.bin": 1, "/9/big.bin": 16})
    assert out.bytes == 2**20
    assert Path(out.paths[0]).stat().st_size == 2**20
