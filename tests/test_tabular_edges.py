"""Edge inputs to schema/preview, found by a correctness review of ``tabular`` alone.

- Record ends: the CSV sniff split lines on ``\\n`` only and decided whether the window
  ended inside the header by looking for a ``\\n``. A file with classic-Mac ``\\r`` line
  endings, which DuckDB reads, crashed both readers with the ``csv`` module's own error,
  and a header whose quoted name holds a line break was taken as whole when the window
  cut it.
- Parquet values: preview handed back ``to_pylist`` as it came, so one ``date``,
  ``timestamp``, ``decimal`` or ``binary`` column made the tool's JSON encoding fail
  for the whole page, and a nanosecond timestamp failed inside pyarrow itself.
"""

import datetime
import decimal
import json
import uuid

import pytest

pytest.importorskip("fsspec")
pytest.importorskip("pyarrow")

import pyarrow as pa
import pyarrow.parquet as pq

from data_aggregator_mcp import tabular

# --- record ends ---------------------------------------------------------------------


@pytest.mark.parametrize("eol", ["\n", "\r\n", "\r"], ids=["lf", "crlf", "cr"])
async def test_every_line_ending_reads_the_same_header_and_rows(tmp_path, eol):
    """``\\r`` alone crashed schema and preview ("new-line character seen in unquoted
    field"). Positive control: ``\\n`` and ``\\r\\n`` read the same columns and rows."""
    f = tmp_path / "t.csv"
    f.write_bytes(eol.join(["id,name", "1,a", "2,b", ""]).encode())
    sch = await tabular.schema(f.as_uri(), "t.csv")
    assert sch == {
        "format": "csv",
        "columns": [{"name": "id", "type": "string"}, {"name": "name", "type": "string"}],
        "row_estimate": None,
    }
    pre = await tabular.preview(f.as_uri(), "t.csv", n=5)
    assert pre["rows"] == [{"id": "1", "name": "a"}, {"id": "2", "name": "b"}]
    assert "truncated" not in pre


@pytest.mark.parametrize("eol", ["\n", "\r"], ids=["lf", "cr"])
async def test_a_window_cut_mid_row_returns_whole_rows_whatever_the_line_ending(tmp_path, eol):
    """With ``\\r`` line endings the half row at the window's end must be dropped and
    the page flagged, as it is with ``\\n``."""
    f = tmp_path / "wide.csv"
    cell = "x" * 100
    f.write_bytes(
        (
            "id,text,value" + eol + "".join(f"{i},{cell},{i * 1000}{eol}" for i in range(2000))
        ).encode()
    )
    out = await tabular.preview(f.as_uri(), "wide.csv", n=1000)
    assert out["truncated"] is True
    assert 0 < len(out["rows"]) < 1000
    for i, row in enumerate(out["rows"]):
        assert row == {"id": str(i), "text": cell, "value": str(i * 1000)}
    sch = await tabular.schema(f.as_uri(), "wide.csv")
    assert "truncated" not in sch
    assert [c["name"] for c in sch["columns"]] == ["id", "text", "value"]


def _long_header(first: str) -> str:
    """A header wider than the sniff window whose first name is ``first``."""
    return first + "," + ",".join(f"c{i}" for i in range(20_000)) + "\n1,2\n"


async def test_a_header_cut_after_a_quoted_line_break_is_reported_cut(tmp_path):
    """The window holds a ``\\n`` (inside the quoted first name), so the cut header was
    reported whole: schema listed a partial last name with no ``truncated``, and
    preview named that column with the cut mark appended. Positive control: the same
    quoted line break in a header that fits is a name like any other."""
    f = tmp_path / "wide_header.csv"
    f.write_text(_long_header('"a\nb"'), newline="")
    assert len(f.read_bytes()) > tabular._CSV_SNIFF_BYTES
    sch = await tabular.schema(f.as_uri(), "wide_header.csv")
    assert sch["truncated"] is True
    pre = await tabular.preview(f.as_uri(), "wide_header.csv", n=5)
    assert pre["truncated"] is True
    assert pre["rows"] == []
    assert [c["name"] for c in pre["columns"]] == [c["name"] for c in sch["columns"]]
    assert not pre["columns"][-1]["name"].endswith(tabular._CUT_MARK)

    fits = tmp_path / "fits.csv"
    fits.write_text('"a\nb",c\r\n1,2\r\n', newline="")
    sch = await tabular.schema(fits.as_uri(), "fits.csv")
    assert [c["name"] for c in sch["columns"]] == ["a\nb", "c"]
    assert "truncated" not in sch
    pre = await tabular.preview(fits.as_uri(), "fits.csv", n=5)
    assert pre["rows"] == [{"a\nb": "1", "c": "2"}]
    assert "truncated" not in pre


async def test_a_window_ending_on_the_headers_carriage_return_holds_the_whole_header(
    tmp_path, monkeypatch
):
    """A window ending between the ``\\r`` and ``\\n`` of the header's line break holds
    the whole header, but it was flagged ``truncated`` for want of a ``\\n``. Positive
    control: a window ending one character earlier, inside the last name, is cut."""
    f = tmp_path / "t.csv"
    f.write_bytes(b"alpha,beta\r\n1,2\r\n")
    monkeypatch.setattr(tabular, "_CSV_SNIFF_BYTES", len("alpha,beta\r"))
    whole = await tabular.schema(f.as_uri(), "t.csv")
    assert [c["name"] for c in whole["columns"]] == ["alpha", "beta"]
    assert "truncated" not in whole

    monkeypatch.setattr(tabular, "_CSV_SNIFF_BYTES", len("alpha,bet"))
    cut = await tabular.schema(f.as_uri(), "t.csv")
    assert cut["truncated"] is True
    assert [c["name"] for c in cut["columns"]] == ["alpha", "bet"]


# --- Parquet values ------------------------------------------------------------------


def _write(tmp_path, columns: dict) -> str:
    p = tmp_path / "t.parquet"
    pq.write_table(pa.table(columns), p)
    return p.as_uri()


_TYPED = {
    "i": pa.array([7, None]),
    "s": pa.array(["é", "b"]),
    "f": pa.array([1.5, 2.0]),
    "ok": pa.array([True, False]),
    "d": pa.array([datetime.date(2020, 1, 2), None]),
    "ts_us": pa.array([datetime.datetime(2020, 1, 2, 3, 4, 5, 6), None]),
    "ts_ns": pa.array([1, 1_000], pa.timestamp("ns")),
    "ts_tz": pa.array([0, 0], pa.timestamp("s", tz="UTC")),
    "t_ns": pa.array([1, 2], pa.time64("ns")),
    "dec": pa.array([decimal.Decimal("1.50"), decimal.Decimal("-0.01")], pa.decimal128(5, 2)),
    "dur": pa.array([5, -3], pa.duration("s")),
    "bin": pa.array([b"text", b"\xff\x00"]),
    "far": pa.array([3_000_000, None], pa.date32()),
    "stamps": pa.array([[1], []], pa.list_(pa.timestamp("ns"))),
    "rec": pa.array(
        [{"k": 1, "raw": b"\xff"}, {"k": None, "raw": None}],
        pa.struct([("k", pa.timestamp("ns")), ("raw", pa.binary())]),
    ),
    "m": pa.array([[("a", 1)], None], pa.map_(pa.string(), pa.time64("ns"))),
    "cat": pa.array(["x", "y"]).dictionary_encode(),
}

_TYPED_ROWS = [
    {
        "i": 7,
        "s": "é",
        "f": 1.5,
        "ok": True,
        "d": "2020-01-02",
        "ts_us": "2020-01-02 03:04:05.000006",
        "ts_ns": "1970-01-01 00:00:00.000000001",
        "ts_tz": "1970-01-01 00:00:00.000Z",
        "t_ns": "00:00:00.000000001",
        "dec": "1.50",
        "dur": 5,
        "bin": "text",
        "far": "10183-09-21",
        "stamps": ["1970-01-01 00:00:00.000000001"],
        "rec": {"k": "1970-01-01 00:00:00.000000001", "raw": "\ufffd"},
        "m": [["a", "00:00:00.000000001"]],
        "cat": "x",
    },
    {
        "i": None,
        "s": "b",
        "f": 2.0,
        "ok": False,
        "d": None,
        "ts_us": None,
        "ts_ns": "1970-01-01 00:00:00.000001000",
        "ts_tz": "1970-01-01 00:00:00.000Z",
        "t_ns": "00:00:00.000000002",
        "dec": "-0.01",
        "dur": -3,
        "bin": "\ufffd\x00",
        "far": None,
        "stamps": [],
        "rec": {"k": None, "raw": None},
        "m": None,
        "cat": "y",
    },
]


async def test_parquet_preview_rows_are_json_values_whatever_the_column_types(tmp_path):
    """A nanosecond timestamp or time, or a date past 9999, made ``to_pylist`` raise; a
    date, timestamp, decimal or bytes value came back as a Python object the tool's ``json.dumps``
    refuses, so one such column failed the whole page. Each becomes a JSON value; the
    column's type, still in ``columns``, says what the text is. Positive control: ints,
    text, floats, booleans and nulls come back as they were."""
    url = _write(tmp_path, _TYPED)
    out = await tabular.preview(url, "t.parquet", n=5)
    assert out["rows"] == _TYPED_ROWS
    assert json.loads(json.dumps(out["rows"])) == _TYPED_ROWS
    types = {c["name"]: c["type"] for c in out["columns"]}
    assert types["ts_ns"] == "timestamp[ns]"
    assert types["dec"] == "decimal128(5, 2)"
    assert types["dur"] == "duration[s]"
    assert out["row_estimate"] == 2


@pytest.mark.skipif(not hasattr(pa, "uuid"), reason="pyarrow < 18 has no uuid type")
async def test_a_value_of_any_other_type_is_its_text(tmp_path):
    """A UUID column (an extension type) came back as ``uuid.UUID``, which JSON refuses;
    it is its text, as any other value with no JSON form. Positive control: the int
    beside it is the int."""
    ids = [uuid.UUID(int=1), None]
    url = _write(
        tmp_path,
        {"u": pa.array([u and u.bytes for u in ids], pa.uuid()), "i": pa.array([1, 2])},
    )
    out = await tabular.preview(url, "t.parquet", n=5)
    assert out["rows"] == [
        {"u": "00000000-0000-0000-0000-000000000001", "i": 1},
        {"u": None, "i": 2},
    ]


async def test_a_parquet_preview_with_a_timestamp_column_is_answered_on_the_wire(
    tmp_path, monkeypatch
):
    """Through ``server._call_tool`` as a client calls it: the timestamp column made the
    whole preview an error result ("Object of type datetime is not JSON serializable").
    Positive control: the same file's other columns arrive in the same page."""
    from mcp import types

    from data_aggregator_mcp import operate, router, server
    from data_aggregator_mcp.models import DataResource, FileEntry

    url = _write(
        tmp_path,
        {"id": pa.array([1]), "at": pa.array([datetime.datetime(2020, 1, 2, 3, 4, 5)])},
    )

    async def fake_resolve(client, rid):
        files = [FileEntry(name="t.parquet", url=url)]
        return DataResource(id=rid, source="zenodo", kind="dataset", title="t", files=files)

    monkeypatch.setattr(router, "resolve", fake_resolve)
    monkeypatch.setattr(operate, "OPERATE_AVAILABLE", True)
    monkeypatch.setenv("DATA_AGGREGATOR_MCP_ALLOW_FILE_URLS", "1")
    params = types.CallToolRequestParams(
        name="operate", arguments={"id": "zenodo:1", "op": "preview"}
    )
    res = await server._call_tool(None, params)  # type: ignore[arg-type]
    assert res.is_error is False, res.content[0].text
    assert json.loads(res.content[0].text)["rows"] == [
        {"id": 1, "at": "2020-01-02 03:04:05.000000"}
    ]


async def test_every_list_type_is_mapped_through_to_its_values(tmp_path):
    """Large and fixed-size lists hold their values as a list does: a nanosecond
    timestamp inside one is its text, where ``to_pylist`` raised. Positive control: a
    list of ints is the ints."""
    url = _write(
        tmp_path,
        {
            "large": pa.array([[1]], pa.large_list(pa.timestamp("ns"))),
            "fixed": pa.array([[1, None]], pa.list_(pa.timestamp("ns"), 2)),
            "ints": pa.array([[1, 2]], pa.list_(pa.int64())),
        },
    )
    out = await tabular.preview(url, "t.parquet", n=1)
    one = "1970-01-01 00:00:00.000000001"
    assert out["rows"] == [{"large": [one], "fixed": [one, None], "ints": [1, 2]}]
    # The column types are the file's (the item's name in them varies by pyarrow).
    types = {c["name"]: c["type"] for c in out["columns"]}
    assert types["large"].startswith("large_list<") and "timestamp[ns]" in types["large"]
    assert types["fixed"].startswith("fixed_size_list<") and types["fixed"].endswith("[2]")
