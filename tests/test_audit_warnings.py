# tests/test_audit_warnings.py
"""Warnings hygiene: the public paths that open files, sockets and shared tasks, run with
every warning an error and every warning recorded.

Each test records the warnings its path raises (``ResourceWarning`` from an unclosed file
or socket arrives when the object is collected, so ``gc.collect()`` runs inside the
recording) and the reports the event loop receives through its exception handler (where
asyncio sends "exception was never retrieved" and "exception in shielded future"), and
asserts both are empty, beside exact-value assertions that the path did its work.

Every check is driven for real: tar files on disk, the NCBI pacing file under ``flock``,
HTTP over a loopback listener. Nothing here reaches the network.
"""

from __future__ import annotations

import asyncio
import contextlib
import gc
import io
import sys
import tarfile
import threading
import warnings
from collections.abc import Iterator
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import httpx
import pytest

from data_aggregator_mcp import _ratelimit, archive, massive, router
from data_aggregator_mcp.errors import NotFoundError, UpstreamUnavailableError
from tests._listeners import Listener, serve, status

pytestmark = pytest.mark.filterwarnings("error")


@contextlib.contextmanager
def _recorded() -> Iterator[list[str]]:
    """Every warning raised inside the block, as ``"Category: message"``, collected
    after a ``gc.collect()`` so a leaked file or socket is reported before the block
    ends."""
    out: list[str] = []
    with warnings.catch_warnings(record=True) as caught:
        warnings.simplefilter("always")
        try:
            yield out
        finally:
            gc.collect()
            out.extend(f"{w.category.__name__}: {w.message}" for w in caught)


def _leaky_file() -> None:
    open(__file__, "rb")  # noqa: SIM115 - deliberately left open: the positive control


def test_the_recorder_sees_a_leaked_file():
    """Positive control for ``_recorded``: an unclosed file is reported, by name, and a
    closed one is not, so an empty record in the tests below means nothing leaked."""
    with _recorded() as seen:
        _leaky_file()
    assert len(seen) == 1
    assert seen[0].startswith("ResourceWarning: unclosed file <_io.BufferedReader name=")
    assert seen[0].endswith(f"{__file__!r}>")
    with _recorded() as seen, open(__file__, "rb") as fh:
        fh.read(1)
    assert seen == []


# --- archive ----------------------------------------------------------------------------


def _tar(path: Path, members: dict[str, bytes], *, gz: bool) -> Path:
    with tarfile.open(path, "w:gz") if gz else tarfile.open(path, "w") as tf:
        for name, data in members.items():
            info = tarfile.TarInfo(name)
            info.size = len(data)
            tf.addfile(info, io.BytesIO(data))
    return path


@pytest.mark.parametrize(("suffix", "gz"), [(".tar", False), (".tar.gz", True)])
def test_tar_extraction_closes_the_archive_on_refusal_and_on_success(tmp_path, suffix, gz):
    """A tar is opened by name, so the file under it is ours to close: on a member that
    escapes the extraction directory (the refusal is raised from inside the member
    loop) and on a whole extraction alike."""
    bad = _tar(tmp_path / f"bad{suffix}", {"ok.txt": b"hi", "../evil.txt": b"x"}, gz=gz)
    dest = tmp_path / "bad-out"
    with _recorded() as seen, pytest.raises(UpstreamUnavailableError) as exc:
        archive.extract_archive(bad, dest, max_bytes=100)
    assert str(exc.value) == (
        "[UpstreamUnavailableError] archive member '../evil.txt' escapes the extraction "
        "dir — refusing"
    )
    assert sorted(dest.iterdir()) == []  # the member written before the refusal is gone
    assert not (tmp_path / "evil.txt").exists()
    assert seen == []

    # Positive control: a well-formed archive extracts every member, byte for byte.
    good = _tar(tmp_path / f"good{suffix}", {"a.txt": b"alpha", "sub/b.txt": b"beta"}, gz=gz)
    out = tmp_path / "good-out"
    with _recorded() as seen:
        written = archive.extract_archive(good, out, max_bytes=100)
    root = out.resolve()
    assert written == [root / "a.txt", root / "sub" / "b.txt"]
    assert [p.read_bytes() for p in written] == [b"alpha", b"beta"]
    assert seen == []


# --- NCBI pacing file -------------------------------------------------------------------


async def test_the_shared_ncbi_schedule_closes_its_state_file(tmp_path):
    """Each claim opens the pacing file under ``flock``; a claim that left it open would
    leak a descriptor per NCBI request for the life of the server."""
    path = tmp_path / "state" / "ncbi.next"
    slept: list[float] = []

    async def sleep(s: float) -> None:
        slept.append(s)

    sched = _ratelimit.SharedSchedule(path, 2.0, now=lambda: 100.0, sleep=sleep)
    with _recorded() as seen:
        await sched.acquire()
        await sched.acquire()
        await sched.acquire()
    # Spaced 1/rate = 0.5 s apart with no burst: the first slot is now, then +0.5, +1.0.
    assert slept == [0.5, 1.0]
    assert path.read_bytes() == b"101.5"
    assert seen == []


# --- operate's remote reads -------------------------------------------------------------


_CSV = b"name,n\nalpha,1\nbeta,2\ngamma,3\n"


@contextlib.contextmanager
def _keepalive_listener() -> Iterator[Listener]:
    """A loopback listener that answers over HTTP/1.1 and keeps the connection open, as
    real servers do. ``tests._listeners`` answers HTTP/1.0, which closes every connection
    itself, so a client left open there has no socket left to leak."""
    box: list[Listener] = []

    class _Handler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"
        timeout = 5  # a connection the client never closes ends with the test

        def log_message(self, *a: object) -> None:
            pass

        def _answer(self) -> None:
            me = box[0]
            me.hits.append((self.command, self.path, self.headers.get("Range")))
            route = me.routes.get(self.path)
            if route is None:
                status(self, 404)
            else:
                route(self)

        do_GET = _answer
        do_HEAD = _answer

    srv = ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
    box.append(Listener(srv.server_address[1]))
    thread = threading.Thread(target=srv.serve_forever, daemon=True)
    thread.start()
    try:
        yield box[0]
    finally:
        srv.shutdown()
        srv.server_close()
        thread.join(timeout=5)


async def test_a_remote_csv_schema_and_preview_close_every_socket():
    """``tabular`` reads a remote source through ``sourceio``'s guarded client, one Range
    request per read, in a worker thread; the client and its pooled connection must be
    closed when the read ends, or each operate call leaks a socket."""
    from data_aggregator_mcp import tabular

    with _keepalive_listener() as host:
        host.routes["/t.csv"] = serve(_CSV)
        url = host.url("/t.csv")
        with _recorded() as seen:
            schema = await tabular.schema(url, "t.csv")
            preview = await tabular.preview(url, "t.csv", n=2)
    assert schema == {
        "format": "csv",
        "columns": [{"name": "name", "type": "string"}, {"name": "n", "type": "string"}],
        "row_estimate": None,
    }
    assert preview == {
        "format": "csv",
        "columns": [{"name": "name", "type": "string"}, {"name": "n", "type": "string"}],
        "rows": [{"name": "alpha", "n": "1"}, {"name": "beta", "n": "2"}],
        "row_estimate": None,
    }
    # Each read is one bounded Range request: the sniff asks for 64,001 bytes from 0.
    assert host.hits == [("GET", "/t.csv", "bytes=0-64000")] * 2
    assert seen == []


async def test_a_remote_sql_query_closes_every_socket_and_its_download():
    """``duckquery`` downloads a remote source through ``sourceio.local_copy`` into a
    temporary directory before DuckDB reads it: the client, the socket and the copy's
    file must all be closed when the query ends."""
    pytest.importorskip("duckdb")
    from data_aggregator_mcp import duckquery

    with _keepalive_listener() as host:
        host.routes["/t.csv"] = serve(_CSV)
        url = host.url("/t.csv")
        with _recorded() as seen:
            out = await duckquery.run_sql(url, "t.csv", "SELECT name FROM data WHERE n > 1")
    assert out == {
        "columns": [{"name": "name", "type": "VARCHAR"}],
        "rows": [{"name": "beta"}, {"name": "gamma"}],
        "truncated": False,
    }
    # One whole-body GET; the encoding sniff reads the local copy, not the server.
    assert host.hits == [("GET", "/t.csv", None)]
    assert seen == []


# --- MassIVE's shared requests ----------------------------------------------------------


@pytest.mark.xfail(
    sys.version_info >= (3, 14),
    strict=True,
    reason="massive._once (massive.py:149) awaits asyncio.shield: on Python 3.14 a caller "
    "cut off by the router's deadline makes asyncio log '<Error> exception in shielded "
    "future' when the shared request later fails, though that failure is delivered",
)
async def test_a_massive_search_cut_off_by_the_router_deadline_reports_nothing(monkeypatch):
    """The router cuts a stream off at ``STREAM_DEADLINE_S`` and names it in ``errors``;
    MassIVE's request is shared with any other search asking the same count, so it runs
    on. When it then fails, the caller still waiting is told, and ``_forget`` takes the
    outcome: nothing is left for asyncio to report.

    On Python 3.14, ``asyncio.shield`` adds a callback to the shared task when an outer
    await is cancelled that sends any later exception to the loop's exception handler
    (logged at ERROR with its traceback on the server's stderr), whether or not another
    caller has received it. duckquery.py:87 avoids ``shield`` for exactly this reason."""
    loop = asyncio.get_running_loop()
    reported: list[str] = []
    old = loop.get_exception_handler()
    loop.set_exception_handler(lambda _loop, ctx: reported.append(ctx["message"]))
    arrived, release = asyncio.Event(), asyncio.Event()

    async def handler(request: httpx.Request) -> httpx.Response:
        arrived.set()
        await release.wait()
        return httpx.Response(404)

    monkeypatch.setattr(router, "STREAM_DEADLINE_S", 0.05)
    try:
        # Positive control: the capture sees what the loop is sent.
        loop.call_exception_handler({"message": "control"})
        assert reported == ["control"]
        reported.clear()

        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as c:
            cut = asyncio.ensure_future(router._by_deadline(massive.search(c, "lipidomics")))
            await arrived.wait()
            joined = asyncio.ensure_future(massive.search(c, "lipidomics"))  # same count
            with pytest.raises(UpstreamUnavailableError) as late:
                await cut
            assert str(late.value) == "[UpstreamUnavailableError] no answer within 0.05 s"
            release.set()
            with pytest.raises(NotFoundError) as missing:
                await joined
            assert str(missing.value) == "[NotFoundError] MassIVE search → HTTP 404: "
        for _ in range(3):
            await asyncio.sleep(0)
        gc.collect()
    finally:
        loop.set_exception_handler(old)
    assert massive._PENDING == {}
    assert reported == []
