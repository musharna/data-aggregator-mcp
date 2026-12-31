# tests/test_duckquery_properties.py
"""Property tests of duckquery's invariants, over generated names, queries and tables:

- every result column has its own key in every row, and no value is lost to a repeated
  name;
- a result is at most the cap, flagged ``truncated`` exactly when the source holds more,
  and its rows are the source's first rows with each value in its JSON form;
- every result, head, sql and peek alike, is written by ``json.dumps`` with no fallback;
- the statement check answers a query or refuses it, with no third outcome.

Each table property drives the real engine (DuckDB over a Parquet file on disk), so its
example count is kept small. Derandomized, as ``test_fuzz_properties.py`` is: a red run is
a reproducible one, and a green run on CI is the run a developer gets.
"""

import asyncio
import json
import math
import pathlib
import tempfile
from datetime import date, datetime
from decimal import Decimal

import pytest

pytest.importorskip("duckdb")
pytest.importorskip("pyarrow")
pytest.importorskip("hypothesis")

import duckdb
import pyarrow as pa
import pyarrow.parquet as pq
from hypothesis import HealthCheck, given, settings
from hypothesis import strategies as st

from data_aggregator_mcp import duckquery
from data_aggregator_mcp.errors import ValidationError

_FAST = settings(max_examples=300, derandomize=True, database=None, deadline=None)
_ENGINE = settings(
    max_examples=40,
    derandomize=True,
    database=None,
    deadline=None,
    suppress_health_check=[HealthCheck.too_slow, HealthCheck.data_too_large],
)

# --- names --------------------------------------------------------------------------

# A small alphabet, so repeats and names that collide with a suffix (``x_1``) are common.
_names = st.lists(st.text(alphabet="xX_1", min_size=1, max_size=4), max_size=12)


@_FAST
@given(_names)
def test_unique_names_gives_each_column_its_own_key(names) -> None:
    out = duckquery._unique_names(names)
    assert len(out) == len(names)
    assert len(set(out)) == len(out)
    for i, (name, key) in enumerate(zip(names, out, strict=True)):
        if name not in names[:i]:
            assert key == name  # a name's first column keeps it
        else:
            assert key.startswith(name + "_")
            assert key not in names  # never a name the result already holds


@_ENGINE
@given(st.lists(st.text(alphabet="xX_1", min_size=1, max_size=3), min_size=1, max_size=8))
def test_a_result_keeps_one_value_per_column_whatever_its_names(names) -> None:
    """``SELECT 0 AS n0, 1 AS n1, ...``: each column's value is its position, so a value
    overwritten by a repeated name shows as a missing or wrong number."""
    select = ", ".join(f'{i} AS "{n}"' for i, n in enumerate(names))
    out = asyncio.run(duckquery.run_sql(_SAMPLE, "sample.parquet", f"SELECT {select}"))
    keys = [c["name"] for c in out["columns"]]
    assert keys == duckquery._unique_names(names)
    [row] = out["rows"]
    assert list(row) == keys
    assert list(row.values()) == list(range(len(names)))


# --- the statement check -----------------------------------------------------------

_SAMPLE = (pathlib.Path(__file__).parent / "fixtures" / "sample.parquet").as_uri()


@_FAST
@given(
    st.one_of(
        st.text(),
        st.text(alphabet="SELECT FROMdatWHIN;'\"()-/*\n1,", max_size=40),
    )
)
def test_the_statement_check_answers_or_refuses_and_nothing_else(query) -> None:
    try:
        out = duckquery._validate_select(query)
    except (ValidationError, duckdb.ParserException):
        return
    assert out is query
    [statement] = duckdb.extract_statements(query)
    assert statement.type == duckdb.StatementType.SELECT


@_FAST
@given(st.integers(min_value=-(2**31), max_value=2**31 - 1), st.sampled_from([";", " ", "\n"]))
def test_one_select_is_accepted_and_two_are_refused(k, sep) -> None:
    one = f"SELECT {k} AS v"
    assert duckquery._validate_select(one + sep) == one + sep
    with pytest.raises(ValidationError, match="single statement only"):
        duckquery._validate_select(f"{one}; {one}")


# --- tables -------------------------------------------------------------------------

# Each column kind: an Arrow type, the values it may hold, and the JSON form a value of
# it must reach the caller in (None stays None).
_KINDS = {
    "int": (pa.int64(), st.integers(-(2**63), 2**63 - 1), lambda v: v),
    "float": (pa.float64(), st.floats(allow_nan=False, allow_infinity=False), lambda v: v),
    "text": (pa.string(), st.text(alphabet=st.characters(exclude_categories=["Cs"])), str),
    "bool": (pa.bool_(), st.booleans(), lambda v: v),
    "date": (pa.date32(), st.dates(), date.isoformat),
    "decimal": (
        pa.decimal128(9, 2),
        st.integers(-(10**9) + 1, 10**9 - 1).map(lambda k: Decimal(k).scaleb(-2)),
        lambda v: f"{v:.2f}",
    ),
    "timestamp": (
        pa.timestamp("us"),
        st.datetimes(min_value=datetime(1, 1, 1), max_value=datetime(9999, 12, 31)),
        None,  # compared as the instant it parses to; DuckDB trims trailing zeros
    ),
    "dates": (pa.list_(pa.date32()), st.lists(st.none() | st.dates(), max_size=3), None),
}


@st.composite
def _tables(draw):
    kinds = draw(st.lists(st.sampled_from(sorted(_KINDS)), min_size=1, max_size=4))
    n_rows = draw(st.integers(0, 12))
    columns = {}
    for i, kind in enumerate(kinds):
        _, values, _ = _KINDS[kind]
        columns[f"c{i}_{kind}"] = draw(
            st.lists(st.none() | values, min_size=n_rows, max_size=n_rows)
        )
    return kinds, columns, n_rows


_NAMED = ("column_name", "column_type")


def _expected(kind, value):
    if value is None:
        return None
    if kind == "dates":
        return [None if d is None else d.isoformat() for d in value]
    return _KINDS[kind][2](value)


def _assert_value(kind, got, value) -> None:
    if kind == "timestamp" and value is not None:
        assert isinstance(got, str)
        assert datetime.fromisoformat(got) == value
    elif kind == "float" and value is not None:
        assert got == value or (math.isclose(got, value) and type(got) is float)
    else:
        assert got == _expected(kind, value)


def _write(tmp: str, kinds, columns) -> str:
    table = pa.table(
        {
            name: pa.array(values, type=_KINDS[kind][0])
            for (name, values), kind in zip(columns.items(), kinds, strict=True)
        }
    )
    path = pathlib.Path(tmp) / "t.parquet"
    pq.write_table(table, path)
    return path.as_uri()


@_ENGINE
@given(_tables(), st.integers(1, 15), st.booleans())
def test_a_result_is_the_capped_head_of_the_source_as_json(table, cap, head) -> None:
    kinds, columns, n_rows = table
    with tempfile.TemporaryDirectory() as tmp:
        url = _write(tmp, kinds, columns)
        if head:
            call = duckquery.run_head(url, "t.parquet", n=cap, columns=list(columns))
        else:
            call = duckquery.run_sql(url, "t.parquet", "SELECT * FROM data", row_cap=cap)
        out = asyncio.run(call)
    assert [c["name"] for c in out["columns"]] == list(columns)
    assert out["truncated"] is (n_rows > cap)
    assert len(out["rows"]) == min(n_rows, cap)
    for i, row in enumerate(out["rows"]):
        assert list(row) == list(columns)
        for (name, values), kind in zip(columns.items(), kinds, strict=True):
            _assert_value(kind, row[name], values[i])
    json.dumps(out, allow_nan=False)


@_ENGINE
@given(_tables())
def test_peek_profiles_every_column_and_counts_every_row(table) -> None:
    kinds, columns, n_rows = table
    with tempfile.TemporaryDirectory() as tmp:
        out = asyncio.run(duckquery.run_peek(_write(tmp, kinds, columns), "t.parquet"))
    assert out["row_count"] == n_rows
    assert [c["column_name"] for c in out["columns"]] == list(columns)
    for profile, values in zip(out["columns"], columns.values(), strict=True):
        nulls = sum(v is None for v in values)
        if "error" in profile:
            # Only a DATE past what DuckDB's nanoseconds hold fails here (a timestamp of the
            # same years does not: test_peek_scopes_an_out_of_range_statistic_to_its_column),
            # and the column in error keeps its name and type, with no statistic made up.
            assert profile["column_type"] == "DATE"
            assert profile["error"].startswith("Conversion Error: Type INT32 with value ")
            assert {k: v for k, v in profile.items() if k not in _NAMED} == {
                **dict.fromkeys(duckquery._PROFILE_STATS),
                "error": profile["error"],
            }
        elif n_rows == 0:
            assert profile["null_percentage"] is None
        else:
            assert abs(profile["null_percentage"] - 100 * nulls / n_rows) <= 0.005 + 1e-9
    json.dumps(out, allow_nan=False)
