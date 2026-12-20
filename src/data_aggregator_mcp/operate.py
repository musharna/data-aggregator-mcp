# src/data_aggregator_mcp/operate.py
"""The `operate` tool: inspect/query a remote tabular file without downloading it."""

from __future__ import annotations

import asyncio

import httpx
from pydantic_core import to_jsonable_python

from data_aggregator_mcp import egress, fetch_gate, router, sourceio
from data_aggregator_mcp.errors import (
    FetchNotSupportedError,
    OperateNotSupportedError,
    ValidationError,
)
from data_aggregator_mcp.models import FileEntry

ROW_CAP = 1000
RESULT_BYTE_CAP = 5_000_000
WALL_TIMEOUT_S = 30.0
DEFAULT_ROWS = 20  # head/preview rows when the caller names none; the tool spec advertises it
# head/sql/peek eager-load the whole file into RAM; refuse larger sources. Checked here
# against the declared size, and passed to the download, which refuses to run past it.
SOURCE_BYTE_CEILING = sourceio.SOURCE_BYTE_CEILING

MISSING_EXTRA_MSG = (
    "operate-on-data needs the optional extra: install `data-aggregator-mcp[operate]` "
    "(adds duckdb + pyarrow + fsspec)."
)

try:  # the heavy deps are import-guarded so the base install stays light
    import duckdb  # noqa: F401
    import pyarrow  # noqa: F401

    OPERATE_AVAILABLE = True
except ImportError:
    OPERATE_AVAILABLE = False

TABULAR_EXTS = (".parquet", ".pq", ".csv", ".tsv")
OPERATE_MODES = ("schema", "preview", "head", "sql", "peek")


def _operable(f: FileEntry) -> bool:
    return bool(f.url) and f.name.lower().endswith(TABULAR_EXTS)


def _select_file(files: list[FileEntry], requested: str | None) -> FileEntry:
    operable = [f for f in files if _operable(f)]
    if requested is not None:
        # Every entry by that name is judged, not the first: a record can list a name
        # twice, once with no URL, and the one with a URL is the one that can be read.
        for f in operable:
            if f.name == requested:
                return f
        if any(f.name == requested for f in files):
            raise OperateNotSupportedError(
                f"file {requested!r} is not an operable tabular file (need {TABULAR_EXTS})"
            )
        raise OperateNotSupportedError(f"file {requested!r} not found in record")
    if len(operable) == 1:
        return operable[0]
    if not operable:
        raise OperateNotSupportedError(
            "no operable tabular file in this record; resolve it and fetch instead"
        )
    raise OperateNotSupportedError(
        "record has multiple operable files; pass file=<name> — options: "
        + ", ".join(f.name for f in operable)
    )


def _source_size(url: str) -> int | None:
    """Best-effort source byte size (HEAD for http, through the egress-guarded client;
    stat for file://). Returns None when the server exposes no content-length. A real
    I/O error propagates (fail loud)."""
    return sourceio.size(url)


_JSON_KEYS = (str, int, float, bool, type(None))  # the dict keys json.dumps accepts


def _wire_form(value: object) -> object:
    """``value`` as the tool layer sends it (``server._jsonable``): ISO 8601 dates and
    times, a ``Decimal`` as its exact digits, binary as base64, anything else with no
    encoding as its ``str``."""
    return to_jsonable_python(value, fallback=str, bytes_mode="base64", inf_nan_mode="null")


def _json_safe(value: object) -> object:
    """``value`` with every part JSON has no form for given its wire form.

    The engines hand back the date, datetime, Decimal and bytes objects of a file's
    typed columns, and a MAP column as a dict keyed by them; plain ``json.dumps``
    refuses all of these (a key even with ``default=``), so the byte cap below could not
    measure such a row. Each is given the form the tool layer sends, so the cap measures
    what goes on the wire. A ``str()`` here was not that form: a BLOB cell reached the
    client as ``"b'\\x00\\xff'"``, not the base64 the tool layer encodes bytes in.
    """
    if isinstance(value, dict):
        out: dict[object, object] = {}
        for k, v in value.items():
            if not isinstance(k, _JSON_KEYS):
                key = _wire_form(k)
                k = key if isinstance(key, str) else str(k)
            out[k] = _json_safe(v)
        return out
    if isinstance(value, list | tuple):
        return [_json_safe(v) for v in value]
    if isinstance(value, _JSON_KEYS):
        return value
    return _wire_form(value)


def _cap_result_bytes(result: dict) -> dict:
    """Make a rows-bearing result's rows JSON-encodable and trim them so their JSON
    stays under RESULT_BYTE_CAP, setting ``truncated`` when rows are dropped. The row
    cap bounds count; this bounds total bytes (1000 wide rows can still be large)."""
    import json

    if not result.get("rows"):
        return result
    kept: list = []
    total = 0
    for row in result["rows"]:
        safe = _json_safe(row)
        total += len(json.dumps(safe).encode())
        if total > RESULT_BYTE_CAP:
            result["truncated"] = True
            break
        kept.append(safe)
    result["rows"] = kept
    return result


async def run(
    client: httpx.AsyncClient,
    resource_id: str,
    op: str,
    *,
    file: str | None = None,
    query: str | None = None,
    n: int = DEFAULT_ROWS,
    columns: list[str] | None = None,
) -> dict:
    if not OPERATE_AVAILABLE:
        raise OperateNotSupportedError(MISSING_EXTRA_MSG)
    if op not in OPERATE_MODES:
        raise ValidationError(f"unknown op {op!r}; expected one of {OPERATE_MODES}")
    if op == "sql" and not query:
        raise ValidationError("op='sql' requires a query")
    # Checked before any I/O and for every op: a non-positive row count is a caller error,
    # not an empty page (head n=-3 reached duckdb's LIMIT; preview n=0 crashed pyarrow).
    if isinstance(n, bool) or not isinstance(n, int) or n < 1:
        raise ValidationError(f"n must be a positive integer; got {n!r}")
    # The projection iterates columns, so a bare str would name one column per character.
    if columns is not None and (
        not isinstance(columns, list | tuple) or not all(isinstance(c, str) for c in columns)
    ):
        raise ValidationError(f"columns must be a list of column names; got {columns!r}")

    from data_aggregator_mcp import duckquery, tabular

    resource = await router.resolve(client, resource_id)
    # operate downloads the same bytes fetch would: a record fetch refuses (Dryad's
    # downloads are bot-challenge gated) is refused here too, with fetch's reason.
    if (why := fetch_gate.refusal(resource)) is not None:
        raise FetchNotSupportedError(why)
    target = _select_file(resource.files, file)
    # _select_file only returns operable files, and _operable() requires a truthy url,
    # so target.url is guaranteed non-None here. Bind it to a local str so the narrowed
    # type survives into the _go() closure (a captured attribute would widen back).
    assert target.url is not None
    url = target.url

    # Fix 4: scheme allowlist — allow http/https unconditionally; allow file://
    # only when DATA_AGGREGATOR_MCP_ALLOW_FILE_URLS=1 (test suite sets this via
    # monkeypatch for its local fixture URLs). Any other scheme is rejected.
    import os

    _scheme = egress.split_url(url, what=f"operate {target.name!r}").scheme.lower()
    _allow_file = os.environ.get("DATA_AGGREGATOR_MCP_ALLOW_FILE_URLS") == "1"
    if _scheme not in ("http", "https") and not (_scheme == "file" and _allow_file):
        # Deliberately does NOT name the file:// opt-in env var: a user-facing error
        # should not coach the caller into switching a security control off. The escape
        # hatch is documented in the comment above for operators, where it belongs.
        raise OperateNotSupportedError(
            f"URL scheme {_scheme!r} is not allowed for operate (only http/https): {url}"
        )

    # The scheme allowlist says HOW we may fetch; it says nothing about WHERE. duckquery's
    # filesystem lock cannot help either — it is applied after the source is materialized,
    # by necessity — so the source URL has to be judged here, before any request goes out.
    await egress.assert_public_url(url, what=f"operate {target.name!r}")

    n = min(n, ROW_CAP)

    # head/sql/peek eager-load the whole remote file into memory (DuckDB materializes it
    # before locking down the local FS; peek's SUMMARIZE scans the materialized table), so
    # guard the source size. schema/preview read only the footer, a CSV sniff or a Parquet
    # file's first row group, so are intentionally NOT gated by the file's size; tabular
    # holds what a Parquet preview reads to the ceiling itself.
    if op in ("head", "sql", "peek"):
        size = await asyncio.to_thread(_source_size, url)
        if size is not None and size > SOURCE_BYTE_CEILING:
            raise OperateNotSupportedError(
                f"{target.name!r} is {size} bytes, over the operate ceiling of "
                f"{SOURCE_BYTE_CEILING}; head/sql load the whole file into memory — use fetch instead"
            )

    async def _go() -> dict:
        if op == "schema":
            return await tabular.schema(url, target.name)
        if op == "preview":
            return await tabular.preview(url, target.name, n=n)
        # The declared size was checked above; the download itself is held to the same
        # ceiling, since a server may declare none or understate it.
        ceiling = SOURCE_BYTE_CEILING
        if op == "head":
            return await duckquery.run_head(
                url, target.name, n=n, columns=columns, max_bytes=ceiling
            )
        if op == "peek":
            # peek takes no user SQL and ignores query/n/columns.
            return await duckquery.run_peek(url, target.name, max_bytes=ceiling)
        # reached only when op == "sql", which the line-113 guard requires a query for.
        assert query is not None
        return await duckquery.run_sql(url, target.name, query, row_cap=ROW_CAP, max_bytes=ceiling)

    try:
        result = await asyncio.wait_for(_go(), timeout=WALL_TIMEOUT_S)
    except TimeoutError as exc:
        raise OperateNotSupportedError(
            f"operate op={op!r} exceeded {WALL_TIMEOUT_S}s wall-clock limit"
        ) from exc
    result = _cap_result_bytes(result)
    result["file"] = target.name
    result["op"] = op
    return result
