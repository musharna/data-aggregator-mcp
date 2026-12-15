"""Audit: operate when an optional package, DuckDB extension or source file is absent.

``operate`` is the one tool behind an optional extra (``[operate]``: duckdb, pyarrow,
fsspec). Its gate (``operate.OPERATE_AVAILABLE``) is computed at import, so the
package-absent tests run a fresh interpreter with the package blocked in ``sys.modules``
(``None`` there makes ``import`` raise ``ModuleNotFoundError``, as a missing package
does). Every read is local or from a listener on 127.0.0.1: no test here reaches the
network, including DuckDB's extension repository.
"""

from __future__ import annotations

import json
import os
import pathlib
import socket
import subprocess
import sys

import httpx
import pytest

pytest.importorskip("duckdb")
pytest.importorskip("pyarrow")
pytest.importorskip("fsspec")

import duckdb  # noqa: E402

from data_aggregator_mcp import duckquery, egress, operate, router  # noqa: E402
from data_aggregator_mcp.errors import NotFoundError, OperateNotSupportedError  # noqa: E402
from data_aggregator_mcp.models import DataResource, FileEntry  # noqa: E402
from tests._listeners import listener, serve  # noqa: E402

REPO = pathlib.Path(__file__).resolve().parents[1]
CSV = b"a,b\n1,x\n2,y\n"
CSV_COLUMNS_TEXT = [{"name": "a", "type": "string"}, {"name": "b", "type": "string"}]
CSV_COLUMNS_SQL = [{"name": "a", "type": "BIGINT"}, {"name": "b", "type": "VARCHAR"}]
CSV_ROWS = [{"a": 1, "b": "x"}, {"a": 2, "b": "y"}]
MISSING = f"[OperateNotSupportedError] {operate.MISSING_EXTRA_MSG}"

# Run in a fresh interpreter: blocks the packages named in argv[1] BEFORE the package is
# imported (so the import-time gate sees them missing), points one record at argv[2],
# runs each op in argv[3] and prints what each returned or raised. The httpfs INSTALL is
# replaced so the child never reaches DuckDB's extension repository; the test of that
# install is test_head_sql_peek_need_no_httpfs_extension below.
_CHILD = r"""
import asyncio, json, sys
for name in json.loads(sys.argv[1]):
    sys.modules[name] = None
import httpx
from data_aggregator_mcp import operate, router
from data_aggregator_mcp.models import DataResource, FileEntry

async def resolve(client, rid):
    return DataResource(id="zenodo:1", source="zenodo", kind="dataset", title="t",
                        files=[FileEntry(name="t.csv", url=sys.argv[2])])

router.resolve = resolve

async def main():
    out = {"available": operate.OPERATE_AVAILABLE}
    if "duckdb" not in json.loads(sys.argv[1]):
        from data_aggregator_mcp import duckquery
        duckquery._LOAD_HTTPFS = "SELECT 1;"
    async with httpx.AsyncClient() as c:
        for op in json.loads(sys.argv[3]):
            try:
                r = await operate.run(c, "zenodo:1", op, query="SELECT * FROM data")
                out[op] = {"columns": r["columns"], "rows": r.get("rows")}
            except Exception as e:
                out[op] = {"raised": type(e).__name__, "text": str(e)}
    import data_aggregator_mcp.server  # the server still loads with the package gone
    print(json.dumps(out))

asyncio.run(main())
"""


def _child(blocked: list[str], url: str, ops: list[str]) -> dict:
    env = {k: v for k, v in os.environ.items() if not k.startswith("DATA_AGGREGATOR_MCP_")}
    env[egress.ALLOW_PRIVATE_ENV] = "1"  # the listener is on 127.0.0.1
    proc = subprocess.run(
        [sys.executable, "-c", _CHILD, json.dumps(blocked), url, json.dumps(ops)],
        capture_output=True,
        text=True,
        cwd=REPO,
        env=env,
        timeout=120,
        check=False,
    )
    assert proc.returncode == 0, proc.stderr
    return json.loads(proc.stdout.strip().splitlines()[-1])


def _install(monkeypatch, *files: FileEntry) -> list[str]:
    """Every resolve returns a record of ``files``; return the ids resolved."""
    calls: list[str] = []

    async def resolve(client, rid):
        calls.append(rid)
        return DataResource(
            id="zenodo:1", source="zenodo", kind="dataset", title="t", files=list(files)
        )

    monkeypatch.setattr(router, "resolve", resolve)
    monkeypatch.setattr(operate, "OPERATE_AVAILABLE", True)
    monkeypatch.setenv("DATA_AGGREGATOR_MCP_ALLOW_FILE_URLS", "1")
    return calls


def _local_csv(tmp_path: pathlib.Path) -> FileEntry:
    path = tmp_path / "t.csv"
    path.write_bytes(CSV)
    return FileEntry(name="t.csv", url=path.as_uri())


async def _outcome(client: httpx.AsyncClient, op: str) -> dict:
    try:
        r = await operate.run(client, "zenodo:1", op, query="SELECT * FROM data")
    except Exception as e:  # noqa: BLE001 - the test records which type leaves operate
        return {"raised": type(e).__name__, "text": str(e)}
    return {"columns": r["columns"], "rows": r.get("rows")}


# --- the gate -----------------------------------------------------------------------------


async def test_gate_refuses_every_op_before_resolving_when_the_extra_is_absent(
    monkeypatch, tmp_path
):
    """With the extra absent, every op (an unknown one too) is refused with the install
    hint, before the record is resolved; with it present the same call answers."""
    calls = _install(monkeypatch, _local_csv(tmp_path))
    monkeypatch.setattr(duckquery, "_LOAD_HTTPFS", "SELECT 1;")
    async with httpx.AsyncClient() as c:
        monkeypatch.setattr(operate, "OPERATE_AVAILABLE", False)
        for op in (*operate.OPERATE_MODES, "describe"):
            with pytest.raises(OperateNotSupportedError) as info:
                await operate.run(c, "zenodo:1", op, query="SELECT 1")
            assert str(info.value) == MISSING
        assert calls == []
        # positive control: the extra present, the same record answers
        monkeypatch.setattr(operate, "OPERATE_AVAILABLE", True)
        assert await _outcome(c, "schema") == {"columns": CSV_COLUMNS_TEXT, "rows": None}
        assert await _outcome(c, "head") == {"columns": CSV_COLUMNS_SQL, "rows": CSV_ROWS}
    assert calls == ["zenodo:1", "zenodo:1"]


@pytest.mark.parametrize("missing", ["duckdb", "pyarrow"])
def test_a_missing_engine_is_the_install_hint_for_every_op(missing):
    """A fresh interpreter without duckdb (or pyarrow): the gate is closed, every op is
    the install hint, and the server module still imports. Positive control: the same
    child with nothing blocked reads the file."""
    with listener() as srv:
        srv.routes["/t.csv"] = serve(CSV)
        url = srv.url("/t.csv")
        ops = list(operate.OPERATE_MODES)
        gone = _child([missing], url, ops)
        whole = _child([], url, ["schema", "head"])
    assert gone == {
        "available": False,
        **{op: {"raised": "OperateNotSupportedError", "text": MISSING} for op in ops},
    }
    assert whole == {
        "available": True,
        "schema": {"columns": CSV_COLUMNS_TEXT, "rows": None},
        "head": {"columns": CSV_COLUMNS_SQL, "rows": CSV_ROWS},
    }


# --- bugs ---------------------------------------------------------------------------------


@pytest.mark.xfail(
    strict=True,
    reason="operate gate checks duckdb+pyarrow but not fsspec, which head/sql/peek import "
    "(sourceio.open_source on the downloaded copy): ModuleNotFoundError, not the install hint",
)
def test_without_fsspec_head_sql_peek_answer_or_name_the_extra():
    """MISSING_EXTRA_MSG says the extra is duckdb + pyarrow + fsspec, but the gate imports
    only the first two. Without fsspec, head on an http CSV downloads it and then
    ``sourceio.utf8_copy`` -> ``open_source`` on the LOCAL copy runs ``import fsspec``:
    the caller gets ``No module named 'fsspec'``. Either outcome below is a clear answer;
    the crash is neither."""
    with listener() as srv:
        srv.routes["/t.csv"] = serve(CSV)
        url = srv.url("/t.csv")
        whole = _child([], url, ["head", "sql", "peek"])
        out = _child(["fsspec"], url, ["schema", "head", "sql", "peek"])
    # positive control: with fsspec the same child reads the rows
    assert whole["head"] == {"columns": CSV_COLUMNS_SQL, "rows": CSV_ROWS}
    assert whole["sql"] == {"columns": CSV_COLUMNS_SQL, "rows": CSV_ROWS}
    assert whole["peek"]["rows"] is None
    assert [col["column_name"] for col in whole["peek"]["columns"]] == ["a", "b"]
    # without it, each op either answers as above or refuses with the install hint
    clear = {"raised": "OperateNotSupportedError", "text": MISSING}
    assert out["schema"] in ({"columns": CSV_COLUMNS_TEXT, "rows": None}, clear), out
    for op in ("head", "sql", "peek"):
        assert out[op] in (whole[op], clear), (op, out[op])


def _closed_port() -> int:
    s = socket.socket()
    s.bind(("127.0.0.1", 0))
    port = s.getsockname()[1]
    s.close()
    return port


@pytest.mark.xfail(
    strict=True,
    reason="duckquery._connect INSTALLs httpfs it no longer uses; with the extension "
    "uncached and its repository unreachable, head/sql/peek on any source raise "
    "duckdb.IOException 'Failed to download extension \"httpfs\"'",
)
async def test_head_sql_peek_need_no_httpfs_extension(monkeypatch, tmp_path):
    """Every source reaches DuckDB as a local path now (sourceio downloads it first), so
    httpfs reads nothing. But ``_connect`` still runs ``INSTALL httpfs; LOAD httpfs;``,
    which downloads the extension when it is not cached: offline, air-gapped or behind a
    proxy that blocks extensions.duckdb.org, head/sql/peek fail on every file, a local one
    included, and the caller reads an untyped IO Error about an extension download.

    The absence is made hermetic: an empty extension directory and a repository on a
    closed 127.0.0.1 port, so nothing leaves the machine."""
    source = _local_csv(tmp_path)
    _install(monkeypatch, source)
    ext_dir = tmp_path / "ext"
    ext_dir.mkdir()
    real_connect = duckdb.connect
    repo = f"http://127.0.0.1:{_closed_port()}"

    def no_extensions(database=":memory:", **kw):
        config = {"extension_directory": str(ext_dir), "custom_extension_repository": repo}
        return real_connect(database=database, config=config)

    monkeypatch.setattr(duckdb, "connect", no_extensions)
    # positive controls: the patched connection runs SQL and the lockdown statements; it
    # lacks only the extension; and the ops that never open DuckDB read the file
    con = duckdb.connect(database=":memory:")
    assert con.execute("SELECT 42").fetchone() == (42,)
    with pytest.raises(duckdb.IOException, match='Failed to download extension "httpfs"'):
        con.execute(duckquery._LOAD_HTTPFS)
    con.close()
    con = duckdb.connect(database=":memory:")
    for statement in duckquery._LOCKDOWN:
        con.execute(statement)
    with pytest.raises(duckdb.PermissionException):
        con.execute(f"SELECT * FROM read_csv_auto('{tmp_path / 't.csv'}')")
    con.close()
    async with httpx.AsyncClient() as c:
        assert await _outcome(c, "schema") == {"columns": CSV_COLUMNS_TEXT, "rows": None}
        got = {op: await _outcome(c, op) for op in ("head", "sql", "peek")}
    assert got["head"] == {"columns": CSV_COLUMNS_SQL, "rows": CSV_ROWS}, got
    assert got["sql"] == {"columns": CSV_COLUMNS_SQL, "rows": CSV_ROWS}, got
    assert [col["column_name"] for col in got["peek"]["columns"]] == ["a", "b"], got


@pytest.mark.xfail(
    strict=True,
    reason="a missing file:// source leaks a raw FileNotFoundError from fsspec "
    "(sourceio.size / open_source) where an http 404 is NotFoundError",
)
async def test_a_missing_local_source_is_not_found_like_a_404(monkeypatch, tmp_path):
    """With file:// sources allowed (``DATA_AGGREGATOR_MCP_ALLOW_FILE_URLS=1``), a record
    whose file is gone answers ``FileNotFoundError`` for every op: not a
    ``DataAggregatorError``, so not one of the server's typed refusals. The same file gone
    from an http server is ``[NotFoundError] operate source → HTTP 404 (<url>)``."""
    monkeypatch.setattr(duckquery, "_LOAD_HTTPFS", "SELECT 1;")
    gone = tmp_path / "gone.csv"
    ops = ("schema", "preview", "head", "peek")
    async with httpx.AsyncClient() as c:
        # positive control 1: the file present, each op answers
        _install(monkeypatch, _local_csv(tmp_path))
        assert await _outcome(c, "head") == {"columns": CSV_COLUMNS_SQL, "rows": CSV_ROWS}
        # positive control 2: an http 404 is typed, for the range-read and download paths
        with listener() as srv:
            url = srv.url("/gone.csv")
            _install(monkeypatch, FileEntry(name="gone.csv", url=url))
            for op in ("schema", "head"):
                with pytest.raises(NotFoundError) as info:
                    await operate.run(c, "zenodo:1", op)
                assert str(info.value) == f"[NotFoundError] operate source → HTTP 404 ({url})"
        _install(monkeypatch, FileEntry(name="gone.csv", url=gone.as_uri()))
        got = {op: await _outcome(c, op) for op in ops}
    for op in ops:
        assert got[op]["raised"] == "NotFoundError", got
        assert got[op]["text"].startswith("[NotFoundError] ") and str(gone) in got[op]["text"]
