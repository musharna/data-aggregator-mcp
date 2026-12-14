# src/data_aggregator_mcp/operate.py
"""The `operate` tool: inspect/query a remote tabular file without downloading it."""

from __future__ import annotations

import asyncio

import httpx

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
        for f in files:
            if f.name == requested:
                if not _operable(f):
                    raise OperateNotSupportedError(
                        f"file {requested!r} is not an operable tabular file (need {TABULAR_EXTS})"
                    )
                return f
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


def _cap_result_bytes(result: dict) -> dict:
    """Trim a rows-bearing result so its JSON payload stays under RESULT_BYTE_CAP,
    setting ``truncated`` when rows are dropped. The row cap bounds count; this
    bounds total bytes (1000 wide rows can still be large)."""
    import json

    total = 0
    for i, row in enumerate(result.get("rows") or ()):
        total += len(json.dumps(row, default=str).encode())
        if total > RESULT_BYTE_CAP:
            result["rows"] = result["rows"][:i]
            result["truncated"] = True
            break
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
    # guard the source size. schema/preview use the footer/CSV-sniff (range reads only) and
    # are intentionally NOT gated.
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
