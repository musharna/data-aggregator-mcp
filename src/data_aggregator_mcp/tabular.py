# src/data_aggregator_mcp/tabular.py
"""Cheap schema/preview for remote tabular files via the Parquet footer or a CSV
sniff — range reads only, no full scan; a Parquet preview reads the row groups of its
first rows, held to the operate ceiling. Sync libs run in asyncio.to_thread.

Every read goes through ``sourceio.open_source``, never fsspec's HTTP filesystem: that
follows redirects without the egress check, so a public URL could 302 into private space."""

from __future__ import annotations

import asyncio
import csv
import io
import itertools
from typing import IO

import pyarrow as pa
import pyarrow.parquet as pq

from data_aggregator_mcp import sourceio
from data_aggregator_mcp.duckquery import _unique_names
from data_aggregator_mcp.errors import OperateNotSupportedError

_PARQUET_EXTS = (".parquet", ".pq")
_PARQUET_MAGIC = b"PAR1"
# The tail a Parquet preview reads first: the footer of a file of a few dozen columns
# fits, and it is the most read before the footer says what the rest will cost.
_FOOTER_GUESS = 16_384
# The widest gap between two column chunks that Arrow reads through to join them into one
# read (``hole_size_limit`` of its default ``CacheOptions``, which pyarrow's
# ``ParquetFile`` does not expose).
_ARROW_JOINED_GAP = 8192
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
    value that is not JSON failed the page, not its own cell.

    Read column by column and keyed by ``_unique_names``, as ``head`` and ``sql`` key
    theirs: ``to_pylist`` keys each row by column name, so of two columns named ``v``
    only the last one's value reached the caller."""
    target = pa.schema([f.with_type(_json_type(f.type)) for f in batch.schema])
    cast = batch.cast(target)
    keys = _unique_names(cast.schema.names)
    values = [column.to_pylist() for column in cast.columns]
    return [
        {k: _json_value(column[i]) for k, column in zip(keys, values, strict=True)}
        for i in range(cast.num_rows)
    ]


def _within_ceiling(size: int, what: str) -> None:
    """Refuse a preview whose reads would come to ``size`` bytes in all, past the operate
    ceiling, before the read that would pass it is made. ``operate`` does not gate
    preview by the file's size, since a preview reads only part of it; this holds the
    whole of that part, every read counted, to the same bound."""
    ceiling = sourceio.SOURCE_BYTE_CEILING
    if size > ceiling:
        raise OperateNotSupportedError(
            f"preview reads {what}, {size} bytes in all, over the operate ceiling of "
            f"{ceiling}; use fetch instead"
        )


def _read_footer(f: IO[bytes]) -> tuple[pq.FileMetaData, int]:
    """The file's footer metadata, and the bytes read to get it: one read of the last
    ``_FOOTER_GUESS`` bytes (never more than the ceiling), and, for a longer footer, a
    second read of the part the first missed, made only when the two fit the ceiling.

    Read here rather than by ``ParquetFile``, whose first read takes the last 64 KiB,
    and whose second takes whatever length the footer claims: neither was measured
    against anything. A tail that is no Parquet footer is refused by pyarrow."""
    size = f.seek(0, io.SEEK_END)
    start = max(0, size - min(_FOOTER_GUESS, sourceio.SOURCE_BYTE_CEILING))
    f.seek(start)
    tail = f.read(size - start)
    if tail.endswith(_PARQUET_MAGIC):
        need = int.from_bytes(tail[-8:-4], "little") + 8
        if len(tail) < need <= size:
            _within_ceiling(need, "its footer")
            f.seek(size - need)
            tail = f.read(need - len(tail)) + tail
    return pq.read_metadata(pa.BufferReader(tail)), len(tail)


def _first_row_groups(meta: pq.FileMetaData, n: int) -> list[int]:
    """The row groups the first ``n`` rows lie in: the ones a preview reads, since the
    first batch is filled across row groups."""
    groups: list[int] = []
    rows = 0
    for i in range(meta.num_row_groups):
        if rows >= n:
            break
        groups.append(i)
        rows += meta.row_group(i).num_rows
    return groups


def _row_groups_bytes(meta: pq.FileMetaData, groups: list[int]) -> int:
    """The bytes reading ``groups`` costs, at most: every column chunk whole, plus each
    gap between two chunks that is short enough for Arrow to read them as one."""
    chunks: list[tuple[int, int]] = []
    for i in groups:
        group = meta.row_group(i)
        for j in range(group.num_columns):
            column = group.column(j)
            size = column.total_compressed_size
            # A dictionary page, when there is one, comes before the data pages.
            start = min(
                column.dictionary_page_offset or column.data_page_offset, column.data_page_offset
            )
            chunks.append((start, start + size))
    chunks.sort()
    gaps = (after - end for (_, end), (after, _) in itertools.pairwise(chunks))
    return sum(end - start for start, end in chunks) + sum(
        gap for gap in gaps if 0 < gap <= _ARROW_JOINED_GAP
    )


def _preview_parquet(url: str, n: int) -> dict:
    with sourceio.open_source(url) as f:
        meta, footer_bytes = _read_footer(f)
        groups = _first_row_groups(meta, n)
        # One total: the footer already read and the row groups still to read.
        _within_ceiling(
            footer_bytes + _row_groups_bytes(meta, groups),
            "its footer and the row groups of its first rows",
        )
        # ``pre_buffer`` joins neighbouring column chunks into one read. Without it each
        # chunk is a read, so a remote file cost one request per column. It buffers every
        # row group it is given, so it is given only the ones the first rows lie in.
        pf = pq.ParquetFile(f, metadata=meta, pre_buffer=True)
        # An empty Parquet (zero row groups) yields no batches; next() must not raise
        # StopIteration here — asyncio rejects it as a thread-result exception.
        batch = next(pf.iter_batches(batch_size=n, row_groups=groups), None)
        rows = _json_rows(batch) if batch is not None else []
        return {
            "format": "parquet",
            "columns": _parquet_columns(pf),
            "rows": rows[:n],
            "row_estimate": pf.metadata.num_rows,
        }


def _csv_row(keys: list[str], cells: list[str]) -> dict:
    """One record as a row of the declared columns, by position: a missing cell is None
    and a cell past the header is dropped. ``csv.DictReader`` keyed by name, so a
    repeated header kept only its last value, and the cells past the header went under
    a key ``None``, which reached the wire as ``"null"``."""
    return dict(itertools.zip_longest(keys, cells[: len(keys)]))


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
        reader = csv.reader(_lines(text), delimiter=delimiter)
        next(reader, None)  # the header, read by _header
        # A blank line is no row (DictReader skipped it too).
        records = (cells for cells in reader if cells)
        keys = _unique_names(header)
        rows = [_csv_row(keys, cells) for cells in itertools.islice(records, n)]
        if capped and next(records, None) is None:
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
