# src/data_aggregator_mcp/tabular.py
"""Cheap schema/preview for remote tabular files via the Parquet footer or a CSV
sniff — range reads only, no full scan. Sync libs run in asyncio.to_thread.

Every read goes through ``sourceio.open_source``, never fsspec's HTTP filesystem: that
follows redirects without the egress check, so a public URL could 302 into private space."""

from __future__ import annotations

import asyncio
import csv
import io
import itertools

import pyarrow as pa
import pyarrow.parquet as pq

from data_aggregator_mcp import sourceio

_PARQUET_EXTS = (".parquet", ".pq")
_CSV_SNIFF_BYTES = 64_000
_CUT_MARK = "_"  # see _preview_csv; any character but a quote, delimiter or line break


def _is_parquet(name: str) -> bool:
    return name.lower().endswith(_PARQUET_EXTS)


def _parquet_columns(pf: pq.ParquetFile) -> list[dict]:
    return [{"name": field.name, "type": str(field.type)} for field in pf.schema_arrow]


def _schema_parquet(url: str) -> dict:
    with sourceio.open_source(url) as f:
        pf = pq.ParquetFile(f)
        # An opened ParquetFile always has its footer metadata; the row count is exact.
        return {
            "format": "parquet",
            "columns": _parquet_columns(pf),
            "row_estimate": pf.metadata.num_rows,
        }


def _delimiter(name: str) -> str:
    """The field separator a delimited file's NAME declares. ``.tsv`` read with the
    comma dialect came back as one column holding the whole tab-joined header."""
    return "\t" if name.lower().endswith(".tsv") else ","


def _format(name: str) -> str:
    return "tsv" if _delimiter(name) == "\t" else "csv"


def _read_head_text(url: str, n: int) -> tuple[str, bool]:
    """Up to ``n`` bytes from the start of ``url`` as text, plus whether the file
    continues past them (one byte more is read to tell). A cut window ends anywhere,
    even inside a character: ``_preview_csv`` drops its last record, and a header
    with no line break in the window is reported cut by both readers."""
    with sourceio.open_source(url) as f:
        raw = f.read(n + 1)
    # Decoded as head/sql read it (``sourceio.text_encoding``), so every reader names
    # the columns alike.
    return raw[:n].decode(sourceio.text_encoding(raw), "replace"), len(raw) > n


def _lines(text: str) -> io.StringIO:
    """``text`` for a ``csv`` reader. ``newline=""`` splits on ``\\r``, ``\\n`` and
    ``\\r\\n`` and keeps each, as the csv module requires: split on ``\\n`` alone, a
    file with classic-Mac ``\\r`` line endings was one line the reader refused."""
    return io.StringIO(text, newline="")


def _header(head: str, capped: bool, delimiter: str) -> tuple[list[str], bool]:
    """The window's header names, and whether the window ends inside the header.

    Decided by parsing, not by looking for a line break: ``\\r`` ends a record too,
    and a line break inside a quoted name does not. The cut mark (see
    ``_preview_csv``) appended to a cut window joins the header when the header runs
    to the window's end, and is a record of its own after a whole one."""
    names = next(csv.reader(_lines(head), delimiter=delimiter), [])
    if not capped:
        return names, False
    marked = csv.reader(_lines(head + _CUT_MARK), delimiter=delimiter)
    next(marked)
    return names, next(marked, None) is None


def _schema_csv(url: str, file: str) -> dict:
    head, capped = _read_head_text(url, _CSV_SNIFF_BYTES)
    header, header_cut = _header(head, capped, _delimiter(file))
    out: dict = {
        "format": _format(file),
        "columns": [{"name": h, "type": "string"} for h in header],
        "row_estimate": None,
    }
    if header_cut:
        out["truncated"] = True  # the header itself is wider than the sniff window
    return out


async def schema(url: str, file: str) -> dict:
    if _is_parquet(file):
        return await asyncio.to_thread(_schema_parquet, url)
    return await asyncio.to_thread(_schema_csv, url, file)


def _json_type(t: pa.DataType) -> pa.DataType:
    """The type a column of type ``t`` is cast to before its values leave Arrow.

    A date, time or timestamp has no JSON form, and ``to_pylist`` turns a
    nanosecond one, or one past the year 9999, into an error rather than a value;
    Arrow's own text keeps every digit. A duration becomes its count in the unit its
    column type names. Nested types are mapped through, and anything else is left as
    it is (a dictionary column reads back from Parquet only for text or bytes)."""
    if pa.types.is_duration(t):
        return pa.int64()
    if pa.types.is_timestamp(t) or pa.types.is_date(t) or pa.types.is_time(t):
        return pa.string()
    if pa.types.is_struct(t):
        return pa.struct([f.with_type(_json_type(f.type)) for f in t])
    if pa.types.is_map(t):
        return pa.map_(_json_type(t.key_type), t.item_field.with_type(_json_type(t.item_type)))
    if pa.types.is_large_list(t):
        return pa.large_list(t.value_field.with_type(_json_type(t.value_type)))
    if pa.types.is_fixed_size_list(t):
        return pa.list_(t.value_field.with_type(_json_type(t.value_type)), t.list_size)
    if pa.types.is_list(t):
        return pa.list_(t.value_field.with_type(_json_type(t.value_type)))
    return t


def _json_value(v: object) -> object:
    """``v`` as a JSON value: bytes are read as UTF-8 text, as the CSV sniff reads
    them, and any other object (a decimal, a UUID) by its ``str``."""
    if v is None or isinstance(v, str | int | float):
        return v
    if isinstance(v, bytes):
        return v.decode("utf-8", "replace")
    if isinstance(v, dict):
        return {k: _json_value(x) for k, x in v.items()}
    if isinstance(v, list | tuple):
        return [_json_value(x) for x in v]
    return str(v)


def _json_rows(batch: pa.RecordBatch) -> list[dict]:
    """The batch's rows as JSON objects. The tool's answer is JSON-encoded whole, so a
    value that is not JSON failed the page, not its own cell."""
    target = pa.schema([f.with_type(_json_type(f.type)) for f in batch.schema])
    return [{k: _json_value(v) for k, v in row.items()} for row in batch.cast(target).to_pylist()]


def _preview_parquet(url: str, n: int) -> dict:
    with sourceio.open_source(url) as f:
        pf = pq.ParquetFile(f)
        # An empty Parquet (zero row groups) yields no batches; next() must not raise
        # StopIteration here — asyncio rejects it as a thread-result exception.
        batch = next(pf.iter_batches(batch_size=n), None)
        rows = _json_rows(batch) if batch is not None else []
        return {
            "format": "parquet",
            "columns": _parquet_columns(pf),
            "rows": rows[:n],
            "row_estimate": pf.metadata.num_rows,
        }


def _preview_csv(url: str, file: str, n: int) -> dict:
    head, capped = _read_head_text(url, _CSV_SNIFF_BYTES)
    delimiter = _delimiter(file)
    header, header_cut = _header(head, capped, delimiter)
    rows: list[dict] = []
    if not header_cut:
        # A cut window's last record is half a row: cut mid-line, or at a line break
        # inside a quoted field, which does not end a row. A mark appended after the
        # cut becomes a record of its own when the window happens to end a row, joins
        # the half row when it does not: either way the last record is no row. A
        # window cut inside the header has no rows, and the mark would join a name.
        text = head + _CUT_MARK if capped else head
        reader = csv.DictReader(_lines(text), delimiter=delimiter)
        rows = [dict(row) for row in itertools.islice(reader, n)]
        if capped and next(reader, None) is None:
            rows = rows[:-1]
    cols = [{"name": h, "type": "string"} for h in header]
    out: dict = {"format": _format(file), "columns": cols, "rows": rows, "row_estimate": None}
    if capped and len(rows) < n:
        # The sniff window ran out before `n` rows: say so rather than let a short
        # page read as "the file has only this many rows".
        out["truncated"] = True
    return out


async def preview(url: str, file: str, *, n: int) -> dict:
    if _is_parquet(file):
        return await asyncio.to_thread(_preview_parquet, url, n)
    return await asyncio.to_thread(_preview_csv, url, file, n)
