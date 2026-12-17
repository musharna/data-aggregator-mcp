"""Property tests for ``tabular``'s invariants, over generated tables.

- A delimited file that fits the sniff window reads back as written: the header as
  ``columns``, the first ``n`` records as ``rows``, nothing flagged; whatever the line
  ending, delimiter, quoting or characters.
- A file the window cuts never yields half a row: every row ``preview`` returns is
  the file's row at that position, and a page not flagged ``truncated`` holds every
  row asked for. ``schema`` names the whole header whenever it does not flag a cut.
- A Parquet preview is JSON and agrees with the footer: ``min(n, rows)`` rows, the
  file's own row count, every int, text, float and boolean as written.

The window is shrunk to a few bytes so the cut lands everywhere in small files.
"""

from __future__ import annotations

import csv
import io
import json
import pathlib
import tempfile
from collections.abc import Iterator
from contextlib import contextmanager
from unittest import mock

import pytest

pytest.importorskip("fsspec")
pytest.importorskip("pyarrow")

import pyarrow as pa
import pyarrow.parquet as pq
from hypothesis import HealthCheck, given, settings
from hypothesis import strategies as st

from data_aggregator_mcp import tabular

# Same profile as tests/test_fuzz_properties.py: the same examples every run.
_FAST = settings(
    max_examples=150,
    derandomize=True,
    database=None,
    deadline=None,
    suppress_health_check=[HealthCheck.too_slow],
)

# Any character a UTF-8 file holds, quotes, delimiters and line breaks included. Left
# out: surrogates (no UTF-8 form), NUL, and U+FEFF, which as a file's first character
# is a byte-order mark every reader drops (tests/test_tabular_answers.py pins that).
_cell = st.text(
    alphabet=st.characters(blacklist_categories=("Cs",), blacklist_characters="\x00﻿"),
    max_size=6,
)
_EOLS = st.sampled_from(["\n", "\r\n", "\r"])
_NAMES = st.sampled_from(["t.csv", "t.tsv", "T.CSV", "t.TSV"])


@st.composite
def _tables(draw: st.DrawFn) -> tuple[list[str], list[list[str]]]:
    """A header of distinct, non-empty names and rows of its width. Duplicate names
    are left out: they are reported under 'Needs owner decision', not fixed."""
    header = draw(st.lists(_cell.filter(bool), min_size=1, max_size=4, unique=True))
    rows = draw(st.lists(st.lists(_cell, min_size=len(header), max_size=len(header)), max_size=8))
    return header, rows


def _encode(header: list[str], rows: list[list[str]], eol: str, delimiter: str) -> bytes:
    buf = io.StringIO(newline="")
    writer = csv.writer(buf, delimiter=delimiter, lineterminator=eol)
    writer.writerow(header)
    writer.writerows(rows)
    return buf.getvalue().encode()


@contextmanager
def _file(data: bytes, name: str) -> Iterator[str]:
    with tempfile.TemporaryDirectory() as tmp:
        path = pathlib.Path(tmp) / name
        path.write_bytes(data)
        yield path.as_uri()


def _names(cols: list[dict]) -> list[str]:
    return [c["name"] for c in cols]


@_FAST
@given(_tables(), _EOLS, _NAMES, st.integers(1, 10))
def test_a_file_inside_the_window_reads_back_as_written(table, eol, name, n):
    header, rows = table
    data = _encode(header, rows, eol, tabular._delimiter(name))
    with _file(data, name) as url:
        sch = tabular._schema_csv(url, name)
        pre = tabular._preview_csv(url, name, n)
    fmt = "tsv" if name.lower().endswith(".tsv") else "csv"
    assert sch == {
        "format": fmt,
        "columns": [{"name": h, "type": "string"} for h in header],
        "row_estimate": None,
    }
    assert pre == {
        "format": fmt,
        "columns": sch["columns"],
        "rows": [dict(zip(header, r, strict=True)) for r in rows[:n]],
        "row_estimate": None,
    }


@_FAST
@given(_tables(), _EOLS, _NAMES, st.integers(1, 10), st.integers(1, 120))
def test_a_cut_window_yields_whole_rows_and_flags_any_short_page(table, eol, name, n, window):
    header, rows = table
    data = _encode(header, rows, eol, tabular._delimiter(name))
    want = [dict(zip(header, r, strict=True)) for r in rows]
    with _file(data, name) as url, mock.patch.object(tabular, "_CSV_SNIFF_BYTES", window):
        sch = tabular._schema_csv(url, name)
        pre = tabular._preview_csv(url, name, n)

    # Every returned row is the file's row at its position: never half a row.
    assert len(pre["rows"]) <= n
    assert pre["rows"] == want[: len(pre["rows"])]
    # A page not flagged is complete.
    if "truncated" not in pre:
        assert pre["rows"] == want[:n]
    else:
        assert pre["truncated"] is True and len(data) > window
    # schema and preview agree on the header, and an unflagged one is whole.
    assert _names(pre["columns"]) == _names(sch["columns"])
    if "truncated" not in sch:
        assert _names(sch["columns"]) == header
    else:
        assert sch["truncated"] is True and len(data) > window
    # The header and the line break after it fit: no cut can be reported.
    if len(_encode(header, [], eol, tabular._delimiter(name))) <= window:
        assert "truncated" not in sch
    # Whatever was read went into the answer as JSON.
    json.dumps(pre)


_scalars = st.fixed_dictionaries(
    {
        "i": st.lists(st.one_of(st.none(), st.integers(-(2**63), 2**63 - 1))),
        "s": st.lists(st.one_of(st.none(), _cell)),
        # NaN and infinities are written as JSON's non-standard NaN/Infinity by the
        # server's json.dumps, for head and sql too: a question for the owner, not here.
        "f": st.lists(st.one_of(st.none(), st.floats(allow_nan=False, allow_infinity=False))),
        "b": st.lists(st.one_of(st.none(), st.booleans())),
    }
)


@_FAST
@given(_scalars, st.integers(1, 10))
def test_parquet_preview_is_json_and_agrees_with_the_footer(columns, n):
    rows = min(len(v) for v in columns.values())
    table = pa.table(
        {
            "i": pa.array(columns["i"][:rows], pa.int64()),
            "s": pa.array(columns["s"][:rows], pa.string()),
            "f": pa.array(columns["f"][:rows], pa.float64()),
            "b": pa.array(columns["b"][:rows], pa.bool_()),
            # Never JSON as pyarrow returns them: a nanosecond timestamp, a decimal.
            "ts": pa.array(range(rows), pa.timestamp("ns")),
            "dec": pa.array(range(rows), pa.decimal128(20, 3)),
        }
    )
    buf = io.BytesIO()
    pq.write_table(table, buf)
    with _file(buf.getvalue(), "t.parquet") as url:
        pre = tabular._preview_parquet(url, n)
        sch = tabular._schema_parquet(url)
    assert pre["row_estimate"] == sch["row_estimate"] == rows
    assert pre["columns"] == sch["columns"]
    assert len(pre["rows"]) == min(n, rows)
    assert json.loads(json.dumps(pre["rows"], allow_nan=False)) == pre["rows"]
    for k, row in enumerate(pre["rows"]):
        assert row["i"] == columns["i"][k]
        assert row["s"] == columns["s"][k]
        assert row["f"] == columns["f"][k]
        assert row["b"] == columns["b"][k]
        assert row["ts"] == f"1970-01-01 00:00:00.{k:09d}"
        assert row["dec"] == f"{k}.000"
