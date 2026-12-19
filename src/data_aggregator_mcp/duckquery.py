# src/data_aggregator_mcp/duckquery.py
"""Hardened DuckDB engine for operate's head/sql/peek ops.

The source, downloaded first by ``sourceio`` when remote, is read eagerly into an in-memory table named ``data``; all external
access (every filesystem, local or remote) is then disabled and the configuration
locked, so a user SELECT cannot read local files, reach the network, write, or
re-enable anything.
Only a single query statement, as DuckDB parses it, is accepted. Sync calls run in
``asyncio.to_thread``; the whole call is wall-clock-bounded by the caller, and when the
caller gives up, the connection is interrupted until its thread ends (see
``_interruptible``).

Security posture (see ``_connect``): the source is materialized via ``CREATE
TABLE`` while the filesystems are still enabled, then we ``SET
enable_external_access=false`` and ``SET lock_configuration=true``. After that point
a crafted ``read_csv_auto('/etc/passwd')`` — or ``'http://169.254.169.254/...'``,
``'s3://...?s3_endpoint=<host>'``, ``'hf://...'`` — raises a ``PermissionException``
instead of returning content, and the user statement cannot re-enable access or
change config (the lock is sticky). Access is switched off wholesale rather than by
naming filesystems: httpfs registers HTTP, S3 (s3/s3a/s3n/r2/gcs) and HuggingFace
filesystems, and a denylist of two left the rest open.
Disabling remote access matters as much as disabling local: with httpfs left loaded, a user
SELECT made the SERVER fetch an arbitrary URL and returned the body as rows. That
is invisible over stdio (the server is the caller's own child, same network
position) but is SSRF with response exfiltration under ``--transport http``, where
the server may sit in a network the caller cannot otherwise reach. Eager
materialization is REQUIRED: DuckDB evaluates a ``CREATE VIEW`` lazily at query
time, i.e. AFTER the lock, which would also block the legitimate source read —
both ``file://`` and bare-path local reads route through ``LocalFileSystem``, so
there is no view-based way to keep the legit read working while the FS is
disabled. ``CREATE TABLE`` does the source read up front, before the lock, and it
reads a local file: a remote source is downloaded first through ``sourceio``, whose
client checks every redirect hop against the egress guard, which httpfs cannot do.
Cost: the source is fully loaded into RAM at connect time, which the caller
bounds.
"""

from __future__ import annotations

import asyncio
import threading
from collections.abc import Callable
from typing import Any

from data_aggregator_mcp import sourceio
from data_aggregator_mcp.errors import ValidationError

_PARQUET_EXTS = (".parquet", ".pq")
DEFAULT_ROW_CAP = 1000

# The SQL the engine runs itself. Module constants, so the case-only rewrites a mutation
# run makes of an inline literal (SQL keywords and names are case-insensitive) cannot
# arise; the tests that drive each statement are named beside it.
_PARQUET_READER = "read_parquet"  # test_peek_format_parity_parquet_vs_csv
_CSV_READER = "read_csv_auto"  # test_peek_format_parity_parquet_vs_csv
# NOT run by the engine: every source reaches DuckDB as a local copy, so httpfs reads
# nothing, and INSTALL downloaded it from extensions.duckdb.org on each host without a
# cached copy (head/sql/peek failed offline). Kept as the statement the tests name.
_LOAD_HTTPFS = "INSTALL httpfs; LOAD httpfs;"  # test_head_sql_peek_need_no_httpfs_extension
# test_local_file_read_rejected, test_user_sql_cannot_reach_the_network_via_any_remote_filesystem
_LOCKDOWN = ("SET enable_external_access=false;", "SET lock_configuration=true;")
_SUMMARIZE = "SUMMARIZE data"  # test_peek_parquet_profile_shape_and_null_rate
_ROW_COUNT = "SELECT COUNT(*) FROM data"  # test_peek_profiles_a_file_with_a_header_and_no_rows
_SUMMARIZE_ONE = (
    "SUMMARIZE SELECT {} FROM data"  # test_peek_scopes_an_out_of_range_statistic_to_its_column
)
# The statistics of a column profile, all None for a column DuckDB could not summarize.
_PROFILE_STATS = (
    "null_percentage",
    "approx_unique",
    "min",
    "max",
    "avg",
    "std",
    "q25",
    "q50",
    "q75",
)
# The DuckDB types (``DuckDBPyType.id``) whose values reach Python as ones json.dumps
# writes: bool, int, float, str (BIT, ENUM, JSON and BIGNUM come as str). See _wire_type.
_JSON_NATIVE = frozenset(
    {
        "boolean",
        "tinyint",
        "smallint",
        "integer",
        "bigint",
        "hugeint",
        "utinyint",
        "usmallint",
        "uinteger",
        "ubigint",
        "uhugeint",
        "float",
        "double",
        "varchar",
        "bit",
        "enum",
        "bignum",
    }
)
# The DuckDB types whose values reach Python whole, as an object the tool layer has a
# stated wire form for (``operate._json_safe``, the same form ``server._jsonable``
# sends): ISO 8601 dates and times, a Decimal's exact digits, binary as base64, a
# UUID's text. These are not cast to DuckDB's text, which is a second form (a space
# before the time, a BLOB's ``\\x00`` escapes) that emptied the tool layer's encoding;
# ``_run`` gives them that one form instead. TIMESTAMP_NS (nanoseconds a datetime
# drops), TIMESTAMPTZ (needs pytz) and INTERVAL (a month is no fixed timedelta) stay
# cast, since Python cannot hold them whole.
_TOOL_LAYER_ENCODED = frozenset(
    {"date", "time", "timestamp", "timestamp_s", "timestamp_ms", "decimal", "blob", "uuid"}
)
_VARCHAR = "VARCHAR"
# How often a timed-out query's connection is interrupted until its thread ends.
_INTERRUPT_EVERY_S = 0.05
# One task per timed-out query, done when its worker thread has ended; held here so none
# is garbage-collected before then. The interrupts themselves come from a thread of their
# own (``_stop``): the loop shutting down cancels these tasks, not the interrupts.
_STOPPING: set[asyncio.Task] = set()


def _reader(url: str, file: str) -> str:
    fn = _PARQUET_READER if file.lower().endswith(_PARQUET_EXTS) else _CSV_READER
    safe = url.replace("'", "''")
    return f"{fn}('{safe}')"


async def _interruptible(fn: Callable[..., dict], *args: Any) -> dict:
    """Run ``fn(*args, opened)`` in a worker thread; ``fn`` passes ``opened`` each
    connection it opens.

    operate's wall-clock limit cancels the await, and a cancelled await does not stop the
    thread it was waiting on: the query ran to its end after the timeout was
    reported. So on cancellation the connection is interrupted until the thread ends. A
    separate thread does that, and the cancellation is not held up for it: an interrupt
    does not stop a source download in progress, only the work after it, so waiting here
    would stretch the limit to the length of the download. A thread, not a task: a task
    is cancelled when the loop shuts down (the server exiting right after a timeout), and
    the query then ran to its end, holding up the exit, with nothing to interrupt it.
    """
    cons: list[Any] = []
    ended = threading.Event()

    def work() -> dict:
        try:
            return fn(*args, cons.append)
        finally:
            ended.set()

    task = asyncio.ensure_future(asyncio.to_thread(work))
    try:
        # Not asyncio.shield: from Python 3.14 a cancelled shield logs the inner task's
        # exception itself, so the interrupt was reported however its outcome was taken.
        # A cancelled wait() leaves the task running and adds no callback of its own.
        await asyncio.wait({task})
    except asyncio.CancelledError:
        task.add_done_callback(_discard_outcome)
        # Not the default executor: its threads may all be busy with the queries to stop.
        threading.Thread(target=_stop, args=(ended, cons), name="duckquery-stop").start()
        stopping = asyncio.ensure_future(asyncio.wait({task}))
        _STOPPING.add(stopping)
        stopping.add_done_callback(_STOPPING.discard)
        raise
    return task.result()


def _discard_outcome(task: asyncio.Future) -> None:
    # Nobody waits for this answer any more (the caller was told it timed out); taking
    # the outcome keeps asyncio from reporting the interrupt as an unretrieved error.
    if not task.cancelled():
        task.exception()


def _stop(ended: threading.Event, cons: list[Any]) -> None:
    # ``ended``, not the asyncio task: a task's state is set on its loop, so once the loop
    # has shut down it never reads done.
    while not ended.is_set():
        _interrupt(cons)
        ended.wait(_INTERRUPT_EVERY_S)


def _interrupt(cons: list[Any]) -> None:
    import duckdb

    for con in cons:
        try:
            con.interrupt()
        except duckdb.ConnectionException:
            # The thread closed it between two interrupts: its work is over.
            continue


def _validate_select(query: str) -> str:
    """Refuse anything but one query statement, as DuckDB's own parser reads it.

    A text check could not tell a ``;`` between statements from one inside a string
    (``WHERE go = 'GO:1;GO:2'`` was refused), and its prefix regex refused DuckDB's own
    query forms (``FROM data``, a leading comment). Malformed SQL raises DuckDB's
    ``ParserException`` here, before the source is downloaded.
    """
    import duckdb

    statements = duckdb.extract_statements(query)
    if len(statements) > 1:
        raise ValidationError("operate sql accepts a single statement only")
    if not statements or statements[0].type != duckdb.StatementType.SELECT:
        raise ValidationError("operate sql accepts a read-only SELECT/WITH query only")
    return query


def _connect(url: str, file: str, max_bytes: int, opened: Callable[[Any], None]):
    import duckdb

    con = duckdb.connect(database=":memory:")
    # The callers close the connection this returns; one this raises from, they never
    # see, so it is closed here (a refused download, a source DuckDB cannot read).
    try:
        opened(con)  # before the first statement, so every statement can be interrupted
        # Eager read FIRST (both filesystems still enabled), then lock them down. See the
        # module docstring: a CREATE VIEW would be evaluated lazily after the lock and
        # would block the legit source read too, so we materialize a TABLE here.
        # DuckDB never sees a remote URL: httpfs follows redirects with no egress check, so a
        # public record URL that 302s into private space had its body read. sourceio
        # downloads it through the guarded client and DuckDB reads the local copy, refused
        # once it runs past max_bytes, since the table below holds all of it in memory.
        with (
            sourceio.local_copy(url, max_bytes=max_bytes) as local,
            sourceio.utf8_copy(local) as readable,
        ):
            con.execute(f"CREATE TABLE data AS SELECT * FROM {_reader(readable, file)};")  # nosec B608 - url is ''-escaped in _reader
        # The source is in memory by this line, so nothing downstream needs any file or
        # network access: turn ALL of it off. Naming filesystems to disable was a denylist
        # that httpfs outgrows — it also registers S3 (s3/s3a/s3n/r2/gcs) and HuggingFace
        # (hf://) filesystems, and with only Local+HTTP disabled a user SELECT read public
        # buckets and, via a per-URL s3_endpoint, connected to any host.
        for statement in _LOCKDOWN:
            con.execute(statement)
    except BaseException:
        con.close()
        raise
    return con


def _run(
    url: str, file: str, sql: str, row_cap: int, max_bytes: int, opened: Callable[[Any], None]
) -> dict:
    con = _connect(url, file, max_bytes, opened)
    try:
        # The cap is put on the parsed query, not appended to its text: a trailing
        # ``--`` in the user's SQL commented out an appended ``) LIMIT n``, so a query
        # ending ``... ) --`` fetched every row of a cross join into Python.
        rel = con.sql(sql).limit(row_cap + 1)
        names = _unique_names([d[0] for d in rel.description])
        cols = [{"name": n, "type": str(d[1])} for n, d in zip(names, rel.description, strict=True)]
        rows = _as_json(rel).fetchall()
    finally:
        con.close()
    truncated = len(rows) > row_cap
    rows = rows[:row_cap]
    # Imported here: operate imports this module when it first runs an op.
    from data_aggregator_mcp.operate import _json_safe

    return {
        "columns": cols,
        "rows": _json_safe(_records([c["name"] for c in cols], rows)),
        "truncated": truncated,
    }


def _wire_type(t: Any) -> Any:
    """The type a result column is cast to before Python reads it: ``t`` itself when
    DuckDB hands Python its values as ones ``json.dumps`` writes or ones the tool layer
    encodes (``_TOOL_LAYER_ENCODED``), else the same shape with every other leaf type as
    VARCHAR, or ``None`` when no type can hold it (see ``_case_twins``).

    An INTERVAL reached Python as a timedelta (a month taken as 30 days), and a
    TIMESTAMPTZ failed to reach it at all without ``pytz``, which is not a dependency:
    ``operate`` answered with an error for any source with such a column. DuckDB's own
    text for each is exact. Unknown types are cast too, so a type DuckDB adds later
    cannot reach the wire unconverted.
    """
    import duckdb

    kind = t.id
    if kind in _JSON_NATIVE or kind in _TOOL_LAYER_ENCODED:
        return t
    if kind in ("list", "array", "map"):
        kids = [child for name, child in t.children if name != "size"]
        wired = [_wire_type(child) for child in kids]
        if None in wired:
            return None
        if kind == "map":
            key, value = wired
            return duckdb.map_type(key, value)
        [child] = wired
        if kind == "array":
            return duckdb.array_type(child, dict(t.children)["size"])
        return duckdb.list_type(child)
    if kind in ("struct", "union"):
        # A union's first child is its tag.
        members = t.children[1:] if kind == "union" else t.children
        names = [name for name, _ in members]
        wired = [(name, _wire_type(child)) for name, child in members]
        if all(w == child for (_, w), (_, child) in zip(wired, members, strict=True)):
            return t
        if _case_twins(names) or any(w is None for _, w in wired):
            return None
        if all(names):
            fields = dict(wired)
            return duckdb.union_type(fields) if kind == "union" else duckdb.struct_type(fields)
        # An unnamed struct, ``(1, 2)``, has no names to rebuild it with: it is its text.
    return duckdb.sqltype(_VARCHAR)


def _case_twins(names: list[str]) -> bool:
    """Whether two member names of a struct are one name to DuckDB's binder, which
    compares them without case. DuckDB refuses such a struct in its own syntax, but
    ``json_transform`` builds one (members ``a`` and ``A``), and the binder then refuses
    to cast it to any type, VARCHAR included: the rebuilt type failed the whole call on
    that one column. Such a column is written by ``to_json`` instead (``_as_json``)."""
    folded = [name.lower() for name in names if name]
    return len(set(folded)) != len(folded)


def _as_json(rel: Any) -> Any:
    """``rel`` with each column cast to its ``_wire_type``, or written as JSON text by
    ``to_json`` when no type can hold it. Columns are named by position (``#n``), since a
    result's names may repeat; a column already JSON-native is left as it is."""
    types = rel.types
    wire = [_wire_type(t) for t in types]
    if wire == types:
        return rel
    return rel.project(
        ", ".join(
            f"#{i}" if w == t else f"to_json(#{i})" if w is None else f"CAST(#{i} AS {w})"
            for i, (t, w) in enumerate(zip(types, wire, strict=True), 1)
        )
    )


def _unique_names(names: list[str]) -> list[str]:
    """Each column's key in a row: its name, or, for a name an earlier column already
    holds, the name with the first ``_n`` suffix no column holds (DuckDB's own suffix).

    A row is a dict, so the second ``x`` of ``SELECT 1 AS x, 2 AS x`` overwrote the first,
    and a self-join lost the left table's values. Only an exact repeat is renamed: ``X``
    and ``x`` are two keys already.
    """
    taken = set(names)
    seen: set[str] = set()
    out = []
    for name in names:
        key = name
        if key in seen:
            n = 1
            while f"{name}_{n}" in taken:
                n += 1
            key = f"{name}_{n}"
            taken.add(key)
        seen.add(key)
        out.append(key)
    return out


def _ident(name: str) -> str:
    """``name`` as one quoted SQL identifier, whatever it holds."""
    return '"' + name.replace('"', '""') + '"'


def _records(names: list[str], rows: list[tuple]) -> list[dict]:
    # Each row is zipped with the column names of its own result, so the lengths always
    # match and strict=True/False/None behave alike; test_sql_rows_and_columns_are_mapped_exactly
    # and test_peek_profile_is_mapped_field_by_field pin the mapping.
    return [dict(zip(names, r, strict=True)) for r in rows]  # pragma: no mutate


async def run_sql(
    url: str,
    file: str,
    query: str,
    *,
    row_cap: int = DEFAULT_ROW_CAP,
    max_bytes: int = sourceio.SOURCE_BYTE_CEILING,
) -> dict:
    sql = _validate_select(query)
    return await _interruptible(_run, url, file, sql, row_cap, max_bytes)


async def run_head(
    url: str,
    file: str,
    *,
    n: int,
    columns: list[str] | None,
    max_bytes: int = sourceio.SOURCE_BYTE_CEILING,
) -> dict:
    proj = ", ".join(_ident(c) for c in columns) if columns else "*"
    return await _interruptible(_run, url, file, f"SELECT {proj} FROM data", n, max_bytes)  # nosec B608 - proj is '"'-quoted


def _normalize_summary_row(d: dict) -> dict:
    """Map one DuckDB ``SUMMARIZE`` row to a JSON-safe, honestly-named column profile.

    SUMMARIZE hands back ``column_name, column_type, min, max, approx_unique, avg, std,
    q25, q50, q75, count, null_percentage``. We surface a normalized subset:

    - ``null_percentage`` is coerced to a real ``float`` (DuckDB returns a Decimal), and
      is ``None`` for a file with no rows (DuckDB answers NULL: there is no percentage).
    - ``approx_unique`` keeps its name — it is an APPROXIMATE distinct count (HyperLogLog),
      never an exact ``distinct``/``unique``.
    - ``min``/``max`` are stringified (column-type-dependent) for a uniform wire type;
      ``None`` stays ``None``.
    - ``avg``/``std``/``q25``/``q50``/``q75`` are present (as str) for numeric columns and
      ``None`` for text columns — a ``None`` honestly means "not applicable", never a
      fabricated ``0``.
    - the per-column ``count`` is OMITTED: SUMMARIZE ``count`` is the TOTAL row count (same
      for every column), NOT the non-null count, so surfacing it as "count" would mislead.
      The top-level ``row_count`` plus ``null_percentage`` already give non-null counts.
    """

    def _s(v: object) -> str | None:
        return None if v is None else str(v)

    return {
        "column_name": str(d["column_name"]),
        "column_type": str(d["column_type"]),
        "null_percentage": None if d["null_percentage"] is None else float(d["null_percentage"]),
        "approx_unique": None if d["approx_unique"] is None else int(d["approx_unique"]),
        "min": _s(d["min"]),
        "max": _s(d["max"]),
        "avg": _s(d["avg"]),
        "std": _s(d["std"]),
        "q25": _s(d["q25"]),
        "q50": _s(d["q50"]),
        "q75": _s(d["q75"]),
    }


def _peek(url: str, file: str, max_bytes: int, opened: Callable[[Any], None]) -> dict:
    # REUSE the hardened lockdown engine (no FS re-enable)
    con = _connect(url, file, max_bytes, opened)
    try:
        profile = _profile(con)
        row_count = con.execute(_ROW_COUNT).fetchone()[0]
    finally:
        con.close()
    return {"row_count": int(row_count), "columns": profile}


def _summarize(con: Any, sql: str) -> list[dict]:
    rel = con.execute(sql)
    rows = _records([d[0] for d in rel.description], rel.fetchall())
    return [_normalize_summary_row(d) for d in rows]


def _profile(con: Any) -> list[dict]:
    """One profile per column of ``data``, in order.

    DuckDB fails a whole ``SUMMARIZE`` when one column's statistic is out of range: the
    standard deviation of any DOUBLE column holding an infinity, or values whose squares
    overflow, raises, and one such column failed the peek of every column. So a failed
    SUMMARIZE is retried column by column, and a column that fails on its own carries
    DuckDB's error in ``error``, its statistics ``None``.
    """
    import duckdb

    try:
        return _summarize(con, _SUMMARIZE)
    except duckdb.OutOfRangeException:
        pass
    profile: list[dict] = []
    data = con.table("data")
    for name, type_ in zip(data.columns, data.types, strict=True):
        try:
            profile += _summarize(con, _SUMMARIZE_ONE.format(_ident(name)))
        except duckdb.OutOfRangeException as exc:
            stats = dict.fromkeys(_PROFILE_STATS)
            profile.append(
                {"column_name": name, "column_type": str(type_), **stats, "error": str(exc)}
            )
    return profile


async def run_peek(url: str, file: str, *, max_bytes: int = sourceio.SOURCE_BYTE_CEILING) -> dict:
    return await _interruptible(_peek, url, file, max_bytes)
