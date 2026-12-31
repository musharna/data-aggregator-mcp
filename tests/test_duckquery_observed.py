# tests/test_duckquery_observed.py
"""What duckquery observably does: the statements it accepts and refuses, the rows it
fetches, and the exact shape of what it returns."""

import asyncio
import contextlib
import gc
import inspect
import json
import re
import threading

import pytest

pytest.importorskip("duckdb")
pytest.importorskip("pyarrow")

import duckdb
import httpx

from data_aggregator_mcp import duckquery, operate, sourceio
from data_aggregator_mcp.errors import OperateNotSupportedError, ValidationError
from data_aggregator_mcp.models import FileEntry
from tests._listeners import listener, serve
from tests.test_duckquery import PARQUET_URL
from tests.test_operate import _LIVE_PARQUET, _live_only, _res, patch_resolve  # noqa: F401


class _Counted:
    """Wraps whatever the engine hands back and records how many rows each fetch took."""

    def __init__(self, inner, fetched: list[int]):
        self._inner = inner
        self._fetched = fetched

    def __getattr__(self, name):
        attr = getattr(self._inner, name)
        if name == "fetchall":

            def fetchall():
                rows = attr()
                self._fetched.append(len(rows))
                return rows

            return fetchall
        if callable(attr):

            def call(*a, **k):
                out = attr(*a, **k)
                return _Counted(out, self._fetched) if hasattr(out, "fetchall") else out

            return call
        return attr


@pytest.fixture
def fetched(monkeypatch) -> list[int]:
    """The row count of every fetch the engine makes, in order."""
    counts: list[int] = []
    real = duckquery._connect
    monkeypatch.setattr(
        duckquery, "_connect", lambda u, f, m, o: _Counted(real(u, f, m, o), counts)
    )
    return counts


async def test_a_trailing_comment_cannot_lift_the_row_cap(fetched) -> None:
    """The cap was appended to the user's text as ``) LIMIT n``, so a query ending in
    ``) --`` commented it out and the whole result was fetched into Python (a cross join
    of the source with itself, unbounded). The cap now sits on the parsed query."""
    # Positive control: the same rows asked for plainly are fetched to the cap plus one.
    ok = await duckquery.run_sql(
        PARQUET_URL, "sample.parquet", "SELECT * FROM range(10) t(i)", row_cap=2
    )
    assert ok["rows"] == [{"i": 0}, {"i": 1}] and ok["truncated"] is True
    assert fetched == [3]
    fetched.clear()
    escape = "SELECT * FROM range(10) t(i)) --"
    try:
        await duckquery.run_sql(PARQUET_URL, "sample.parquet", escape, row_cap=2)
    except duckdb.ParserException:
        pass
    else:
        pytest.fail(f"an unbalanced query was run; fetches: {fetched}")
    assert fetched == [], f"fetched {fetched} rows past a cap of 2"


async def test_a_query_ending_in_a_comment_is_answered(fetched) -> None:
    """The same appended ``) LIMIT n`` made a query ending in a ``--`` comment a syntax
    error: the comment swallowed the closing parenthesis."""
    out = await duckquery.run_sql(
        PARQUET_URL, "sample.parquet", "SELECT * FROM range(10) t(i) -- ten rows", row_cap=2
    )
    assert out["rows"] == [{"i": 0}, {"i": 1}] and out["truncated"] is True
    assert fetched == [3]


async def test_a_semicolon_inside_a_string_is_one_statement() -> None:
    """``;`` was refused wherever it appeared, so a filter on a ``;``-separated value
    (GO terms, keyword lists) was refused as "a single statement only"."""
    out = await duckquery.run_sql(
        PARQUET_URL, "sample.parquet", "SELECT name, 'GO:1;GO:2' AS go FROM data WHERE id = 1;"
    )
    assert out["rows"] == [{"name": "a", "go": "GO:1;GO:2"}]
    with pytest.raises(
        ValidationError, match=r"^\[ValidationError\] operate sql accepts a single statement only$"
    ):
        await duckquery.run_sql(PARQUET_URL, "sample.parquet", "SELECT 1; SELECT 2")


@pytest.mark.parametrize(
    "query",
    [
        "FROM data WHERE id = 1",
        "-- the first row\nSELECT name FROM data WHERE id = 1",
        "  with t as (select name from data where id = 1) select * from t ;  ",
    ],
)
async def test_every_query_form_duckdb_parses_as_a_select_is_answered(query) -> None:
    out = await duckquery.run_sql(PARQUET_URL, "sample.parquet", query)
    assert [r["name"] for r in out["rows"]] == ["a"]


@pytest.mark.parametrize(
    "query",
    [
        "DROP TABLE data",
        "COPY data TO 'x.csv'",
        "SET threads = 1",
        "WITH t AS (SELECT 1) DELETE FROM data",
        "EXPLAIN SELECT 1",
        "",
        " ; ",
    ],
)
async def test_anything_but_a_query_is_refused_before_any_read(query, fetched) -> None:
    with pytest.raises(
        ValidationError,
        match=r"^\[ValidationError\] operate sql accepts a read-only SELECT/WITH query only$",
    ):
        await duckquery.run_sql(PARQUET_URL, "sample.parquet", query)
    assert fetched == []
    ok = await duckquery.run_sql(PARQUET_URL, "sample.parquet", "SELECT id FROM data")
    assert len(ok["rows"]) == 3


async def test_peek_profiles_a_file_with_a_header_and_no_rows(tmp_path) -> None:
    """DuckDB's SUMMARIZE answers NULL for the null percentage of an empty column, and
    ``float(None)`` escaped as a bare TypeError, so peek could not profile a header-only
    file. Positive control: the same file with one row is profiled with a real float."""
    empty = tmp_path / "empty.csv"
    empty.write_text("id,name\n")
    out = await duckquery.run_peek(empty.as_uri(), "empty.csv")
    assert out["row_count"] == 0
    assert [
        (c["column_name"], c["null_percentage"], c["approx_unique"]) for c in out["columns"]
    ] == [
        ("id", None, 0),
        ("name", None, 0),
    ]
    one = tmp_path / "one.csv"
    one.write_text("id,name\n1,a\n")
    out = await duckquery.run_peek(one.as_uri(), "one.csv")
    assert [c["null_percentage"] for c in out["columns"]] == [0.0, 0.0]


# ---------------------------------------------------------------------------
# The shape of what comes back
# ---------------------------------------------------------------------------

_SAMPLE_COLUMNS = [
    {"name": "id", "type": "BIGINT"},
    {"name": "name", "type": "VARCHAR"},
    {"name": "temp", "type": "DOUBLE"},
]
_SAMPLE_ROWS = [
    {"id": 1, "name": "a", "temp": 29.5},
    {"id": 2, "name": "b", "temp": 31.0},
    {"id": 3, "name": "c", "temp": 33.2},
]


async def test_sql_rows_and_columns_are_mapped_exactly(fetched) -> None:
    """Each column carries its DuckDB type, each row maps names to values, and a result
    of exactly the cap is not truncated (the cap plus one row was fetched to tell)."""
    out = await duckquery.run_sql(PARQUET_URL, "sample.parquet", "SELECT * FROM data", row_cap=3)
    assert out == {"columns": _SAMPLE_COLUMNS, "rows": _SAMPLE_ROWS, "truncated": False}
    assert fetched == [3]
    out = await duckquery.run_sql(PARQUET_URL, "sample.parquet", "SELECT * FROM data", row_cap=2)
    assert out == {"columns": _SAMPLE_COLUMNS, "rows": _SAMPLE_ROWS[:2], "truncated": True}


async def test_head_projects_the_named_columns_in_order() -> None:
    out = await duckquery.run_head(PARQUET_URL, "sample.parquet", n=2, columns=["temp", "name"])
    assert out == {
        "columns": [{"name": "temp", "type": "DOUBLE"}, {"name": "name", "type": "VARCHAR"}],
        "rows": [{"temp": 29.5, "name": "a"}, {"temp": 31.0, "name": "b"}],
        "truncated": True,
    }


async def test_a_repeated_column_name_keeps_every_value() -> None:
    """A row is a dict, one value per key, so the second ``x`` of ``SELECT 1 AS x, 2 AS
    x`` overwrote the first, and a self-join answered four columns with rows of two keys,
    the left table's values gone. A repeated name now takes the first ``_n`` suffix no
    column already holds (DuckDB's own convention), in ``columns`` and in every row; a
    name met once keeps it, ``X`` beside ``x`` included."""
    out = await duckquery.run_sql(
        PARQUET_URL, "sample.parquet", "SELECT 1 AS x, 2 AS x, 3 AS x_1, 4 AS X, 5 AS x"
    )
    assert out == {
        "columns": [
            {"name": "x", "type": "INTEGER"},
            {"name": "x_2", "type": "INTEGER"},
            {"name": "x_1", "type": "INTEGER"},
            {"name": "X", "type": "INTEGER"},
            {"name": "x_3", "type": "INTEGER"},
        ],
        "rows": [{"x": 1, "x_2": 2, "x_1": 3, "X": 4, "x_3": 5}],
        "truncated": False,
    }
    joined = await duckquery.run_sql(
        PARQUET_URL,
        "sample.parquet",
        "SELECT * FROM data a JOIN data b ON a.id = b.id + 1 ORDER BY a.id",
    )
    assert [c["name"] for c in joined["columns"]] == [
        "id",
        "name",
        "temp",
        "id_1",
        "name_1",
        "temp_1",
    ]
    assert joined["rows"] == [
        {"id": 2, "name": "b", "temp": 31.0, "id_1": 1, "name_1": "a", "temp_1": 29.5},
        {"id": 3, "name": "c", "temp": 33.2, "id_1": 2, "name_1": "b", "temp_1": 31.0},
    ]
    head = await duckquery.run_head(PARQUET_URL, "sample.parquet", n=1, columns=["id", "id"])
    assert head["rows"] == [{"id": 1, "id_1": 1}]
    # Positive control: a result whose names are all distinct is answered as named.
    out = await duckquery.run_sql(PARQUET_URL, "sample.parquet", "SELECT * FROM data", row_cap=3)
    assert out == {"columns": _SAMPLE_COLUMNS, "rows": _SAMPLE_ROWS, "truncated": False}


_WIRE_SQL = """
SELECT DATE '2024-01-02' AS d, 1.50::DECIMAL(5,2) AS dec, 'x'::BLOB AS b,
       '5b8f2d0e-1c3a-4b6f-9d2e-7a1b3c4d5e6f'::UUID AS u, INTERVAL 1 DAY AS i,
       TIME '01:02:03' AS t, TIMESTAMP '2024-01-02 03:04:05' AS ts,
       TIMESTAMPTZ '2024-01-02 03:04:05+00' AS tz, [DATE '2024-01-02', NULL] AS ld,
       {'d': DATE '2024-01-02', 'n': 1} AS s, MAP {DATE '2024-01-02': 1.5::DECIMAL(2,1)} AS m,
       NULL::DATE AS nd, 7 AS n, 2.5::DOUBLE AS f, 'é' AS v, [1, 2] AS l, {'k': 'v'} AS o, true AS ok
"""


async def test_every_value_reaches_the_caller_as_json() -> None:
    """DuckDB hands Python a date, a Decimal, bytes, a UUID, a timedelta and a tz-aware
    datetime, which ``json.dumps`` refuses, and the tz-aware one only through ``pytz``,
    which is not a dependency: ``operate`` failed with "Object of type date is not JSON
    serializable" on any source with such a column. Each such value now reaches the
    caller as JSON, inside lists, structs and maps too; ``columns`` keeps the DuckDB type.
    A value the tool layer has a wire form for takes that form (ISO 8601, a Decimal's
    digits, base64 bytes), not DuckDB's text of it; an interval and a tz-aware timestamp
    are DuckDB's text. Positive control: an int, a double, text, a bool, a list and a
    struct of them come back as the JSON values they were."""
    from datetime import UTC, datetime

    out = await duckquery.run_sql(PARQUET_URL, "sample.parquet", _WIRE_SQL)
    [row] = out["rows"]
    tz = row.pop("tz")
    assert datetime.fromisoformat(tz) == datetime(2024, 1, 2, 3, 4, 5, tzinfo=UTC)
    assert row == {
        "d": "2024-01-02",
        "dec": "1.50",
        "b": "eA==",
        "u": "5b8f2d0e-1c3a-4b6f-9d2e-7a1b3c4d5e6f",
        "i": "1 day",
        "t": "01:02:03",
        "ts": "2024-01-02T03:04:05",
        "ld": ["2024-01-02", None],
        "s": {"d": "2024-01-02", "n": 1},
        "m": {"2024-01-02": "1.5"},
        "nd": None,
        "n": 7,
        "f": 2.5,
        "v": "é",
        "l": [1, 2],
        "o": {"k": "v"},
        "ok": True,
    }
    assert [c["type"] for c in out["columns"]][:4] == ["DATE", "DECIMAL(5,2)", "BLOB", "UUID"]
    json.loads(json.dumps(out, allow_nan=False))


@pytest.mark.parametrize(
    ("expr", "wire"),
    [
        ("1", "INTEGER"),
        ("'0101'::BIT", "BIT"),
        ("'a'::ENUM('a', 'b')", "ENUM('a', 'b')"),
        # Values the tool layer gives one wire form (operate._json_safe) reach Python
        # whole and are not cast to DuckDB's text, a second form of them.
        ("DATE '2024-01-02'", "DATE"),
        ("1.5::DECIMAL(2,1)", "DECIMAL(2,1)"),
        ("TIMESTAMP '2024-01-02 03:04:05'", "TIMESTAMP"),
        ("'x'::BLOB", "BLOB"),
        ("[DATE '2024-01-02']", "DATE[]"),
        # Values Python cannot hold whole are DuckDB's exact text.
        ("INTERVAL 1 DAY", "VARCHAR"),
        ("TIMESTAMPTZ '2024-01-02 03:04:05+00'", "VARCHAR"),
        ("'2024-01-02 03:04:05.123456789'::TIMESTAMP_NS", "VARCHAR"),
        ("[1, 2]", "INTEGER[]"),
        ("[INTERVAL 1 DAY]", "VARCHAR[]"),
        ("[1]::INTEGER[1]", "INTEGER[1]"),
        ("[INTERVAL 1 DAY]::INTERVAL[1]", "VARCHAR[1]"),
        ("MAP {INTERVAL 1 DAY: [1]}", "MAP(VARCHAR, INTEGER[])"),
        ("MAP {1: INTERVAL 1 DAY}", "MAP(INTEGER, VARCHAR)"),
        ("{'a': INTERVAL 1 DAY, 'b c': 1}", 'STRUCT(a VARCHAR, "b c" INTEGER)'),
        ("1::UNION(i INTEGER, d INTERVAL)", "UNION(i INTEGER, d VARCHAR)"),
        ("(1, 2)", "TUPLE(INTEGER, INTEGER)"),
        ("(1, DATE '2024-01-02')", "TUPLE(INTEGER, DATE)"),
        # A tuple has no member names to rebuild it with: the whole value is text.
        ("(1, INTERVAL 1 DAY)", "VARCHAR"),
    ],
)
def test_wire_type_casts_each_leaf_json_cannot_hold_and_keeps_the_shape(expr, wire) -> None:
    [t] = duckdb.sql(f"SELECT {expr}").types
    w = duckquery._wire_type(t)
    assert str(w) == wire
    assert (w == t) is (str(t) == wire)


async def test_a_struct_whose_member_names_differ_only_in_case_does_not_reach_a_cast(
    tmp_path,
) -> None:
    """DuckDB casts a struct with members ``a`` and ``A`` to no type, so one such column
    failed the whole call (review of #433). DuckDB 2 no longer builds one: a Parquet
    file's second member is renamed, a struct in a list included, and every SQL form that
    names members refuses, the JSON ones that built them in DuckDB 1 too. If one answers
    here again, ``_wire_type`` needs a form for it."""
    import pyarrow as pa
    import pyarrow.parquet as pq

    twins = pa.struct([("a", pa.duration("us")), ("A", pa.int32())])
    p = tmp_path / "t.parquet"
    row = {"a": 1, "A": 2}
    columns = {"s": pa.array([row], type=twins), "l": pa.array([[row]], type=pa.list_(twins))}
    pq.write_table(pa.table(columns), p)
    out = await duckquery.run_head(p.as_uri(), "t.parquet", n=1, columns=None)
    assert list(out["rows"][0]["s"]) == list(out["rows"][0]["l"][0]) == ["a", "A_1"]
    from_json = """('{"a": 1, "NAME": 2}', '{"a": "INTEGER", "NAME": "INTEGER"}')"""
    for form in (
        f"json_transform{from_json}",
        f"json_transform_strict{from_json}",
        f"from_json{from_json}",
        f"[from_json{from_json}][1]",
        """'{"a": 1, "NAME": 2}'::JSON::STRUCT(a INTEGER, NAME INTEGER)""",
        "(1, 2)::STRUCT(a INTEGER, NAME INTEGER)",
        "{'a': 1, 'NAME': 2}",
        "struct_pack(a := 1, NAME := 2)",
        "struct_insert({'a': 1}, NAME := 2)",
        "struct_concat({'a': 1}, {'NAME': 2})",
    ):
        # Positive control: the same form with names that differ is answered.
        query = f"SELECT {form.replace('NAME', 'b')} AS s"
        out = await duckquery.run_sql(PARQUET_URL, "sample.parquet", query)
        assert out["rows"] == [{"s": {"a": 1, "b": 2}}]
        query = f"SELECT {form.replace('NAME', 'A')} AS s"
        with pytest.raises(duckdb.ProgrammingError, match="(?i)duplicate"):
            await duckquery.run_sql(PARQUET_URL, "sample.parquet", query)


async def test_a_query_cannot_change_the_table_it_reads(tmp_path) -> None:
    """DuckDB 2 takes INSERT, UPDATE, DELETE and COPY inside a WITH and calls the whole a
    SELECT statement, so the statement check passes it: a query answered from rows it had
    just written, not from the file's. The transaction it runs in is read-only."""
    target = tmp_path / "out.csv"
    for change in (
        "INSERT INTO data VALUES (9, 'new', 1.5) RETURNING id",
        "UPDATE data SET id = 9 RETURNING id",
        "DELETE FROM data RETURNING id",
    ):
        with pytest.raises(duckdb.TransactionException, match="read-only mode"):
            await duckquery.run_sql(
                PARQUET_URL, "sample.parquet", f"WITH t AS ({change}) SELECT * FROM t"
            )
    with pytest.raises(duckdb.PermissionException):
        await duckquery.run_sql(
            PARQUET_URL, "sample.parquet", f"WITH t AS (COPY data TO '{target}') SELECT * FROM t"
        )
    assert not target.exists()
    # Positive control: a WITH that only reads is answered.
    out = await duckquery.run_sql(
        PARQUET_URL, "sample.parquet", "WITH t AS (SELECT id FROM data) SELECT count(*) AS n FROM t"
    )
    assert out["rows"] == [{"n": 3}]


async def test_a_union_an_array_and_an_unnamed_struct_reach_the_caller_as_json() -> None:
    out = await duckquery.run_sql(
        PARQUET_URL,
        "sample.parquet",
        "SELECT 1::UNION(i INT, d INTERVAL) AS u1, "
        "INTERVAL 1 DAY::UNION(i INT, d INTERVAL) AS u2, [INTERVAL 1 DAY]::INTERVAL[1] AS a, "
        "(1, INTERVAL 1 DAY) AS r, (1, 2) AS p, (1, DATE '2024-01-02') AS q",
    )
    expected = {
        "u1": 1,
        "u2": "1 day",
        "a": ["1 day"],
        "r": "(1, 1 day)",
        "p": [1, 2],
        "q": [1, "2024-01-02"],
    }
    assert out["rows"] == [expected]
    assert json.loads(json.dumps(out["rows"])) == [expected]


async def test_a_dated_csv_crosses_the_wire(tmp_path, monkeypatch) -> None:
    """End to end through the server's tool call: DuckDB reads an ISO date column of a
    CSV as DATE, and the head of such a file was an error result, not rows."""
    from mcp import types

    from data_aggregator_mcp import server

    p = tmp_path / "dated.csv"
    p.write_text("id,day,amount\n1,2024-01-02,1.50\n2,2024-03-04,2.25\n")

    async def dispatch(name, args, ctx=None):
        return await duckquery.run_head(p.as_uri(), "dated.csv", n=args["n"], columns=None)

    monkeypatch.setattr(server, "_dispatch", dispatch)
    params = {"id": "zenodo:1", "op": "head", "n": 5}
    out = await server._call_tool(
        None, types.CallToolRequestParams(name="operate", arguments=params)
    )  # type: ignore[arg-type]
    assert out.is_error is False, out.content[0].text
    assert json.loads(out.content[0].text) == {
        "columns": [
            {"name": "id", "type": "BIGINT"},
            {"name": "day", "type": "DATE"},
            {"name": "amount", "type": "DOUBLE"},
        ],
        "rows": [
            {"id": 1, "day": "2024-01-02", "amount": 1.5},
            {"id": 2, "day": "2024-03-04", "amount": 2.25},
        ],
        "truncated": False,
    }


async def test_head_quotes_a_column_name_that_holds_a_double_quote(tmp_path) -> None:
    """A real column named ``we"ird`` is read through its doubled quote; the same quoting
    keeps a crafted name one (missing) identifier instead of new SQL."""
    p = tmp_path / "q.csv"
    p.write_text('id,"we""ird"\n1,x\n')
    out = await duckquery.run_head(p.as_uri(), "q.csv", n=5, columns=['we"ird'])
    assert out["rows"] == [{'we"ird': "x"}]
    with pytest.raises(duckdb.BinderException, match='we"ird" FROM data; --'):
        await duckquery.run_head(p.as_uri(), "q.csv", n=5, columns=['we"ird" FROM data; --'])


async def test_a_source_url_with_a_quote_is_read_as_one_string() -> None:
    """The source URL comes from the record: the server is asked for exactly that path
    and nothing else is read. DuckDB reads the downloaded copy, whose path has no quote,
    so this does not reach the SQL literal (the next test does)."""
    from tests.test_duckquery import _listener

    with _listener() as (port, hits):
        url = f"http://127.0.0.1:{port}/o'brien/source.csv"
        out = await duckquery.run_sql(url, "source.csv", "SELECT * FROM data")
    assert out["rows"] == [{"col": "legit"}]
    assert set(hits) == {"/o'brien/source.csv"}


async def test_each_engine_call_holds_the_download_to_its_max_bytes() -> None:
    """``max_bytes`` reaches the download from every entry point, and defaults to the
    ceiling operate uses: a source one byte over is refused, one at it is read."""
    body = b"col\nlegit\n"
    calls = {
        "sql": lambda url, **kw: duckquery.run_sql(url, "s.csv", "SELECT * FROM data", **kw),
        "head": lambda url, **kw: duckquery.run_head(url, "s.csv", n=5, columns=None, **kw),
        "peek": lambda url, **kw: duckquery.run_peek(url, "s.csv", **kw),
    }
    with listener() as host:
        host.routes["/s.csv"] = serve(body, length=False)
        url = host.url("/s.csv")
        for name, call in calls.items():
            with pytest.raises(
                OperateNotSupportedError,
                match=rf"^\[OperateNotSupportedError\] operate source: {re.escape(url)} holds "
                rf"more than the operate ceiling of {len(body) - 1} bytes; ",
            ):
                await call(url, max_bytes=len(body) - 1)
            out = await call(url, max_bytes=len(body))
            if name == "peek":
                assert out["row_count"] == 1
            else:
                assert out["rows"] == [{"col": "legit"}]
    for fn in (duckquery.run_sql, duckquery.run_head, duckquery.run_peek):
        default = inspect.signature(fn).parameters["max_bytes"].default
        assert default == sourceio.SOURCE_BYTE_CEILING == operate.SOURCE_BYTE_CEILING


def test_a_connection_whose_source_is_refused_is_closed() -> None:
    """``_run`` and ``_peek`` close the connection ``_connect`` returns, so one that
    ``_connect`` raised from (a refused or failed download, a source DuckDB cannot read)
    was never closed by anyone."""
    body = b"col\nlegit\n"
    with listener() as host:
        host.routes["/s.csv"] = serve(body)
        url = host.url("/s.csv")
        opened: list = []
        with pytest.raises(OperateNotSupportedError, match=r"ceiling of 9 bytes"):
            duckquery._connect(url, "s.csv", len(body) - 1, opened.append)
        [refused] = opened
        with pytest.raises(duckdb.ConnectionException, match="Connection already closed"):
            refused.execute("SELECT 1")
        # Positive control: a source that is read leaves an open, locked-down connection.
        con = duckquery._connect(url, "s.csv", len(body), opened.append)
        try:
            assert con.execute("SELECT col FROM data").fetchall() == [("legit",)]
        finally:
            con.close()


async def test_a_local_source_path_with_a_quote_stays_inside_the_sql_string(tmp_path) -> None:
    """A local source is handed to DuckDB as given, inside a ``'...'`` literal that is
    read before the lockdown. A ``'`` in the path must be doubled, not end the string:
    each quoted path reads its own file and nothing else."""
    rows = {}
    for name in ("o'brien", "it''s"):
        p = tmp_path / name / "q.csv"
        p.parent.mkdir()
        p.write_text(f"id,dir\n1,{len(name)}\n")
        out = await duckquery.run_sql(str(p), "q.csv", "SELECT * FROM data")
        rows[name] = out["rows"]
    assert rows == {"o'brien": [{"id": 1, "dir": 7}], "it''s": [{"id": 1, "dir": 5}]}


async def test_peek_scopes_an_out_of_range_statistic_to_its_column(tmp_path) -> None:
    """DuckDB's SUMMARIZE fails as a whole when it cannot compute one column's statistic,
    as for a DECIMAL(38) column whose sum overflows or a DATE column holding 9999-12-31, a
    common "no end date": one such column failed the peek of every column. That column
    now carries the error in place of its statistics, and every other column is profiled
    as before, an infinity and a timestamp in year 1 or 9999 included; a column named with
    a quote is summarized too."""
    from datetime import date, datetime
    from decimal import Decimal

    import pyarrow as pa
    import pyarrow.parquet as pq

    p = tmp_path / "t.parquet"
    columns = {
        "id": pa.array([1, 2, 3], type=pa.int64()),
        "inf": pa.array([float("inf"), 1.0, None], type=pa.float64()),
        'we"ird': pa.array([Decimal("9" * 38), Decimal(1), None], type=pa.decimal128(38, 0)),
        "until": pa.array([date(2024, 1, 2), date(9999, 12, 31), None]),
        "at": pa.array([datetime(1, 1, 1), datetime(9999, 12, 31), None], type=pa.timestamp("us")),
        "ok": pa.array([1.0, 2.0, 3.0], type=pa.float64()),
    }
    pq.write_table(pa.table(columns), p)
    out = await duckquery.run_peek(p.as_uri(), "t.parquet")
    assert out["row_count"] == 3
    by_name = {c["column_name"]: c for c in out["columns"]}
    assert list(by_name) == ["id", "inf", 'we"ird', "until", "at", "ok"]
    stats = ("null_percentage", "approx_unique", "min", "max", "avg", "std", "q25", "q50", "q75")
    for name, type_, error in (
        ('we"ird', "DECIMAL(38,0)", "Out of Range Error: Overflow in SUM of DECIMAL"),
        ("until", "DATE", "Conversion Error: Type INT32 with value 9999-12-31 can't be cast"),
    ):
        assert by_name[name].pop("error").startswith(error)
        assert by_name[name] == {
            "column_name": name,
            "column_type": type_,
            **dict.fromkeys(stats),
        }
    assert (by_name["inf"]["min"], by_name["inf"]["max"]) == ("1.0", "inf")
    assert "error" not in by_name["inf"]
    assert (by_name["at"]["min"], by_name["at"]["max"]) == (
        "0001-01-01 00:00:00",
        "9999-12-31 00:00:00",
    )
    assert "error" not in by_name["at"]
    assert by_name["id"] == {
        "column_name": "id",
        "column_type": "BIGINT",
        "null_percentage": 0.0,
        "approx_unique": 3,
        "min": "1",
        "max": "3",
        "avg": "2.0",
        "std": "1.0",
        "q25": "1",
        "q50": "2",
        "q75": "3",
    }
    assert by_name["ok"]["std"] == "1.0"
    assert "error" not in by_name["ok"]
    # Positive control: the same file with every value in range is profiled whole, by
    # the one SUMMARIZE, with no column in error.
    columns['we"ird'] = pa.array([Decimal(2), Decimal(1), None], type=pa.decimal128(38, 0))
    columns["until"] = pa.array([date(2024, 1, 2), date(2024, 1, 3), None])
    pq.write_table(pa.table(columns), p)
    out = await duckquery.run_peek(p.as_uri(), "t.parquet")
    assert [c["column_name"] for c in out["columns"]] == list(columns)
    assert all("error" not in c for c in out["columns"])
    assert [c["max"] for c in out["columns"]] == [
        "3",
        "inf",
        "2",
        "2024-01-03",
        "9999-12-31 00:00:00",
        "3.0",
    ]


async def test_peek_profile_is_mapped_field_by_field() -> None:
    out = await duckquery.run_peek(PARQUET_URL, "sample.parquet")
    assert out["row_count"] == 3
    by_name = {c["column_name"]: c for c in out["columns"]}
    assert by_name["id"] == {
        "column_name": "id",
        "column_type": "BIGINT",
        "null_percentage": 0.0,
        "approx_unique": 3,
        "min": "1",
        "max": "3",
        "avg": "2.0",
        "std": "1.0",
        "q25": "1",
        "q50": "2",
        "q75": "3",
    }
    assert by_name["name"] == {
        "column_name": "name",
        "column_type": "VARCHAR",
        "null_percentage": 0.0,
        "approx_unique": 3,
        "min": "a",
        "max": "c",
        "avg": None,
        "std": None,
        "q25": None,
        "q50": None,
        "q75": None,
    }
    temp = by_name["temp"]
    assert (temp["column_type"], temp["min"], temp["max"]) == ("DOUBLE", "29.5", "33.2")
    assert abs(float(temp["avg"]) - 31.2333) < 1e-3


def test_a_summary_row_of_nulls_maps_to_nones_and_a_valued_one_to_its_values() -> None:
    """SUMMARIZE declares every statistic nullable, but DuckDB 1.5.3 answers 0, not NULL,
    for the approximate distinct count of an empty, an all-null and a nested column, so
    no file peek can read reaches the ``None`` arm of ``approx_unique``: ``int(None)`` in
    its place survived (#88). Called directly: a row of NULLs maps to Nones (the honest
    "no value"), and a valued row (the Decimal and int DuckDB hands back) to its values."""
    from decimal import Decimal

    nulls = dict.fromkeys(
        ("null_percentage", "approx_unique", "min", "max", "avg", "std", "q25", "q50", "q75")
    )
    assert duckquery._normalize_summary_row(
        {"column_name": "x", "column_type": "INTEGER", "count": 0, **nulls}
    ) == {"column_name": "x", "column_type": "INTEGER", **nulls}
    assert duckquery._normalize_summary_row(
        {
            "column_name": "x",
            "column_type": "INTEGER",
            "count": 4,
            "null_percentage": Decimal("25.00"),
            "approx_unique": 3,
            "min": 1,
            "max": 9,
            "avg": 4.5,
            "std": 2.0,
            "q25": 1,
            "q50": 4,
            "q75": 9,
        }
    ) == {
        "column_name": "x",
        "column_type": "INTEGER",
        "null_percentage": 25.0,
        "approx_unique": 3,
        "min": "1",
        "max": "9",
        "avg": "4.5",
        "std": "2.0",
        "q25": "1",
        "q50": "4",
        "q75": "9",
    }


@_live_only
async def test_live_sql_over_a_real_remote_parquet_keeps_its_cap(monkeypatch) -> None:
    """Real execution: operate downloads a real Parquet over HTTPS, answers a FROM-first
    query that ends in a comment, caps a cross join of the file with itself at the row
    cap, and refuses the ``) --`` form that used to lift the cap, before any download."""
    import httpx

    from data_aggregator_mcp import operate, router
    from data_aggregator_mcp.models import DataResource, FileEntry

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
        out = await operate.run(c, "hf:live", "sql", query="FROM data a, data b -- every pair")
        assert len(out["rows"]) == operate.ROW_CAP and out["truncated"] is True
        with pytest.raises(duckdb.ParserException):
            await operate.run(c, "hf:live", "sql", query="SELECT * FROM data a, data b) --")


# How long to wait for an engine thread to end. A hang guard, not a time budget: the old
# code's thread ran to the end of its query after a timeout; the fixed one ends at an
# interrupt.
_THREAD_END_GUARD_S = 60


class _Worker:
    """How each engine thread ended, recorded from inside the thread."""

    def __init__(self) -> None:
        self.outcomes: list[str] = []
        self.ended = threading.Semaphore(0)
        self.cons: list = []

    async def wait_for_end(self) -> None:
        await asyncio.to_thread(self.ended.acquire, timeout=_THREAD_END_GUARD_S)


@pytest.fixture
def worker(monkeypatch):
    w = _Worker()
    real_run, real_connect = duckquery._run, duckquery._connect

    def run(*args):
        try:
            out = real_run(*args)
        except Exception as exc:
            w.outcomes.append(type(exc).__name__)
            w.ended.release()
            raise
        w.outcomes.append("finished")
        w.ended.release()
        return out

    def connect(*args):
        con = real_connect(*args)
        w.cons.append(con)
        return con

    monkeypatch.setattr(duckquery, "_run", run)
    monkeypatch.setattr(duckquery, "_connect", connect)
    yield w
    # Stop anything the code under test left running, so a failing run cannot hang the
    # session; the assertions were made before this point.
    for con in w.cons:
        with contextlib.suppress(duckdb.ConnectionException):
            con.interrupt()


# About 2 s of work on a laptop: 40 times the interrupt interval, so a working interrupt
# always lands first, and short enough that a mutant that never interrupts fails fast.
_LONG = (
    "SELECT count(*) FROM range(700) a, range(700) b, range(700) c"
    " WHERE a.range + b.range + c.range = -1"
)


async def test_an_abandoned_outcome_is_taken_unless_the_task_was_cancelled() -> None:
    """A task cancelled by a loop shutting down has no exception to take: asking for one
    raises ``CancelledError``. A finished one's error is taken, so asyncio does not
    report it as never retrieved when the task is collected."""
    loop = asyncio.get_running_loop()
    unreported: list[dict] = []
    loop.set_exception_handler(lambda _loop, ctx: unreported.append(ctx))
    try:
        cancelled = loop.create_future()
        cancelled.cancel()
        duckquery._discard_outcome(cancelled)
        failed = loop.create_future()
        failed.set_exception(duckdb.InterruptException("INTERRUPT Error: Interrupted!"))
        duckquery._discard_outcome(failed)
        del cancelled, failed
        gc.collect()
        # The control: an error nobody took is reported, so the check above can fail.
        ignored = loop.create_future()
        ignored.set_exception(duckdb.InterruptException("INTERRUPT Error: Interrupted!"))
        del ignored
        gc.collect()
        assert [type(c.get("exception")) for c in unreported] == [duckdb.InterruptException]
    finally:
        loop.set_exception_handler(None)


def test_an_interrupt_skips_a_connection_already_closed() -> None:
    """A thread may close its connection between two interrupts; that must not stop the
    interrupts reaching the connections still running."""
    closed = duckdb.connect()
    closed.close()
    running = duckdb.connect()
    ended: list[str] = []

    def endless() -> None:
        try:
            running.execute(_LONG)
        except duckdb.InterruptException:
            ended.append("interrupted")

    t = threading.Thread(target=endless)
    t.start()
    try:
        for _ in range(int(_THREAD_END_GUARD_S / duckquery._INTERRUPT_EVERY_S)):
            if not t.is_alive():
                break
            duckquery._interrupt([closed, running])
            t.join(duckquery._INTERRUPT_EVERY_S)
        assert ended == ["interrupted"]
    finally:
        running.interrupt()
        t.join()


async def test_a_limit_reached_before_the_connection_opens_still_stops_it() -> None:
    """The limit can fall before the worker thread has opened its connection (the thread
    pool busy, the thread not yet started). One interrupt then reaches nothing, so the
    interrupts go on until the thread ends and stop the connection it opens later."""
    may_open = threading.Event()
    outcomes: list[str] = []
    ended = threading.Semaphore(0)
    cons: list = []

    def work(sql: str, opened) -> str:
        may_open.wait(_THREAD_END_GUARD_S)
        con = duckdb.connect()
        cons.append(con)
        opened(con)
        try:
            out = str(con.execute(sql).fetchone()[0])
            outcomes.append("finished")
            return out
        except duckdb.InterruptException:
            outcomes.append("InterruptException")
            raise
        finally:
            con.close()
            ended.release()

    # Positive control: a call that is not cancelled runs to its answer.
    may_open.set()
    assert await duckquery._interruptible(work, "SELECT 41 + 1") == "42"
    await asyncio.to_thread(ended.acquire, timeout=_THREAD_END_GUARD_S)
    may_open.clear()
    try:
        call = asyncio.ensure_future(duckquery._interruptible(work, _LONG))
        await asyncio.sleep(0)
        call.cancel()
        with pytest.raises(asyncio.CancelledError):
            await call
        may_open.set()
        await asyncio.to_thread(ended.acquire, timeout=_THREAD_END_GUARD_S)
        assert outcomes == ["finished", "InterruptException"]
        await asyncio.gather(*duckquery._STOPPING)
    finally:
        # A failing run must not leave its thread waiting or querying.
        may_open.set()
        for con in cons:
            with contextlib.suppress(duckdb.ConnectionException):
                con.interrupt()


# 3000**3 joined rows: many times the 2 s limit (the old code ran it to the end, ~15 s).
# hash(): DuckDB 2 answers a filter its column statistics rule out without a scan.
_ENDLESS = "SELECT count(*) FROM data a, data b, data c WHERE hash(a.i, b.i, c.i) = 0"


async def test_a_query_past_the_wall_clock_limit_is_interrupted(
    request, worker, monkeypatch, tmp_path
) -> None:
    """operate's wall-clock limit cancelled the await, not the thread doing the work: the
    timeout was reported and the query ran on in the server (to 13.65 s after a timeout
    reported at 1.14 s). The thread is now interrupted, and its outcome is taken, so
    asyncio has no unretrieved error to report."""
    src = tmp_path / "n.csv"
    src.write_text("i\n" + "".join(f"{k}\n" for k in range(3000)))
    install = request.getfixturevalue("patch_resolve")  # a parameter would shadow the import
    install(_res([FileEntry(name="n.csv", url=src.as_uri())]))
    monkeypatch.setattr(operate, "WALL_TIMEOUT_S", 2.0)
    loop = asyncio.get_running_loop()
    unreported: list[dict] = []
    loop.set_exception_handler(lambda _loop, ctx: unreported.append(ctx))
    try:
        async with httpx.AsyncClient() as c:
            # Positive control: a query inside the limit is answered and its thread ends.
            ok = await operate.run(c, "zenodo:1", "sql", query="SELECT count(*) AS n FROM data")
            assert ok["rows"] == [{"n": 3000}]
            await worker.wait_for_end()
            assert worker.outcomes == ["finished"]
            with pytest.raises(
                OperateNotSupportedError,
                match=r"\] operate op='sql' exceeded 2\.0s wall-clock limit$",
            ):
                await operate.run(c, "zenodo:1", "sql", query=_ENDLESS)
        await worker.wait_for_end()
        assert worker.outcomes == ["finished", "InterruptException"]
        await asyncio.gather(*duckquery._STOPPING)
        gc.collect()
        assert unreported == []
    finally:
        loop.set_exception_handler(None)


@_live_only
async def test_live_a_query_past_the_wall_clock_limit_is_interrupted(worker, monkeypatch) -> None:
    """Real execution: over a real Parquet downloaded over HTTPS, a query past the limit
    ends its thread at an interrupt, and one inside the limit is answered."""
    from data_aggregator_mcp import router
    from data_aggregator_mcp.models import DataResource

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
        ok = await operate.run(c, "hf:live", "sql", query="SELECT count(*) AS n FROM data")
        assert ok["rows"] == [{"n": 3432}]
        await worker.wait_for_end()
        monkeypatch.setattr(operate, "WALL_TIMEOUT_S", 3.0)
        endless = (
            "FROM data a, data b, data c SELECT count(*) WHERE hash(a.label, b.label, c.label) = 0"
        )
        with pytest.raises(OperateNotSupportedError, match=r"exceeded 3\.0s wall-clock limit$"):
            await operate.run(c, "hf:live", "sql", query=endless)
    await worker.wait_for_end()
    assert worker.outcomes == ["finished", "InterruptException"]
