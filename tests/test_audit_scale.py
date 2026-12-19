"""Scale audit: large inputs (many items, long strings, deep nesting).

Every bound here is a COUNT of work done (calls, requests, renames) or a memory peak,
never wall-clock time: a timing bound cannot tell a slow host from a quadratic loop.
Where the code under test could loop without end, the fake upstream or the counting
probe stops it after a fixed budget, so a failure is reported, never a hang.

Tests marked ``xfail(strict=True)`` reproduce a bug found by this audit; each also runs
its positive control (the valid path at a size that works today) before the assertion
that fails. No test touches the network.
"""

from __future__ import annotations

import asyncio
import builtins
import itertools
import json
import tracemalloc
import zipfile
from pathlib import Path

import httpx
import pytest

from data_aggregator_mcp import (
    _cursor,
    _http,
    _merge,
    _mirror,
    _ratelimit,
    _relevance,
    archive,
    biostudies,
    datagov,
    fetch,
    tabular,
)
from data_aggregator_mcp._cache import MISS, TTLCache
from data_aggregator_mcp.errors import (
    FetchTooLargeError,
    UpstreamUnavailableError,
    ValidationError,
)
from data_aggregator_mcp.models import Creator, DataResource, FileEntry
from data_aggregator_mcp.tool_specs import SEARCH_MAX_SIZE
from tests._stack import PARSER_STACK, PAST_THE_PARSER, on_a_thread_with_stack


async def _no_pacing(service: str, url: str) -> None:
    """Stand-in for ``_ratelimit.acquire``: these fakes answer at once, and the request
    COUNT, not the pacing, is what the walk tests bound."""


class _Budget(Exception):
    """Raised by a counting probe once the code under test exceeds its work budget."""


# --- _relevance.balance_query: work linear in the query's length ----------------------


class _CountingInt(int):
    """An index whose equality comparisons are counted: ``x in some_list`` compares
    ``x`` with each element in turn, so the count is the membership tests' work."""

    calls = 0
    budget = 0

    def __eq__(self, other: object) -> bool:
        cls = type(self)
        cls.calls += 1
        if cls.calls > cls.budget:
            raise _Budget(f"more than {cls.budget} index comparisons")
        return int.__eq__(self, other)

    __hash__ = int.__hash__


def _counting_enumerate(iterable, start=0):
    for i, x in builtins.enumerate(iterable, start):
        yield _CountingInt(i), x


def _balance_counted(query: str, budget: int, monkeypatch) -> tuple[tuple[str, list[str]], int]:
    """``balance_query(query)`` with every index it enumerates counted on comparison."""
    _CountingInt.calls, _CountingInt.budget = 0, budget
    # balance_query reads `enumerate` from its module's globals before the builtins.
    monkeypatch.setattr(_relevance, "enumerate", _counting_enumerate, raising=False)
    try:
        return _relevance.balance_query(query), _CountingInt.calls
    finally:
        monkeypatch.delattr(_relevance, "enumerate")


def test_balance_query_without_quotes_does_no_index_comparisons(monkeypatch) -> None:
    """A long query with no quote compares one index: the quote list is empty, so its
    membership tests are free, and the one mark dropped is found in a set, by hash.
    20,000 characters, one unmatched parenthesis."""
    query = "snow leopard " * 1538 + "(x"
    assert len(query) == 19_996
    (balanced, dropped), calls = _balance_counted(query, budget=1, monkeypatch=monkeypatch)
    assert dropped == ["("]
    assert balanced == " ".join(("snow leopard " * 1538 + "x").split())
    assert calls == 1


def test_balance_query_work_is_linear_in_quotes(monkeypatch) -> None:
    # Positive control: one quoted phrase comes back as written, in a handful of
    # comparisons (one per quote position the scan meets).
    (out, dropped), small = _balance_counted('"a b"', budget=50, monkeypatch=monkeypatch)
    assert (out, dropped) == ('"a b"', [])
    assert small <= 4 * len('"a b"')

    # 400 quoted words: 800 quotes in 2,800 characters. The fix (a set of quote
    # positions) costs about one comparison per quote; the list costs ~1,000,000.
    query = '"a" ' * 400 + '"tail'
    budget = 4 * len(query)
    (out, dropped), calls = _balance_counted(query, budget=budget, monkeypatch=monkeypatch)
    assert dropped == ['"']
    assert out == " ".join(('"a" ' * 400 + "tail").split())
    assert calls <= budget


# --- _cursor.decode: a continuation cannot ask for more than a search can ------------


@pytest.mark.xfail(
    strict=True,
    reason="_cursor.decode accepts any positive size, so a crafted cursor pages past "
    "the search tool's 50-hit maximum (a size=10**6 cursor returned 586 hits on one page)",
)
def test_cursor_size_is_capped_at_the_search_maximum() -> None:
    def token(size: int) -> str:
        return _cursor.encode({"q": "x", "size": size, "offsets": {}})

    # Positive control: the largest size a search can mint decodes as minted.
    assert _cursor.decode(token(SEARCH_MAX_SIZE))["size"] == SEARCH_MAX_SIZE
    with pytest.raises(ValidationError, match="size"):
        _cursor.decode(token(SEARCH_MAX_SIZE + 1))


def test_cursor_decode_refuses_more_query_variants_than_a_search_mints() -> None:
    """The one list a cursor caps today: each variant is a fan-out to every source."""
    from data_aggregator_mcp.router import MAX_QUERY_VARIANTS

    base = {"q": "x", "size": 10, "offsets": {}}
    ok = _cursor.encode({**base, "variants": ["x"] * MAX_QUERY_VARIANTS})
    assert _cursor.decode(ok)["variants"] == ["x"] * MAX_QUERY_VARIANTS
    many = _cursor.encode({**base, "variants": ["x"] * 10_000})
    with pytest.raises(ValidationError, match="'variants' must be a list of 1 to 4 strings"):
        _cursor.decode(many)


# --- datagov.search: the cursor walk ends when upstream stops adding records ---------


def _datagov_client(pages: list[list[str]], *, repeat_last: bool) -> tuple[httpx.AsyncClient, list]:
    """A data.gov catalog serving ``pages`` of slugs. With ``repeat_last`` the last page
    is served again, each time with a fresh ``after`` cursor, up to 12 requests in all
    (then an empty page ends any walk, so a missing stop is counted, not hung)."""
    seen: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        n = len(seen)
        if n > 12:
            return httpx.Response(200, json={"results": [], "after": None})
        if n <= len(pages):
            slugs = pages[n - 1]
        elif repeat_last:
            slugs = pages[-1]
        else:
            return httpx.Response(200, json={"results": [], "after": None})
        more = repeat_last or n < len(pages)
        body = {
            "results": [{"slug": s, "dcat": {"title": s}} for s in slugs],
            "after": f"cursor-{n}" if more else None,
        }
        return httpx.Response(200, json=body)

    return httpx.AsyncClient(transport=httpx.MockTransport(handler)), seen


async def test_datagov_walk_reads_each_page_once(monkeypatch) -> None:
    monkeypatch.setattr(_ratelimit, "acquire", _no_pacing)
    pages = [[f"s{i}" for i in range(k, k + 50)] for k in (0, 50)]
    client, seen = _datagov_client(pages, repeat_last=False)
    async with client:
        total, recs = await datagov.search(client, "water", size=10, offset=50)
    assert [r.id for r in recs] == [f"datagov:s{i}" for i in range(50, 60)]
    assert total == 100
    assert len(seen) == 2
    assert [r.url.params.get("after") for r in seen] == [None, "cursor-1"]


@pytest.mark.xfail(
    strict=True,
    reason="datagov.search keeps walking while a page carries an 'after' cursor even "
    "when the page adds no new record, so a repeating upstream is requested forever",
)
async def test_datagov_walk_stops_when_a_page_adds_nothing(monkeypatch) -> None:
    monkeypatch.setattr(_ratelimit, "acquire", _no_pacing)
    first = [f"s{i}" for i in range(50)]

    # Positive control: a walk that fills its window stops at once.
    client, seen = _datagov_client([first], repeat_last=True)
    async with client:
        _, recs = await datagov.search(client, "water", size=10, offset=0)
    assert [r.id for r in recs] == [f"datagov:s{i}" for i in range(10)]
    assert len(seen) == 1

    # The window [50, 60) lies past everything upstream holds, and every later page
    # repeats the first: nothing new can arrive, so a page adding nothing ends the walk.
    client, seen = _datagov_client([first], repeat_last=True)
    async with client:
        _, recs = await datagov.search(client, "water", size=10, offset=50)
    assert recs == []
    assert len(seen) <= 3, f"{len(seen)} requests for a window no page could fill"


# --- fetch._plan_paths: renames linear in the number of entries ----------------------


def _count_renames(monkeypatch, budget: int) -> list[int]:
    calls = [0]
    real = fetch._renamed

    def counted(name: str, basis: str | None, n: int) -> str:
        calls[0] += 1
        if calls[0] > budget:
            raise _Budget(f"more than {budget} renames")
        return real(name, basis, n)

    monkeypatch.setattr(fetch, "_renamed", counted)
    return calls


def test_plan_paths_gives_many_same_named_files_one_rename_each(monkeypatch) -> None:
    """300 files named alike from 300 URLs (cellxgene names files by title): the first
    keeps its name, each other is renamed once, and no two plans collide."""
    calls = _count_renames(monkeypatch, budget=10_000)
    files = [FileEntry(name="Lung.h5ad", url=f"https://h/{i}") for i in range(300)]
    planned = fetch._plan_paths(files)
    assert planned[0].as_posix() == "Lung.h5ad"
    assert len({p.as_posix().lower() for p in planned}) == 300
    assert all(p.name.startswith("Lung~") and p.suffix == ".h5ad" for p in planned[1:])
    assert calls[0] == 299


@pytest.mark.xfail(
    strict=True,
    reason="fetch._plan_paths re-derives a repeated entry's name from n=1 each time, so "
    "k identical manifest entries (same name and URL) cost k*(k-1)/2 renames",
)
def test_plan_paths_renames_repeated_entries_linearly(monkeypatch) -> None:
    calls = _count_renames(monkeypatch, budget=10_000)
    # Positive control: two identical entries cost one rename and plan two paths.
    twice = fetch._plan_paths([FileEntry(name="x.csv", url="https://h/x.csv")] * 2)
    assert [p.as_posix() for p in twice][0] == "x.csv"
    assert len({p.as_posix() for p in twice}) == 2
    assert calls[0] == 1

    calls[0] = 0
    repeated = [FileEntry(name="x.csv", url="https://h/x.csv")] * 300
    planned = fetch._plan_paths(repeated)
    assert len({p.as_posix() for p in planned}) == 300
    assert calls[0] <= 2 * 300, f"{calls[0]} renames for 300 entries"


# --- archive.extract_archive: many members, long chains of directories --------------


def _zip(path: Path, members: dict[str, bytes]) -> Path:
    with zipfile.ZipFile(path, "w") as zf:
        for name, data in members.items():
            zf.writestr(name, data)
    return path


def test_extract_archive_writes_thousands_of_members(tmp_path: Path) -> None:
    members = {f"d{i % 10}/m{i:04d}.txt": b"0123456789" for i in range(2000)}
    z = _zip(tmp_path / "many.zip", members)
    out = archive.extract_archive(z, tmp_path / "out", max_bytes=20_000)
    root = (tmp_path / "out").resolve()
    assert sorted(p.relative_to(root).as_posix() for p in out) == sorted(members)
    assert all(p.read_bytes() == b"0123456789" for p in out)


def test_extract_archive_budget_over_many_small_members_removes_every_member(
    tmp_path: Path,
) -> None:
    """The byte budget counts across members: 2,000 members of 10 bytes exceed 19,995
    on the last one, and every member already written is removed."""
    members = {f"m{i:04d}.txt": b"0123456789" for i in range(2000)}
    z = _zip(tmp_path / "many.zip", members)
    dest = tmp_path / "out"
    with pytest.raises(FetchTooLargeError, match="max_bytes=19995 for many.zip"):
        archive.extract_archive(z, dest, max_bytes=19_995)
    assert [p for p in dest.rglob("*") if p.is_file()] == []
    # Positive control: at the exact total the same archive extracts whole.
    assert len(archive.extract_archive(z, tmp_path / "ok", max_bytes=20_000)) == 2000


def test_extract_archive_member_deep_in_directories(tmp_path: Path) -> None:
    shallow = "a/" * 100 + "f.txt"
    deep = "a/" * 1200 + "f.txt"  # 2,405 characters: a legal path on Linux
    # Positive control: 100 directories deep extracts.
    z = _zip(tmp_path / "shallow.zip", {shallow: b"hi"})
    [only] = archive.extract_archive(z, tmp_path / "s", max_bytes=10)
    assert only.read_bytes() == b"hi"
    assert only == (tmp_path / "s").resolve() / shallow

    z = _zip(tmp_path / "deep.zip", {deep: b"hi"})
    try:
        out = archive.extract_archive(z, tmp_path / "d", max_bytes=10)
    except UpstreamUnavailableError as exc:  # a refusal naming the archive is a fix too
        assert "deep.zip" in str(exc)
    else:
        assert [p.read_bytes() for p in out] == [b"hi"]
        assert out == [(tmp_path / "d").resolve() / deep]
        # Taken down level by level: before Python 3.13, shutil.rmtree recurses once per
        # level, so pytest's cleanup of this tmp_path in a later session would raise
        # RecursionError on 3.11 and 3.12.
        out[0].unlink()
        for level in out[0].parents:
            if level == (tmp_path / "d").resolve():
                break
            level.rmdir()


@pytest.mark.xfail(
    strict=True,
    reason="fetch._download_one creates a file's directories with the recursive "
    "Path.mkdir, so a manifest name 1,200 directories deep raises a bare RecursionError",
)
async def test_fetch_file_deep_in_directories(tmp_path: Path) -> None:
    served: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        served.append(request.url.path)
        return httpx.Response(200, content=b"hi")

    def record(name: str) -> DataResource:
        return DataResource(
            id="zenodo:1",
            source="zenodo",
            kind="dataset",
            title="t",
            files=[FileEntry(name=name, url="https://files.example/f")],
        )

    shallow = "a/" * 100 + "f.txt"
    deep = "a/" * 1200 + "f.txt"
    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        # Positive control: 100 directories deep downloads.
        got = await fetch.fetch_files(client, record(shallow), dest=str(tmp_path / "s"))
        assert got.paths == [str(tmp_path / "s" / "zenodo" / "1" / shallow)]
        assert Path(got.paths[0]).read_bytes() == b"hi"
        try:
            got = await fetch.fetch_files(client, record(deep), dest=str(tmp_path / "d"))
        except (UpstreamUnavailableError, ValidationError) as exc:  # a refusal is a fix too
            assert "f.txt" in str(exc)
        else:
            assert got.paths == [str(tmp_path / "d" / "zenodo" / "1" / deep)]
            assert Path(got.paths[0]).read_bytes() == b"hi"


# --- _http.request_json: a deeply nested body is an unparseable body ----------------


def _json_client(body: str) -> httpx.AsyncClient:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200, content=body.encode(), headers={"Content-Type": "application/json"}
        )

    return httpx.AsyncClient(transport=httpx.MockTransport(handler))


def test_request_json_deeply_nested_body_is_an_upstream_failure(monkeypatch) -> None:
    """The parse runs on an 8 MB stack (``tests._stack``): from Python 3.14 the JSON
    parser's depth is the C stack's, and CI's unlimited stack reads 200,000 levels."""
    monkeypatch.setattr(_ratelimit, "acquire", _no_pacing)

    async def get(body: str):
        async with _json_client(body) as client:
            return await _http.request_json(
                client,
                "GET",
                "https://api.example/x",
                service="Probe",
                expect=list,
                max_retries=1,
            )

    def run(body: str):
        return on_a_thread_with_stack(PARSER_STACK, lambda: asyncio.run(get(body)))

    # Positive controls: 500 levels parse to their exact value, and a body that is not
    # JSON at all is the service's unparseable 200.
    assert run("[" * 500 + "]" * 500) == json.loads("[" * 500 + "]" * 500)
    with pytest.raises(UpstreamUnavailableError, match="Probe returned an unparseable 200"):
        run("[")

    deep = "[" * PAST_THE_PARSER + "]" * PAST_THE_PARSER
    with pytest.raises(UpstreamUnavailableError, match="Probe returned an unparseable 200"):
        run(deep)


# --- biostudies: subsections nested past the interpreter's recursion limit ----------


def _nested_section(depth: int) -> dict:
    """A study section whose one file sits ``depth`` subsections down."""
    node: dict = {"type": "leaf", "files": [{"path": "deep.txt", "size": 2}]}
    for _ in range(depth):
        node = {"type": "Section", "subsections": [node]}
    return node


@pytest.mark.xfail(
    strict=True,
    reason="biostudies._iter_subsections recurses once per list and per subsection, so "
    "a study nested 1,500 subsections deep raises RecursionError instead of its files",
)
def test_biostudies_collects_files_at_any_depth() -> None:
    # Positive control: 100 subsections deep, the file is found.
    [f] = biostudies._collect_files(_nested_section(100), "S-BSST1")
    assert (f.name, f.size, f.url) == (
        "deep.txt",
        2,
        "https://www.ebi.ac.uk/biostudies/files/S-BSST1/deep.txt",
    )
    files = biostudies._collect_files(_nested_section(1500), "S-BSST1")
    assert [(f.name, f.size) for f in files] == [("deep.txt", 2)]


def test_biostudies_collects_thousands_of_flat_files() -> None:
    """Files as lists of lists, 5,000 of them plus one repeated in a subsection: each
    path comes back once, carrying the first entry's size."""
    rows = [[{"path": f"f{i:04d}.txt", "size": i}] for i in range(5000)]
    section = {"files": rows, "subsections": [{"files": [{"path": "f0000.txt"}]}]}
    files = biostudies._collect_files(section, "S-BSST1")
    assert len(files) == 5000
    assert {f.name for f in files} == {f"f{i:04d}.txt" for i in range(5000)}
    assert sorted(f.size for f in files) == list(range(5000))


# --- pure helpers at scale: exact results over many items ---------------------------


def test_interleave_many_lists_round_robins_by_rank() -> None:
    lists = [[(n, r) for r in range(n % 7)] for n in range(500)]
    out = _merge.interleave(lists)
    assert len(out) == sum(n % 7 for n in range(500)) == 1494
    assert out == sorted(out, key=lambda t: (t[1], t[0]))
    assert out[:3] == [(1, 0), (2, 0), (3, 0)]


def test_query_terms_of_a_long_pasted_abstract_are_deduplicated_in_order() -> None:
    words = [f"w{i % 300}" for i in range(6000)]
    query = " ".join([*words, "AND", "the", '"snow leopard"'])
    assert _relevance.query_terms(query) == [f"w{i}" for i in range(300)] + ["snow leopard"]


def test_holding_words_over_many_items_counts_exactly() -> None:
    """30,000 items over a period of 15: a{i%3} and b{i%5}."""
    items = [f" a{i % 3} b{i % 5} " for i in range(30_000)]
    held = _relevance.holding_words(items, _relevance._names, ["a0", "b0"])
    assert held == [" a0 b0 "] * 2000  # i % 15 == 0
    some = _relevance.holding_words(items, _relevance._names, ["a1", "b2"], some_words=True)
    # Exactly one of the two words: b2 alone in 2 of every 15 items, a1 alone in 4. The
    # rarer word's items come first, each group in its original order.
    only_b2 = [it for it in items if " b2 " in it and " a1 " not in it]
    only_a1 = [it for it in items if " a1 " in it and " b2 " not in it]
    assert (len(only_b2), len(only_a1)) == (4000, 8000)
    assert some == only_b2 + only_a1


def test_ttl_cache_holds_at_most_maxsize_entries() -> None:
    clock = itertools.count()
    cache = TTLCache(maxsize=4096, ttl=1e12, now=lambda: float(next(clock)))
    for i in range(40_960):
        cache.set(i, i)
    assert len(cache._data) == 4096
    assert cache.get(40_960 - 4096 - 1) is MISS  # the newest evicted
    assert cache.get(40_960 - 4096) == 40_960 - 4096  # the oldest kept
    # A read refreshes: the key just read survives the next eviction, its neighbour not.
    cache.set(-1, -1)
    assert cache.get(40_960 - 4096) == 40_960 - 4096
    assert cache.get(40_960 - 4096 + 1) is MISS


def test_collapse_mirrors_folds_one_wide_group() -> None:
    """300 records of two sources sharing one fingerprint: each source's
    representative folds into the survivor; the other records stay hits."""
    recs = [
        DataResource(
            id=f"{src}:{i}",
            source=src,
            kind="dataset",
            title="Snow leopard survey",
            creators=[Creator(name="Singh, Apoorv")],
            year=2020,
            doi=f"10.1/{i}" if src == "zenodo" else None,
        )
        for i in range(300)
        for src in ["zenodo" if i % 2 else "dryad"]
    ]
    out = _mirror.collapse_mirrors(recs)
    assert len(out) == 299
    survivor = out[0]
    assert survivor.id == "zenodo:1"
    assert [(m.source, m.id) for m in survivor.mirrors] == [("dryad", "dryad:0")]
    assert [r.id for r in out[1:]] == [r.id for r in recs[2:]]


# --- tabular: a preview of a large file reads only its sniff window ------------------


def test_csv_preview_of_a_large_file_reads_a_bounded_window(tmp_path: Path) -> None:
    """A 4 MB CSV: preview and schema read the 64 kB window, never the file. Measured
    as the peak memory allocated while each runs, against a bound far under the file."""
    row = "1,alpha,2.5\n"
    big = tmp_path / "big.csv"
    big.write_text("id,name,score\n" + row * 350_000)
    assert big.stat().st_size > 4_000_000
    # Warm up outside the measurement: open_source imports fsspec on first use.
    tabular._schema_csv(str(big), "big.csv")

    tracemalloc.start()
    try:
        tracemalloc.reset_peak()
        preview = tabular._preview_csv(str(big), "big.csv", 3)
        _, preview_peak = tracemalloc.get_traced_memory()
        tracemalloc.reset_peak()
        schema = tabular._schema_csv(str(big), "big.csv")
        _, schema_peak = tracemalloc.get_traced_memory()
    finally:
        tracemalloc.stop()
    assert preview["rows"] == [{"id": "1", "name": "alpha", "score": "2.5"}] * 3
    assert [c["name"] for c in preview["columns"]] == ["id", "name", "score"]
    assert "truncated" not in preview
    assert [c["name"] for c in schema["columns"]] == ["id", "name", "score"]
    assert preview_peak < 1_000_000, preview_peak
    assert schema_peak < 1_000_000, schema_peak
