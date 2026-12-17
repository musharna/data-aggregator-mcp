"""Boundary values at the public entry points: zero, one, the maximum and one past it,
empty collections, very long strings, NaN/inf, and negative numbers.

Each test pairs its edge with the legitimate value beside it (the positive control), and
asserts exact values. A bug found here is kept as a ``strict`` xfail whose ``raises``
names the failure it reproduces, so the test turns red the day the bug is fixed (then
drop the mark) and cannot pass by failing for some other reason.

No test here reaches the network: adapters are replaced by in-process fakes, HTTP goes
through ``httpx.MockTransport`` or pytest-httpx (which refuses any unregistered request),
and tabular files are local ``file://`` URLs.
"""

from __future__ import annotations

import io
import json
import math
import zipfile
from pathlib import Path

import httpx
import pytest

from data_aggregator_mcp import (
    _relevance,
    archive,
    embeddings,
    fetch,
    llm,
    models,
    operate,
    query_understanding,
    router,
    server,
)
from data_aggregator_mcp.errors import FetchTooLargeError, NotFoundError, ValidationError
from data_aggregator_mcp.models import Creator, DataResource, FileEntry

needs_operate = pytest.mark.skipif(
    not operate.OPERATE_AVAILABLE, reason="needs the [operate] extra (duckdb + pyarrow)"
)


def _rec(i: int, *, year: int | None = None, source: str = "zenodo") -> DataResource:
    return DataResource(
        id=f"{source}:{i}", source=source, kind="dataset", title=f"record {i}", year=year
    )


def _fake_zenodo(monkeypatch, recs: list[DataResource]) -> list[dict]:
    """Replace Zenodo's search with one serving ``recs``; return the log of its calls."""
    calls: list[dict] = []

    async def search(client, query, *, size=10, offset=0, **kw):
        calls.append({"size": size, "offset": offset, **kw})
        return len(recs), recs[offset : offset + max(size, 0)]

    monkeypatch.setattr(router.zenodo, "search", search)
    return calls


# --- search: the page size -------------------------------------------------------------


@pytest.mark.parametrize("size", [1, 50])
async def test_search_page_emits_exactly_size_hits_at_both_ends_of_the_range(
    monkeypatch, size
) -> None:
    """1 and 50 are the tool schema's bounds; 60 held records, so a page is never short
    because the source ran out."""
    _fake_zenodo(monkeypatch, [_rec(i) for i in range(60)])
    page = await router.search_page(None, query="record", size=size, sources=["zenodo"])
    assert [r.id for r in page.results] == [f"zenodo:{i}" for i in range(size)]
    assert page.next_cursor is not None
    assert "page_size" not in page.errors


@pytest.mark.xfail(
    strict=True,
    raises=pytest.fail.Exception,
    reason="router.search_page never checks size: 0 is an empty success, -1 returns "
    "every fetched hit, and both are sent to every adapter",
)
@pytest.mark.parametrize("size", [0, -1])
async def test_search_page_refuses_a_size_below_one_before_any_adapter_runs(
    monkeypatch, size
) -> None:
    calls = _fake_zenodo(monkeypatch, [_rec(i) for i in range(30)])
    # Positive control: the smallest legitimate page is one hit.
    page = await router.search_page(None, query="record", size=1, sources=["zenodo"])
    assert [r.id for r in page.results] == ["zenodo:0"]
    calls.clear()

    with pytest.raises(ValidationError, match="size"):
        await router.search_page(None, query="record", size=size, sources=["zenodo"])
    assert calls == []


@pytest.mark.xfail(
    strict=True,
    raises=AssertionError,
    reason="the search CLI passes --size 0 to every adapter; zenodo.search divides by it "
    "and the CLI reports 'every source failed' (ZeroDivisionError) as an outage",
)
def test_search_cli_refuses_size_zero_as_a_caller_error(monkeypatch, capsys, httpx_mock) -> None:
    """``httpx_mock`` refuses any request, so the real adapter cannot reach Zenodo."""
    real_search = router.zenodo.search

    async def search(client, query, *, size=10, offset=0, **kw):
        if size < 1:  # the real adapter, which fails before it sends anything
            return await real_search(client, query, size=size, offset=offset, **kw)
        return 1, [_rec(7)]

    monkeypatch.setattr(router.zenodo, "search", search)
    # Positive control: a legitimate size prints the hit and exits 0.
    server._run_search_cli(["record", "--size", "1", "--sources", "zenodo"])
    out = capsys.readouterr()
    assert [r["id"] for r in json.loads(out.out)] == ["zenodo:7"]

    with pytest.raises(SystemExit) as exc:
        server._run_search_cli(["record", "--size", "0", "--sources", "zenodo"])
    err = capsys.readouterr().err
    assert exc.value.code not in (0, None)
    assert "ZeroDivisionError" not in err
    assert "size" in err


# --- search: the year range ------------------------------------------------------------


async def test_year_bounds_are_inclusive_at_both_ends(monkeypatch) -> None:
    _fake_zenodo(monkeypatch, [_rec(i, year=2015 + i) for i in range(10)])
    page = await router.search_page(
        None,
        query="record",
        size=10,
        sources=["zenodo"],
        published_after=2019,
        published_before=2021,
    )
    assert [r.year for r in page.results] == [2019, 2020, 2021]
    one = await router.search_page(
        None,
        query="record",
        size=10,
        sources=["zenodo"],
        published_after=2020,
        published_before=2020,
    )
    assert [r.year for r in one.results] == [2020]


def test_a_record_without_a_year_fails_any_year_bound_and_passes_none() -> None:
    undated = _rec(1)
    assert router._passes_filters(undated, {}) is True
    assert router._passes_filters(undated, {"published_after": 0}) is False
    assert router._passes_filters(_rec(2, year=0), {"published_after": 0}) is True
    assert router._passes_filters(_rec(3, year=-1), {"published_after": 0}) is False


@pytest.mark.xfail(
    strict=True,
    raises=AssertionError,
    reason="published_after > published_before fans out, drops every hit and returns an "
    "empty page with errors={} (query_understanding sorts its own years for this reason)",
)
async def test_an_inverted_year_range_is_not_a_silent_empty_success(monkeypatch) -> None:
    calls = _fake_zenodo(monkeypatch, [_rec(i, year=2015 + i) for i in range(10)])
    # Positive control: the same bounds in order.
    page = await router.search_page(
        None,
        query="record",
        size=10,
        sources=["zenodo"],
        published_after=2019,
        published_before=2021,
    )
    assert [r.year for r in page.results] == [2019, 2020, 2021]
    calls.clear()

    # Either fix is acceptable: refuse before the fan-out, or read the bounds in order.
    try:
        page = await router.search_page(
            None,
            query="record",
            size=10,
            sources=["zenodo"],
            published_after=2021,
            published_before=2019,
        )
    except ValidationError as exc:
        assert "published_after" in str(exc)
        assert calls == []
    else:
        assert [r.year for r in page.results] == [2019, 2020, 2021]


# --- relate: 2..10 ids -----------------------------------------------------------------


@pytest.mark.parametrize("count", [0, 1, 11])
async def test_relate_refuses_an_id_count_outside_two_to_ten(monkeypatch, count) -> None:
    resolved: list[str] = []

    async def resolve(client, rid):
        resolved.append(rid)
        return _rec(int(rid.partition(":")[2]))

    monkeypatch.setattr(router, "resolve", resolve)
    for ok in (2, 10):  # positive control: both ends of the range relate
        out = await router.relate(None, [f"zenodo:{i}" for i in range(ok)])
        assert out.resolved == [f"zenodo:{i}" for i in range(ok)]
        assert out.errors == {}
    resolved.clear()

    with pytest.raises(ValidationError) as exc:
        await router.relate(None, [f"zenodo:{i}" for i in range(count)])
    expected = "at most 10 ids; got 11" if count > 10 else "needs at least 2 ids"
    assert expected in str(exc.value)
    assert resolved == []


async def test_relate_with_one_id_given_twice_reports_both_slots(monkeypatch) -> None:
    async def resolve(client, rid):
        if rid == "zenodo:bad":
            raise ValueError("no such record")
        return _rec(1)

    monkeypatch.setattr(router, "resolve", resolve)
    ok = await router.relate(None, ["zenodo:1", "zenodo:1"])
    assert ok.resolved == ["zenodo:1", "zenodo:1"]
    assert ok.input_ids == ["zenodo:1", "zenodo:1"]
    bad = await router.relate(None, ["zenodo:1", "zenodo:bad"])
    assert bad.resolved == ["zenodo:1"]
    assert bad.errors == {"zenodo:bad": "ValueError: no such record"}
    assert bad.note == "fewer than 2 ids resolved (1); need 2+ to compare"


# --- operate: the row count ------------------------------------------------------------


def _csv_resource(tmp_path: Path, name: str, body: bytes) -> DataResource:
    path = tmp_path / name
    path.write_bytes(body)
    return DataResource(
        id="zenodo:1",
        source="zenodo",
        kind="dataset",
        title="t",
        files=[FileEntry(name=name, url=path.as_uri())],
    )


@pytest.fixture
def serve(monkeypatch):
    resolved: list[str] = []

    def install(resource: DataResource) -> list[str]:
        async def resolve(client, rid):
            resolved.append(rid)
            return resource

        monkeypatch.setattr(router, "resolve", resolve)
        monkeypatch.setenv("DATA_AGGREGATOR_MCP_ALLOW_FILE_URLS", "1")
        return resolved

    return install


@needs_operate
@pytest.mark.parametrize("n", [0, -1, True, 1.5, None])
async def test_operate_refuses_a_row_count_below_one_before_resolving(tmp_path, serve, n) -> None:
    resolved = serve(_csv_resource(tmp_path, "t.csv", b"a\n1\n2\n"))
    good = await operate.run(None, "zenodo:1", "preview", n=1)  # positive control
    assert good["rows"] == [{"a": "1"}]
    resolved.clear()

    with pytest.raises(ValidationError) as exc:
        await operate.run(None, "zenodo:1", "preview", n=n)
    assert str(exc.value) == f"[ValidationError] n must be a positive integer; got {n!r}"
    assert resolved == []


@needs_operate
@pytest.mark.parametrize(("n", "rows"), [(999, 999), (1000, 1000), (1001, 1000), (10**9, 1000)])
async def test_operate_caps_rows_at_row_cap(tmp_path, serve, n, rows) -> None:
    body = b"a\n" + b"".join(b"%d\n" % i for i in range(1500))
    serve(_csv_resource(tmp_path, "t.csv", body))
    out = await operate.run(None, "zenodo:1", "preview", n=n)
    assert len(out["rows"]) == rows
    assert out["rows"][-1] == {"a": str(rows - 1)}
    assert "truncated" not in out


@needs_operate
@pytest.mark.parametrize(
    ("body", "columns", "rows"),
    [
        (b"", [], []),
        (b"a,b\n", ["a", "b"], []),
        (b"a,b\n1,2", ["a", "b"], [{"a": "1", "b": "2"}]),  # no final line break
        (b"\xef\xbb\xbfa,b\n1,2\n", ["a", "b"], [{"a": "1", "b": "2"}]),  # UTF-8 BOM
    ],
)
async def test_preview_of_an_empty_header_only_or_one_row_csv(
    tmp_path, serve, body, columns, rows
) -> None:
    serve(_csv_resource(tmp_path, "t.csv", body))
    out = await operate.run(None, "zenodo:1", "preview", n=5)
    assert [c["name"] for c in out["columns"]] == columns
    assert out["rows"] == rows
    assert "truncated" not in out
    schema = await operate.run(None, "zenodo:1", "schema")
    assert [c["name"] for c in schema["columns"]] == columns


@needs_operate
def test_csv_preview_at_the_exact_edge_of_the_sniff_window(tmp_path, monkeypatch) -> None:
    from data_aggregator_mcp import tabular

    monkeypatch.setattr(tabular, "_CSV_SNIFF_BYTES", 12)
    exact = tmp_path / "exact.csv"
    exact.write_bytes(b"a\n11\n22\n33\n")  # 11 bytes: the whole file fits
    out = tabular._preview_csv(exact.as_uri(), "exact.csv", 10)
    assert out["rows"] == [{"a": "11"}, {"a": "22"}, {"a": "33"}]
    assert "truncated" not in out

    over = tmp_path / "over.csv"
    over.write_bytes(b"a\n11\n22\n33\n44\n")  # 14 bytes: the window ends inside "44"
    out = tabular._preview_csv(over.as_uri(), "over.csv", 10)
    assert out["rows"] == [{"a": "11"}, {"a": "22"}, {"a": "33"}]
    assert out["truncated"] is True
    # Asking for exactly the rows the window holds whole is a full page, not a cut one.
    out = tabular._preview_csv(over.as_uri(), "over.csv", 3)
    assert out["rows"] == [{"a": "11"}, {"a": "22"}, {"a": "33"}]
    assert "truncated" not in out


@needs_operate
@pytest.mark.parametrize(
    ("n", "rows"), [(1, [0]), (3, [0, 1, 2]), (10, list(range(10))), (11, list(range(10)))]
)
def test_parquet_preview_reads_across_row_groups(tmp_path, n, rows) -> None:
    import pyarrow as pa
    import pyarrow.parquet as pq

    from data_aggregator_mcp import tabular

    path = tmp_path / "rg.parquet"
    pq.write_table(pa.table({"x": list(range(10))}), path, row_group_size=2)
    assert pq.ParquetFile(path).metadata.num_row_groups == 5
    out = tabular._preview_parquet(path.as_uri(), n)
    assert [r["x"] for r in out["rows"]] == rows
    assert out["row_estimate"] == 10

    empty = tmp_path / "empty.parquet"
    pq.write_table(pa.table({"x": pa.array([], pa.int64())}), empty)
    assert tabular._preview_parquet(empty.as_uri(), n)["rows"] == []


def test_result_byte_cap_keeps_a_row_landing_exactly_on_the_cap(monkeypatch) -> None:
    rows = [{"a": "x" * 10}, {"a": "y" * 10}]
    one = len(json.dumps(rows[0]).encode())
    monkeypatch.setattr(operate, "RESULT_BYTE_CAP", 2 * one)
    out = operate._cap_result_bytes({"rows": list(rows)})
    assert out == {"rows": rows}
    monkeypatch.setattr(operate, "RESULT_BYTE_CAP", 2 * one - 1)
    out = operate._cap_result_bytes({"rows": list(rows)})
    assert out == {"rows": rows[:1], "truncated": True}
    monkeypatch.setattr(operate, "RESULT_BYTE_CAP", one - 1)
    out = operate._cap_result_bytes({"rows": list(rows)})
    assert out == {"rows": [], "truncated": True}
    assert operate._cap_result_bytes({"rows": []}) == {"rows": []}
    assert operate._cap_result_bytes({"columns": []}) == {"columns": []}


# --- fetch: the byte ceiling and the file name -----------------------------------------


def _fetch_client(bodies: dict[str, bytes]) -> httpx.AsyncClient:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, content=bodies[str(request.url)])

    return httpx.AsyncClient(transport=httpx.MockTransport(handler))


def _fetchable(*files: FileEntry) -> DataResource:
    return DataResource(
        id="zenodo:1", source="zenodo", kind="dataset", title="t", files=list(files)
    )


@pytest.mark.parametrize("declared", [5, None])
async def test_max_bytes_admits_exactly_the_ceiling_and_refuses_one_byte_less(
    tmp_path, declared
) -> None:
    """With a declared size the refusal comes before the download; without one the
    stream is counted. Either way 5 bytes fit max_bytes=5 and not max_bytes=4."""
    url = "https://files.example/f.bin"
    res = _fetchable(FileEntry(name="f.bin", url=url, size=declared))
    async with _fetch_client({url: b"12345"}) as client:
        out = await fetch.fetch_files(client, res, dest=str(tmp_path / "ok"), max_bytes=5)
        assert out.bytes == 5
        assert Path(out.paths[0]).read_bytes() == b"12345"
        with pytest.raises(FetchTooLargeError) as exc:
            await fetch.fetch_files(client, res, dest=str(tmp_path / "no"), max_bytes=4)
    expected = (
        "selected files total 5 bytes exceed max_bytes=4"
        if declared
        else "stream exceeded max_bytes while fetching f.bin"
    )
    assert expected in str(exc.value)
    assert list((tmp_path / "no").rglob("f.bin")) == []


async def test_max_bytes_zero_admits_an_empty_file_and_negative_refuses(tmp_path) -> None:
    url = "https://files.example/empty.txt"
    res = _fetchable(FileEntry(name="empty.txt", url=url, size=0))
    async with _fetch_client({url: b""}) as client:
        out = await fetch.fetch_files(client, res, dest=str(tmp_path / "a"), max_bytes=0)
        assert out.bytes == 0
        assert Path(out.paths[0]).read_bytes() == b""
        with pytest.raises(FetchTooLargeError, match="exceed max_bytes=-1"):
            await fetch.fetch_files(client, res, dest=str(tmp_path / "b"), max_bytes=-1)


async def test_a_record_with_no_files_fails_loud(tmp_path) -> None:
    async with _fetch_client({}) as client:
        with pytest.raises(NotFoundError) as exc:
            await fetch.fetch_files(client, _fetchable(), dest=str(tmp_path))
    assert type(exc.value) is NotFoundError
    assert str(exc.value).startswith("[NotFoundError] zenodo:1 lists no downloadable files")


@pytest.mark.xfail(
    strict=True,
    raises=OSError,
    reason="fetch writes an uploader-named file under its own name: a name over 255 bytes "
    "(86 CJK characters) raises a raw 'File name too long' and aborts every sibling file",
)
async def test_a_file_name_longer_than_the_filesystem_allows_does_not_abort_the_fetch(
    tmp_path,
) -> None:
    bodies = {"https://files.example/long": b"long", "https://files.example/ok": b"ok"}

    def record(name: str) -> DataResource:
        return _fetchable(
            FileEntry(name=name, url="https://files.example/long", size=4),
            FileEntry(name="ok.txt", url="https://files.example/ok", size=2),
        )

    async with _fetch_client(bodies) as client:
        # Positive control: 85 three-byte characters are 255 bytes, the most one name holds.
        fits = "日" * 85
        out = await fetch.fetch_files(client, record(fits), dest=str(tmp_path / "fits"))
        assert sorted(Path(p).name for p in out.paths) == sorted([fits, "ok.txt"])

        out = await fetch.fetch_files(client, record("日" * 86), dest=str(tmp_path / "long"))
    names = [Path(p).name for p in out.paths]
    assert "ok.txt" in names
    # The long file is either written under a name the filesystem holds, or skipped by name.
    assert len(names) == 2 or out.skipped == ["日" * 86]
    assert all(len(n.encode()) <= 255 for n in names)


def _zip(members: dict[str, bytes]) -> bytes:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        for name, data in members.items():
            zf.writestr(name, data)
    return buf.getvalue()


def test_extraction_ceiling_admits_exactly_max_bytes(tmp_path) -> None:
    path = tmp_path / "a.zip"
    path.write_bytes(_zip({"x.txt": b"12345", "y.txt": b"67890", "empty.txt": b""}))
    out = archive.extract_archive(path, tmp_path / "ok", max_bytes=10)
    assert sorted(p.name for p in out) == ["empty.txt", "x.txt", "y.txt"]
    assert (tmp_path / "ok" / "y.txt").read_bytes() == b"67890"

    with pytest.raises(FetchTooLargeError, match="extracted size exceeds max_bytes=9 for a.zip"):
        archive.extract_archive(path, tmp_path / "no", max_bytes=9)
    assert [p for p in (tmp_path / "no").rglob("*") if p.is_file()] == []


# --- the search-hit form: list and description limits ---------------------------------


def test_compact_cuts_a_list_one_past_its_limit_and_keeps_one_at_it() -> None:
    at = DataResource(
        id="zenodo:1",
        source="zenodo",
        kind="dataset",
        title="t",
        creators=[Creator(name=f"c{i}") for i in range(3)],
        subjects=[f"s{i}" for i in range(5)],
        description="d" * models.SEARCH_DESC_LIMIT,
    )
    kept = models.compact(at)
    assert [c.name for c in kept.creators] == ["c0", "c1", "c2"]
    assert kept.subjects == at.subjects
    assert kept.description == at.description
    assert kept.truncated == {}

    over = at.model_copy(
        update={
            "creators": [Creator(name=f"c{i}") for i in range(4)],
            "subjects": [f"s{i}" for i in range(6)],
            "description": "d" * models.SEARCH_DESC_LIMIT + "e",
        }
    )
    cut = models.compact(over)
    assert [c.name for c in cut.creators] == ["c0", "c1", "c2"]
    assert cut.subjects == [f"s{i}" for i in range(5)]
    assert cut.description == "d" * models.SEARCH_DESC_LIMIT
    assert cut.truncated == {
        "creators": "first 3 of 4 in this search hit; resolve for all",
        "subjects": "first 5 of 6 in this search hit; resolve for all",
    }
    assert models.compact(cut) == cut  # idempotent


def test_dense_drops_only_null_and_empty_containers() -> None:
    value = {"zero": 0, "false": False, "empty": "", "none": None, "list": [], "dict": {},
             "nested": {"inner": [], "kept": [0, None, {}]}}  # fmt: skip
    assert models.dense(value) == {
        "zero": 0,
        "false": False,
        "empty": "",
        "nested": {"kept": [0, None, {}]},
    }


# --- year parsing ----------------------------------------------------------------------


@pytest.mark.parametrize(
    ("vals", "year"),
    [
        (("2020-01-02",), 2020),
        (("0000",), 0),
        (("202",), None),
        (("",), None),
        ((None, "abcd", "1999-12"), 1999),
        ((), None),
    ],
)
def test_year_from_reads_the_first_leading_four_digit_year(vals, year) -> None:
    assert models.year_from(*vals) == year


@pytest.mark.xfail(
    strict=True,
    raises=ValueError,
    reason="models.year_from tests str.isdigit() then calls int(): superscript digits "
    "('²020') pass the first and fail the second, so one upstream date crashes the adapter",
)
def test_year_from_skips_digits_int_cannot_read() -> None:
    assert models.year_from("2019-05-01") == 2019  # positive control
    assert models.year_from("²020-05-01", "2019-05-01") == 2019


# --- LLM answers: NaN, inf and integers too large for a float ---------------------------


@pytest.mark.parametrize(
    ("value", "expected"),
    [
        (0, 0.0),
        (1, 1.0),
        (-0.5, 0.0),
        (1.5, 1.0),
        (0.25, 0.25),
        ("0.75", 0.75),
        (math.nan, None),
        (math.inf, None),
        (-math.inf, None),
        ("nan", None),
        ("1e999", None),
        (True, None),
        (10**308, 1.0),
    ],
)
def test_clean_float_clamps_finite_numbers_and_drops_the_rest(value, expected) -> None:
    assert query_understanding._clean_float(value) == expected


@pytest.mark.parametrize(
    ("value", "expected"),
    [(2020, 2020), (2020.9, 2020), (" 2020 ", 2020), (math.nan, None), (math.inf, None),
     (False, None), ("", None), ("2020.5", None), (-1, -1), ("9" * 5000, None)],
)  # fmt: skip
def test_clean_int_never_raises_at_the_edges(value, expected) -> None:
    assert query_understanding._clean_int(value) == expected


def _llm_answers(monkeypatch, content: str) -> None:
    monkeypatch.setattr(llm, "_config", lambda: ("http://llm.example", None, "m"))

    async def complete_json(client, *, system, user):
        return llm._parse_object(content)

    monkeypatch.setattr(llm, "complete_json", complete_json)


@pytest.mark.xfail(
    strict=True,
    raises=OverflowError,
    reason="query_understanding._clean_float calls float() on an int JSON parsed "
    "unbounded: confidence=10**400 raises OverflowError out of rewrite into search",
)
async def test_rewrite_survives_a_confidence_too_large_for_a_float(monkeypatch) -> None:
    _llm_answers(monkeypatch, '{"keyword_core": "x", "confidence": 1' + "0" * 300 + "}")
    ok, why = await query_understanding.rewrite(None, "q")  # positive control: 10**300 fits
    assert (ok.keyword_core, ok.confidence, why) == ("x", 1.0, None)

    _llm_answers(monkeypatch, '{"keyword_core": "x", "confidence": 1' + "0" * 400 + "}")
    out, why = await query_understanding.rewrite(None, "q")
    assert out is not None, why
    assert out.keyword_core == "x"
    assert out.confidence in (None, 1.0)


async def test_rewrite_orders_reversed_years_and_reads_a_nan_confidence_as_none(
    monkeypatch,
) -> None:
    _llm_answers(
        monkeypatch,
        '{"keyword_core": " x ", "year_min": 2018, "year_max": 2016, "confidence": NaN}',
    )
    out, why = await query_understanding.rewrite(None, "q")
    assert why is None
    assert (out.keyword_core, out.year_min, out.year_max, out.confidence) == (
        "x",
        2016,
        2018,
        None,
    )
    _llm_answers(monkeypatch, '{"keyword_core": "   ", "year_min": Infinity}')
    assert await query_understanding.rewrite(None, "q") == (
        None,
        "the rewrite held nothing usable",
    )


# --- semantic ranking: zero vectors and float extremes ---------------------------------


def test_cosine_rank_edges_of_an_ordinary_vector() -> None:
    assert embeddings.cosine_rank([1.0, 0.0], []) == []
    assert embeddings.cosine_rank([1.0, 0.0], [[0.0, 1.0], [1.0, 0.0]]) == [1, 0]
    # A zero query names no direction: the upstream order stands.
    assert embeddings.cosine_rank([0.0, 0.0], [[0.0, 1.0], [1.0, 0.0]]) == [0, 1]
    # A zero candidate scores as an opposite vector does (-1), and the tie keeps the
    # upstream order: it does not climb above the opposite one listed before it.
    assert embeddings.cosine_rank([1.0, 0.0], [[0.0, 0.0], [-1.0, 0.0], [1.0, 0.0]]) == [2, 0, 1]
    assert embeddings.cosine_rank([1.0, 0.0], [[-1.0, 0.0], [0.0, 0.0], [1.0, 0.0]]) == [2, 0, 1]


@pytest.mark.xfail(
    strict=True,
    raises=AssertionError,
    reason="embeddings.cosine_rank squares components: finite vectors _is_vector accepts "
    "(1e155, 1e-170) overflow to inf or underflow to 0 and the best match ranks last",
)
@pytest.mark.parametrize("scale", [1e155, 1e200, 1e-170])
def test_cosine_rank_is_the_same_at_any_scale_a_vector_can_take(scale) -> None:
    candidates = [[0.0, 1.0], [1.0, 0.0]]
    assert embeddings.cosine_rank([1.0, 0.0], candidates) == [1, 0]  # positive control
    assert embeddings._is_vector([scale, 0.0])
    assert embeddings.cosine_rank([scale, 0.0], candidates) == [1, 0]


# --- query text: empty, lone marks, and the longest strings ----------------------------


@pytest.mark.parametrize(
    ("query", "expected"),
    [
        ("", ("", [])),
        ('"', ("", ['"'])),
        ("(", ("", ["("])),
        (")", ("", [")"])),
        ("()", ("()", [])),
        ('""', ('""', [])),
        ('a "b', ("a b", ['"'])),
        ('"a" "b', ('"a" b', ['"'])),  # an odd count drops the LAST quote
        ('\\"a', ('\\"a', [])),
        ('"a)" (b', ('"a)" b', ["("])),
    ],
)
def test_balance_query_at_its_smallest_inputs(query, expected) -> None:
    assert _relevance.balance_query(query) == expected


def test_query_helpers_on_an_empty_and_a_very_long_query() -> None:
    assert _relevance.query_terms("") == []
    assert _relevance.query_phrase("") == ""
    assert _relevance.with_plurals("") == ""
    assert _relevance.title_clause("", "title") is None
    assert _relevance.any_word("") is None
    long = " ".join(f"w{i}" for i in range(5000))
    terms = _relevance.query_terms(long)
    assert len(terms) == 5000
    assert terms[0] == "w0"
    assert terms[-1] == "w4999"
    assert _relevance.balance_query(long) == (long, [])
    tiers = _relevance.MatchTiers("", [])
    assert tiers.score(_rec(1)) == (0, 0, 0, 0)
    assert tiers.names_every_term(_rec(1)) is False
