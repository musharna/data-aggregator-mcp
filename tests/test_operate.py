# tests/test_operate.py
import json
import os
import pathlib

import httpx
import pytest

# The operate end-to-end tests exercise the [operate] engines (duckdb/pyarrow/
# fsspec). Skip cleanly in a base-only env rather than failing at runtime.
pytest.importorskip("duckdb")
pytest.importorskip("pyarrow")
pytest.importorskip("fsspec")

from data_aggregator_mcp import operate, router
from data_aggregator_mcp.errors import OperateNotSupportedError, ValidationError
from data_aggregator_mcp.models import DataResource, FileEntry

FX = pathlib.Path(__file__).parent / "fixtures"
PARQUET_URL = (FX / "sample.parquet").as_uri()


def test_operate_available_is_bool():
    assert isinstance(operate.OPERATE_AVAILABLE, bool)


def test_missing_extra_message_names_the_extra():
    assert "data-aggregator-mcp[operate]" in operate.MISSING_EXTRA_MSG


def _res(files):
    return DataResource(id="zenodo:1", source="zenodo", kind="dataset", title="t", files=files)


@pytest.fixture
def patch_resolve(monkeypatch):
    def _install(resource):
        async def fake_resolve(client, rid):
            return resource

        monkeypatch.setattr(router, "resolve", fake_resolve)
        monkeypatch.setattr(operate, "OPERATE_AVAILABLE", True)
        # Fixture URLs are local file:// paths; allow them through the scheme gate.
        monkeypatch.setenv("DATA_AGGREGATOR_MCP_ALLOW_FILE_URLS", "1")

    return _install


@pytest.mark.asyncio
async def test_sql_op_end_to_end(patch_resolve):
    patch_resolve(_res([FileEntry(name="sample.parquet", url=PARQUET_URL)]))
    async with httpx.AsyncClient() as c:
        out = await operate.run(c, "zenodo:1", "sql", query="SELECT name FROM data WHERE temp > 30")
    assert {r["name"] for r in out["rows"]} == {"b", "c"}
    assert out["file"] == "sample.parquet" and out["op"] == "sql"


@pytest.mark.asyncio
async def test_result_byte_cap_trims_wide_results(patch_resolve, monkeypatch):
    # The row cap bounds count; RESULT_BYTE_CAP bounds total bytes. With a tiny
    # cap, a multi-row result is trimmed and flagged truncated.
    patch_resolve(_res([FileEntry(name="sample.parquet", url=PARQUET_URL)]))
    monkeypatch.setattr(operate, "RESULT_BYTE_CAP", 40)
    async with httpx.AsyncClient() as c:
        out = await operate.run(c, "zenodo:1", "sql", query="SELECT * FROM data")
    assert out["truncated"] is True
    assert 0 < len(out["rows"]) < 3  # at least one kept, not all three


@pytest.mark.asyncio
async def test_single_operable_file_auto_selected(patch_resolve):
    patch_resolve(_res([FileEntry(name="sample.parquet", url=PARQUET_URL)]))
    async with httpx.AsyncClient() as c:
        out = await operate.run(c, "zenodo:1", "schema")
    assert {col["name"] for col in out["columns"]} == {"id", "name", "temp"}


@pytest.mark.asyncio
async def test_ambiguous_files_require_file_param(patch_resolve):
    patch_resolve(
        _res(
            [
                FileEntry(name="a.parquet", url=PARQUET_URL),
                FileEntry(name="b.parquet", url=PARQUET_URL),
            ]
        )
    )
    async with httpx.AsyncClient() as c:
        with pytest.raises(OperateNotSupportedError):
            await operate.run(c, "zenodo:1", "schema")


@pytest.mark.asyncio
async def test_non_tabular_file_fails_loud(patch_resolve):
    patch_resolve(_res([FileEntry(name="img.png", url="https://h/img.png")]))
    async with httpx.AsyncClient() as c:
        with pytest.raises(OperateNotSupportedError):
            await operate.run(c, "zenodo:1", "schema")


@pytest.mark.asyncio
async def test_sql_without_query_rejected(patch_resolve):
    patch_resolve(_res([FileEntry(name="sample.parquet", url=PARQUET_URL)]))
    async with httpx.AsyncClient() as c:
        with pytest.raises(ValidationError):
            await operate.run(c, "zenodo:1", "sql")


@pytest.mark.asyncio
async def test_unknown_op_rejected(patch_resolve):
    patch_resolve(_res([FileEntry(name="sample.parquet", url=PARQUET_URL)]))
    async with httpx.AsyncClient() as c:
        with pytest.raises(ValidationError):
            await operate.run(c, "zenodo:1", "describe")


@pytest.mark.asyncio
async def test_source_over_ceiling_rejected(patch_resolve, monkeypatch):
    # head/sql load the whole file into RAM; an oversized source must fail loud, not OOM.
    patch_resolve(_res([FileEntry(name="sample.parquet", url=PARQUET_URL)]))
    monkeypatch.setattr(operate, "SOURCE_BYTE_CEILING", 10)  # fixture is ~1KB > 10
    async with httpx.AsyncClient() as c:
        with pytest.raises(OperateNotSupportedError):
            await operate.run(c, "zenodo:1", "sql", query="SELECT * FROM data")


@pytest.mark.asyncio
async def test_peek_op_end_to_end(patch_resolve):
    patch_resolve(_res([FileEntry(name="sample.parquet", url=PARQUET_URL)]))
    async with httpx.AsyncClient() as c:
        out = await operate.run(c, "zenodo:1", "peek")
    assert out["file"] == "sample.parquet" and out["op"] == "peek"
    assert out["row_count"] == 3
    cols = {col["column_name"]: col for col in out["columns"]}
    assert set(cols) == {"id", "name", "temp"}
    # honesty contract surfaces through the integration boundary unchanged.
    assert isinstance(cols["temp"]["null_percentage"], float)
    assert "approx_unique" in cols["temp"]
    assert all("count" not in col for col in out["columns"])


@pytest.mark.asyncio
async def test_peek_non_tabular_file_fails_loud(patch_resolve):
    patch_resolve(_res([FileEntry(name="img.png", url="https://h/img.png")]))
    async with httpx.AsyncClient() as c:
        with pytest.raises(OperateNotSupportedError):
            await operate.run(c, "zenodo:1", "peek")


@pytest.mark.asyncio
async def test_peek_source_over_ceiling_rejected(patch_resolve, monkeypatch):
    # peek's SUMMARIZE scans the whole materialized table, so it is size-gated like head/sql.
    patch_resolve(_res([FileEntry(name="sample.parquet", url=PARQUET_URL)]))
    monkeypatch.setattr(operate, "SOURCE_BYTE_CEILING", 10)  # fixture is ~1KB > 10
    async with httpx.AsyncClient() as c:
        with pytest.raises(OperateNotSupportedError):
            await operate.run(c, "zenodo:1", "peek")


def test_operate_tool_enum_agrees_with_modes():
    # Guard against op-enum / OPERATE_MODES drift (the source of "tool advertises an op the
    # dispatcher rejects" bugs). The server tool enum must equal OPERATE_MODES exactly.
    from data_aggregator_mcp import server

    tool = next(t for t in server.TOOLS if t.name == "operate")
    enum = tool.input_schema["properties"]["op"]["enum"]
    assert "peek" in enum
    assert "peek" in operate.OPERATE_MODES
    assert set(enum) == set(operate.OPERATE_MODES)


@pytest.mark.asyncio
async def test_schema_op_not_size_gated(patch_resolve, monkeypatch):
    # schema/preview use the footer/sniff (no full load), so the ceiling must NOT block them.
    patch_resolve(_res([FileEntry(name="sample.parquet", url=PARQUET_URL)]))
    monkeypatch.setattr(operate, "SOURCE_BYTE_CEILING", 10)
    async with httpx.AsyncClient() as c:
        out = await operate.run(c, "zenodo:1", "schema")
    assert "columns" in out


# --- Fix 4: URL scheme allowlist for operate paths ---------------------------


@pytest.mark.asyncio
async def test_file_scheme_url_blocked_without_env_var(monkeypatch):
    """A file:// URL must be rejected with OperateNotSupportedError unless the
    DATA_AGGREGATOR_MCP_ALLOW_FILE_URLS env var is set to '1'. Uses raw monkeypatching
    (not patch_resolve) so we control the env var without the fixture overriding it."""
    monkeypatch.delenv("DATA_AGGREGATOR_MCP_ALLOW_FILE_URLS", raising=False)
    monkeypatch.setattr(operate, "OPERATE_AVAILABLE", True)

    async def fake_resolve(client, rid):
        return _res([FileEntry(name="secrets.parquet", url="file:///home/user/.ssh/id_rsa")])

    monkeypatch.setattr(router, "resolve", fake_resolve)
    async with httpx.AsyncClient() as c:
        with pytest.raises(OperateNotSupportedError, match="file://"):
            await operate.run(c, "zenodo:1", "schema")


@pytest.mark.asyncio
async def test_file_scheme_url_allowed_with_env_var(patch_resolve, monkeypatch):
    """With DATA_AGGREGATOR_MCP_ALLOW_FILE_URLS=1 the existing fixture file:// URLs must
    work — this test acts as the regression guard for the test suite's own fixture URLs."""
    monkeypatch.setenv("DATA_AGGREGATOR_MCP_ALLOW_FILE_URLS", "1")
    patch_resolve(_res([FileEntry(name="sample.parquet", url=PARQUET_URL)]))
    async with httpx.AsyncClient() as c:
        out = await operate.run(c, "zenodo:1", "schema")
    assert "columns" in out


_LIVE = os.environ.get("DATA_AGGREGATOR_MCP_LIVE") == "1"
_live_only = pytest.mark.skipif(not _LIVE, reason="set DATA_AGGREGATOR_MCP_LIVE=1 to run")

# A small, stable, openly-downloadable Parquet on the HuggingFace CDN.
_LIVE_PARQUET = (
    "https://huggingface.co/datasets/mteb/tweet_sentiment_extraction/resolve/refs%2F"
    "convert%2Fparquet/default/test/0000.parquet"
)


@_live_only
@pytest.mark.asyncio
async def test_live_operate_sql_no_full_download(monkeypatch):
    res = DataResource(
        id="hf:live",
        source="huggingface",
        kind="dataset",
        title="t",
        files=[FileEntry(name="0000.parquet", url=_LIVE_PARQUET)],
    )

    async def fake_resolve(client, rid):
        return res

    monkeypatch.setattr(router, "resolve", fake_resolve)
    async with httpx.AsyncClient(timeout=60, follow_redirects=True) as c:
        sch = await operate.run(c, "hf:live", "schema")
        assert sch["columns"]
        rows = await operate.run(c, "hf:live", "sql", query="SELECT * FROM data LIMIT 5")
        assert len(rows["rows"]) == 5


@_live_only
@pytest.mark.asyncio
async def test_live_operate_peek_real_remote_parquet(monkeypatch):
    # Real remote-Parquet shape a local fixture hides: peek must return a well-formed
    # profile with a real null-rate and approximate distinct count for >=1 column.
    res = DataResource(
        id="hf:live",
        source="huggingface",
        kind="dataset",
        title="t",
        files=[FileEntry(name="0000.parquet", url=_LIVE_PARQUET)],
    )

    async def fake_resolve(client, rid):
        return res

    monkeypatch.setattr(router, "resolve", fake_resolve)
    async with httpx.AsyncClient(timeout=60, follow_redirects=True) as c:
        out = await operate.run(c, "hf:live", "peek")
    assert out["op"] == "peek" and out["file"] == "0000.parquet"
    assert out["row_count"] > 0
    assert out["columns"]
    col = out["columns"][0]
    assert isinstance(col["null_percentage"], float)
    assert isinstance(col["approx_unique"], int)
    assert "count" not in col


@pytest.mark.asyncio
@pytest.mark.parametrize("op", ["head", "preview"])
async def test_non_positive_row_count_rejected(patch_resolve, op):
    """L18 (audit 2026-09-22): n=0 and n=-3 were accepted — head n=-3 went straight into
    duckdb's LIMIT and preview n<=0 answered an empty page as if the file were empty.
    Both are caller errors. Positive control: n=2 returns two rows."""
    patch_resolve(_res([FileEntry(name="sample.parquet", url=PARQUET_URL)]))
    async with httpx.AsyncClient() as c:
        for bad in (0, -3):
            with pytest.raises(ValidationError, match="n must be"):
                await operate.run(c, "zenodo:1", op, n=bad)
        out = await operate.run(c, "zenodo:1", op, n=2)
    assert len(out["rows"]) == 2


@pytest.mark.asyncio
async def test_tsv_ops_split_on_tabs_end_to_end(patch_resolve, tmp_path):
    """M16 (audit 2026-09-22) through the tool path: schema/preview/head on a .tsv all
    see three columns, not one tab-joined column."""
    tsv = tmp_path / "t.tsv"
    tsv.write_text("gene\tsample\tcount\nA\ts1\t5\nB\ts2\t7\n")
    patch_resolve(_res([FileEntry(name="t.tsv", url=tsv.as_uri())]))
    async with httpx.AsyncClient() as c:
        sch = await operate.run(c, "zenodo:1", "schema")
        pre = await operate.run(c, "zenodo:1", "preview", n=2)
        head = await operate.run(c, "zenodo:1", "head", n=2)
    assert [col["name"] for col in sch["columns"]] == ["gene", "sample", "count"]
    assert pre["rows"][1]["sample"] == "s2"
    assert head["rows"][1]["sample"] == "s2"


@pytest.mark.asyncio
async def test_operate_refuses_a_record_fetch_refuses(patch_resolve):
    """A-M4 (audit 2026-09-27): operate read a file URL straight from the record, so a
    record the fetch gate refuses (Dryad: downloads are bot-challenge gated, 403 live)
    was advertised operable and failed with nothing but the URL as its error. operate
    now applies the same gate as fetch, before any download."""
    from data_aggregator_mcp.errors import FetchNotSupportedError

    dryad = DataResource(
        id="datacite:10.5061/dryad.x",
        source="dryad",
        kind="dataset",
        title="t",
        files=[FileEntry(name="sample.parquet", url=PARQUET_URL)],
    )
    patch_resolve(dryad)
    async with httpx.AsyncClient() as c:
        with pytest.raises(FetchNotSupportedError, match="discovery-only for fetch"):
            await operate.run(c, "datacite:10.5061/dryad.x", "head", n=1)
    # Positive control: the same file on a fetchable record still operates.
    patch_resolve(_res([FileEntry(name="sample.parquet", url=PARQUET_URL)]))
    async with httpx.AsyncClient() as c:
        out = await operate.run(c, "zenodo:1", "head", n=1)
    assert out["op"] == "head" and len(out["rows"]) == 1


def _typed_parquet(tmp_path: pathlib.Path) -> str:
    """One row per type DuckDB and pyarrow hand back as a Python object JSON has no
    form for (date, timestamp, decimal, bytes), beside an int and a str that it has."""
    import datetime
    import decimal

    import pyarrow as pa
    import pyarrow.parquet as pq

    table = pa.table(
        {
            "i": [7],
            "s": ["x"],
            "d": [datetime.date(2024, 1, 2)],
            "ts": [datetime.datetime(2024, 1, 2, 3, 4, 5)],
            "dec": pa.array([decimal.Decimal("1.25")], pa.decimal128(5, 2)),
            "b": [b"\x00\xff"],
        }
    )
    path = tmp_path / "typed.parquet"
    pq.write_table(table, path)
    return path.as_uri()


# What each of those values reads as on the wire from head and sql, as the CHANGELOG
# states the tool layer encodes DuckDB's cells: ISO 8601, a decimal's exact digits,
# binary as base64 (not the "b'\x00\xff'" repr a str() before the tool layer sent).
_TYPED_ROW = {
    "i": 7,
    "s": "x",
    "d": "2024-01-02",
    "ts": "2024-01-02T03:04:05",
    "dec": "1.25",
    "b": "AP8=",
}
# preview reads Parquet with pyarrow, not DuckDB, and states its own forms: a timestamp
# is Arrow's text of it (every digit kept), binary its UTF-8 text.
_TYPED_PREVIEW_ROW = {
    **_TYPED_ROW,
    "ts": "2024-01-02 03:04:05.000000",
    "b": "\x00\ufffd",
}


async def _call_operate(args: dict):
    from mcp import types

    from data_aggregator_mcp import server

    return await server._call_tool(
        None,  # type: ignore[arg-type]
        types.CallToolRequestParams(name="operate", arguments={"id": "zenodo:1", **args}),
    )


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "args",
    [
        {"op": "head", "n": 1},
        {"op": "sql", "query": "SELECT * FROM data"},
        {"op": "preview", "n": 1},
    ],
    ids=["head", "sql", "preview"],
)
async def test_rows_holding_dates_decimals_and_bytes_reach_the_caller(
    patch_resolve, tmp_path, args
):
    """head, sql and preview returned rows holding the date, Decimal and bytes objects
    the engines produce; the tool layer's json.dumps could not encode them, so a file
    with any date column answered 'Object of type date is not JSON serializable'."""
    patch_resolve(_res([FileEntry(name="typed.parquet", url=_typed_parquet(tmp_path))]))
    out = await _call_operate({"file": "typed.parquet", **args})
    assert not out.is_error, out.content[0].text
    row = _TYPED_PREVIEW_ROW if args["op"] == "preview" else _TYPED_ROW
    assert json.loads(out.content[0].text)["rows"] == [row]
    assert out.structured_content["rows"] == [row]


@pytest.mark.asyncio
async def test_a_map_keyed_by_dates_does_not_break_the_page(patch_resolve, tmp_path):
    """A MAP keyed by a date reached ``_cap_result_bytes`` as a dict with date keys,
    which json.dumps refuses even with ``default=str`` (keys are never passed to it): the
    whole sql call failed with a bare TypeError over one value."""
    patch_resolve(_res([FileEntry(name="typed.parquet", url=_typed_parquet(tmp_path))]))
    async with httpx.AsyncClient() as c:
        out = await operate.run(
            c, "zenodo:1", "sql", query="SELECT i, MAP {d: s} AS m, MAP {i: s} AS n FROM data"
        )
    # Keys JSON can hold (str, int) are left to json; any other key is given its str().
    assert out["rows"] == [{"i": 7, "m": {"2024-01-02": "x"}, "n": {7: "x"}}]
    json.dumps(out)  # the whole result is encodable as it stands


@pytest.mark.asyncio
async def test_a_name_listed_twice_selects_the_entry_that_can_be_operated(patch_resolve):
    """A record listing a name twice, once with no URL (a restricted copy, a metadata
    stub) before an entry that has one, was refused as 'not an operable tabular file'
    when file= named it: the first entry by that name was judged, not every one."""
    patch_resolve(
        _res(
            [
                FileEntry(name="sample.parquet", url=None),
                FileEntry(name="sample.parquet", url=PARQUET_URL),
            ]
        )
    )
    async with httpx.AsyncClient() as c:
        out = await operate.run(c, "zenodo:1", "head", file="sample.parquet", n=1)
    assert out["file"] == "sample.parquet" and len(out["rows"]) == 1
    # Negative control: a name whose every entry lacks a URL is still refused as such.
    patch_resolve(_res([FileEntry(name="sample.parquet", url=None)]))
    async with httpx.AsyncClient() as c:
        with pytest.raises(OperateNotSupportedError) as err:
            await operate.run(c, "zenodo:1", "head", file="sample.parquet", n=1)
    assert str(err.value) == (
        "[OperateNotSupportedError] file 'sample.parquet' is not an operable tabular file "
        "(need ('.parquet', '.pq', '.csv', '.tsv'))"
    )
