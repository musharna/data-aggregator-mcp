"""Resource leaks: descriptors, sockets, connections, threads and temp dirs, on the
success path and on every error path the code under test raises from.

Each check counts the real resource rather than trusting a context manager to have
run: open descriptors are read from ``/proc/self/fd``, a socket to a listener from
``/proc/net/tcp*`` (matched to this process's descriptors by inode), temp dirs by
listing a ``tempfile.tempdir`` redirected into the test's own directory, and threads
by ``threading.enumerate``. Every HTTP exchange is with a real listener on 127.0.0.1
(``tests/_listeners.py``); nothing leaves the machine.

The strict xfails are bugs this audit found; each reason names the bug.
"""

from __future__ import annotations

import asyncio
import codecs
import contextlib
import gc
import io
import os
import tarfile
import tempfile
import threading
import zipfile
from collections.abc import Iterator
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import httpx
import pytest

from data_aggregator_mcp import _ratelimit, archive, egress, fetch, server, sourceio
from data_aggregator_mcp.errors import (
    FetchTooLargeError,
    NotFoundError,
    OperateNotSupportedError,
    UpstreamUnavailableError,
    ValidationError,
)
from data_aggregator_mcp.models import DataResource, FileEntry
from tests._listeners import Listener, serve, status

_PROC = Path("/proc/self/fd")

pytestmark = [
    pytest.mark.skipif(not _PROC.is_dir(), reason="counts descriptors through /proc"),
    # An object that still owned a file or socket when it was collected says so with a
    # ResourceWarning from __del__, which pytest reports as an unraisable exception.
    pytest.mark.filterwarnings("error::ResourceWarning"),
    pytest.mark.filterwarnings("error::pytest.PytestUnraisableExceptionWarning"),
]


# ---------------------------------------------------------------------------
# A keep-alive listener, and counting the real resources
# ---------------------------------------------------------------------------


@contextlib.contextmanager
def listener() -> Iterator[Listener]:
    """``tests._listeners.listener`` speaking HTTP/1.1. That one answers HTTP/1.0 and
    closes every connection itself, so a client that never closed its own would leave
    no socket behind there and a leak check against it could not fail."""
    box: list[Listener] = []

    class _Handler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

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


def _fd_targets() -> list[str]:
    out = []
    for fd in os.listdir(_PROC):
        try:
            out.append(os.readlink(_PROC / fd))
        except OSError:  # the descriptor listdir itself used, closed by now
            continue
    return out


def _fds_on(path: Path) -> list[str]:
    """This process's open descriptors on ``path``."""
    want = str(path.resolve())
    return [t for t in _fd_targets() if t == want]


def _sockets_to(port: int) -> int:
    """This process's TCP sockets whose REMOTE end is ``port`` on this host: the client
    side of a connection to a listener. The listener's own accepted sockets have the
    port as their local end and are not counted."""
    ours = {t[len("socket:[") : -1] for t in _fd_targets() if t.startswith("socket:[")}
    n = 0
    for table in ("/proc/net/tcp", "/proc/net/tcp6"):
        try:
            lines = Path(table).read_text().splitlines()[1:]
        except OSError:
            continue
        for line in lines:
            cols = line.split()
            remote_port = int(cols[2].rsplit(":", 1)[1], 16)
            if remote_port == port and cols[9] in ours:
                n += 1
    return n


@pytest.fixture
def tmpdir_root(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """Every ``tempfile`` default lands here, so a leftover is a listing away."""
    root = tmp_path / "tmp"
    root.mkdir()
    monkeypatch.setattr(tempfile, "tempdir", str(root))
    return root


def _listing(root: Path) -> list[str]:
    return sorted(p.name for p in root.iterdir())


def test_the_counters_see_a_held_socket_and_a_held_file(tmp_path: Path) -> None:
    """The detectors themselves: each sees the resource while it is held and stops
    seeing it once it is closed. Without this, every ``== 0`` below could be vacuous."""
    f = tmp_path / "held.bin"
    f.write_bytes(b"x")
    fh = f.open("rb")
    try:
        assert _fds_on(f) == [str(f.resolve())]
    finally:
        fh.close()
    assert _fds_on(f) == []

    with listener() as host:
        host.routes["/x"] = serve(b"hello")
        client = httpx.Client()
        try:
            assert client.get(host.url("/x")).content == b"hello"
            assert _sockets_to(host.port) == 1  # kept alive in the client's pool
        finally:
            client.close()
        assert _sockets_to(host.port) == 0


# ---------------------------------------------------------------------------
# archive.extract_archive: the archive's own descriptor
# ---------------------------------------------------------------------------


def _zip(path: Path, members: list[tuple[str, bytes]]) -> Path:
    with zipfile.ZipFile(path, "w") as zf:
        for name, data in members:
            zf.writestr(name, data)
    return path


def _tar(path: Path, members: list[tuple[str, bytes]], *, link: str | None = None) -> Path:
    with tarfile.open(path, "w:gz") as tf:
        for name, data in members:
            info = tarfile.TarInfo(name)
            info.size = len(data)
            tf.addfile(info, io.BytesIO(data))
        if link is not None:
            info = tarfile.TarInfo(link)
            info.type = tarfile.SYMTYPE
            info.linkname = "/etc/passwd"
            tf.addfile(info)
    return path


def _extract_failing(arc: Path, dest: Path, error: type[Exception], max_bytes: int = 1000):
    """Run a failing extraction; return (descriptors on the archive while the caller
    holds the error, descriptors after it is dropped, the error's message)."""
    try:
        archive.extract_archive(arc, dest, max_bytes=max_bytes)
    except error as exc:
        held = _fds_on(arc)
        message = str(exc)
    else:  # pragma: no cover - the archive is built to fail
        pytest.fail(f"{arc.name} extracted without the expected {error.__name__}")
    gc.collect()
    return held, _fds_on(arc), message


def test_a_clean_zip_and_tar_are_closed_when_extraction_returns(tmp_path: Path) -> None:
    """Positive control for the failure tests below: success leaves no descriptor."""
    z = _zip(tmp_path / "ok.zip", [("a/x.txt", b"hello"), ("y.txt", b"world")])
    t = _tar(tmp_path / "ok.tar.gz", [("a/x.txt", b"hello"), ("y.txt", b"world")])
    for arc, dest in ((z, tmp_path / "zout"), (t, tmp_path / "tout")):
        paths = archive.extract_archive(arc, dest, max_bytes=1000)
        assert sorted(p.relative_to(dest.resolve()).as_posix() for p in paths) == [
            "a/x.txt",
            "y.txt",
        ]
        assert (dest / "a" / "x.txt").read_bytes() == b"hello"
        assert _fds_on(arc) == []


@pytest.mark.parametrize(
    ("build", "error", "max_bytes", "message"),
    [
        (
            lambda p: _tar(p / "evil.tar.gz", [("ok.txt", b"hello"), ("../escape.txt", b"x")]),
            UpstreamUnavailableError,
            1000,
            "[UpstreamUnavailableError] archive member '../escape.txt' escapes the "
            "extraction dir — refusing",
        ),
        (
            lambda p: _tar(p / "link.tar.gz", [("ok.txt", b"hello")], link="ln"),
            UpstreamUnavailableError,
            1000,
            "[UpstreamUnavailableError] archive member 'ln' is a link — refusing",
        ),
        (
            lambda p: _zip(p / "big.zip", [("ok.txt", b"hello"), ("big.txt", b"x" * 5000)]),
            FetchTooLargeError,
            1000,
            "[FetchTooLargeError] extracted size exceeds max_bytes=1000 for big.zip",
        ),
        (
            lambda p: _tar(p / "big.tar.gz", [("ok.txt", b"hello"), ("big.txt", b"x" * 5000)]),
            FetchTooLargeError,
            1000,
            "[FetchTooLargeError] extracted size exceeds max_bytes=1000 for big.tar.gz",
        ),
    ],
    ids=["tar-traversal", "tar-link", "zip-oversize", "tar-oversize"],
)
def test_a_refused_archive_is_closed_before_the_error_reaches_the_caller(
    tmp_path: Path, build, error: type[Exception], max_bytes: int, message: str
) -> None:
    arc = build(tmp_path)
    dest = tmp_path / "out"
    held, after, got = _extract_failing(arc, dest, error, max_bytes)
    assert got == message
    assert held == []  # closed before the caller saw the error, not at collection
    assert after == []
    # The member written before the refusal was removed with it.
    assert not (dest / "ok.txt").exists()


@pytest.mark.parametrize(
    ("data", "message"),
    [
        (b"\x1f\x8b" + b"not gzip" * 8, "could not be read as an archive (ReadError"),
        (b"PK\x03\x04" + b"\x00" * 60, "could not be read as an archive (BadZipFile"),
    ],
    ids=["corrupt-tar", "corrupt-zip"],
)
def test_an_unreadable_archive_leaves_no_descriptor(
    tmp_path: Path, data: bytes, message: str
) -> None:
    arc = tmp_path / ("bad.tar.gz" if data.startswith(b"\x1f") else "bad.zip")
    arc.write_bytes(data)
    held, after, got = _extract_failing(arc, tmp_path / "out", UpstreamUnavailableError)
    assert got.startswith(f"[UpstreamUnavailableError] {arc.name} {message}")
    assert (held, after) == ([], [])


@pytest.mark.xfail(
    strict=True,
    reason="archive.extract_archive leaves a zip's file descriptor open after refusing a "
    "traversal member: the member reader _safe_dest rejected is never closed, so the "
    "archive stays open for as long as the raised error is referenced",
)
def test_a_zip_refused_for_a_traversal_member_is_closed_before_the_error_returns(
    tmp_path: Path,
) -> None:
    # Positive control: the same archive without the hostile member extracts, closed.
    good = _zip(tmp_path / "good.zip", [("ok.txt", b"hello")])
    assert [p.name for p in archive.extract_archive(good, tmp_path / "g", max_bytes=1000)] == [
        "ok.txt"
    ]
    assert _fds_on(good) == []

    arc = _zip(tmp_path / "evil.zip", [("ok.txt", b"hello"), ("../escape.txt", b"x")])
    dest = tmp_path / "out"
    held, after, message = _extract_failing(arc, dest, UpstreamUnavailableError)
    assert message == (
        "[UpstreamUnavailableError] archive member '../escape.txt' escapes the "
        "extraction dir — refusing"
    )
    assert not (dest / "ok.txt").exists()
    assert not (tmp_path / "escape.txt").exists()
    assert after == []  # the descriptor goes once the error is collected...
    assert held == []  # ...but the caller holding the error still holds the archive


@pytest.mark.xfail(
    strict=True,
    reason="archive.extract_archive leaves a zip's file descriptor open when a member's "
    "directory cannot be made (a file 'a' then a member 'a/b'): the open member reader "
    "is never closed, and the mkdir's bare OSError escapes with the archive still open",
)
def test_a_zip_whose_member_directory_cannot_be_made_is_closed_before_the_error_returns(
    tmp_path: Path,
) -> None:
    # Positive control: tar takes the same path and closes the archive.
    t = _tar(tmp_path / "clash.tar.gz", [("a", b"file"), ("a/b", b"under it")])
    held, after, _ = _extract_failing(t, tmp_path / "tout", OSError)
    assert (held, after) == ([], [])
    assert not (tmp_path / "tout" / "a").exists()  # the first member was removed

    arc = _zip(tmp_path / "clash.zip", [("a", b"file"), ("a/b", b"under it")])
    dest = tmp_path / "out"
    held, after, _ = _extract_failing(arc, dest, OSError)
    assert not (dest / "a").exists()
    assert after == []
    assert held == []


# ---------------------------------------------------------------------------
# sourceio: temp dirs and sockets
# ---------------------------------------------------------------------------


def test_local_copy_removes_its_download_on_exit_and_on_refusal(tmpdir_root: Path) -> None:
    body = b"a,b\n" + b"1,2\n" * 50
    with listener() as host:
        host.routes["/s.csv"] = serve(body)
        url = host.url("/s.csv")

        # Success: the copy exists while held, holds the body, and goes on exit.
        with sourceio.local_copy(url, max_bytes=len(body)) as path:
            assert Path(path).read_bytes() == body
            assert len(_listing(tmpdir_root)) == 1
            assert _sockets_to(host.port) == 0  # the client closed before the yield
        assert not Path(path).exists()
        assert _listing(tmpdir_root) == []

        # The caller's own error inside the block: the copy still goes.
        with (
            pytest.raises(RuntimeError, match="^caller failed$"),
            sourceio.local_copy(url, max_bytes=len(body)) as path,
        ):
            raise RuntimeError("caller failed")
        assert not Path(path).exists()

        # Refused mid-stream: no partial download, no socket.
        with (
            pytest.raises(OperateNotSupportedError) as over,
            sourceio.local_copy(url, max_bytes=len(body) - 1),
        ):
            pytest.fail("a refused download must not be yielded")  # pragma: no cover
        assert str(over.value) == (
            f"[OperateNotSupportedError] operate source: {url} holds more than the operate "
            f"ceiling of {len(body) - 1} bytes; head/sql/peek load the whole file into "
            "memory — use fetch instead"
        )
        # A 404: nothing written either.
        with (
            pytest.raises(NotFoundError),
            sourceio.local_copy(host.url("/missing"), max_bytes=10),
        ):
            pytest.fail("a 404 must not be yielded")  # pragma: no cover
        assert _listing(tmpdir_root) == []
        assert _sockets_to(host.port) == 0


def test_utf8_copy_removes_its_transcoded_copy(tmp_path: Path, tmpdir_root: Path) -> None:
    src = tmp_path / "u.csv"
    src.write_bytes(codecs.BOM_UTF16_LE + "a,b\n1,2\n".encode("utf-16-le"))
    with sourceio.utf8_copy(str(src)) as path:
        assert Path(path).read_text(encoding="utf-8") == "a,b\n1,2\n"
        assert len(_listing(tmpdir_root)) == 1
    assert _listing(tmpdir_root) == []
    assert _fds_on(src) == []

    with (
        pytest.raises(RuntimeError, match="^caller failed$"),
        sourceio.utf8_copy(str(src)) as path,
    ):
        raise RuntimeError("caller failed")
    assert not Path(path).exists()
    assert _listing(tmpdir_root) == []

    # A UTF-8 file is yielded as given: nothing is copied.
    plain = tmp_path / "p.csv"
    plain.write_text("a,b\n1,2\n")
    with sourceio.utf8_copy(str(plain)) as path:
        assert path == str(plain)
        assert _listing(tmpdir_root) == []
    assert _fds_on(plain) == []


def test_sourceio_closes_its_client_on_success_and_on_failure() -> None:
    """A HEAD answered in full leaves its keep-alive connection in the client's pool, so
    only closing the client lets it go. (A Range read stops before the body ends, which
    discards its connection whether or not the client is closed.)"""
    pa = pytest.importorskip("pyarrow")
    pq = pytest.importorskip("pyarrow.parquet")
    from data_aggregator_mcp import tabular

    buf = io.BytesIO()
    pq.write_table(pa.table({"x": [1, 2, 3]}), buf)
    with listener() as host:
        host.routes["/ok.parquet"] = serve(buf.getvalue())
        host.routes["/bad.parquet"] = serve(b"PAR1garbagePAR1")
        host.routes["/head-refused"] = serve(b"0123456789", head=False)

        assert sourceio.size(host.url("/ok.parquet")) == len(buf.getvalue())
        assert _sockets_to(host.port) == 0
        assert sourceio.size(host.url("/head-refused")) == 10  # HEAD 405, then GET
        assert _sockets_to(host.port) == 0
        with pytest.raises(NotFoundError):
            sourceio.size(host.url("/missing"))
        assert _sockets_to(host.port) == 0

        good = asyncio.run(tabular.schema(host.url("/ok.parquet"), "ok.parquet"))
        assert good == {
            "format": "parquet",
            "columns": [{"name": "x", "type": "int64"}],
            "row_estimate": 3,
        }
        assert _sockets_to(host.port) == 0
        too_short = "^Parquet file size is 15 bytes, smaller than the size reported by footer"
        with pytest.raises(pa.ArrowInvalid, match=too_short):
            asyncio.run(tabular.schema(host.url("/bad.parquet"), "bad.parquet"))
        with pytest.raises(pa.ArrowInvalid, match=too_short):
            asyncio.run(tabular.preview(host.url("/bad.parquet"), "bad.parquet", n=2))
        assert _sockets_to(host.port) == 0


# ---------------------------------------------------------------------------
# duckquery: connection, temp dir and socket on every exit
# ---------------------------------------------------------------------------


@pytest.fixture
def engine(monkeypatch: pytest.MonkeyPatch) -> list:
    """duckquery with every DuckDB connection it opens recorded.

    ``INSTALL httpfs`` downloads the extension from extensions.duckdb.org, which is live
    network; the engine never reads a remote URL through httpfs (sourceio downloads
    first), so loading it changes nothing these checks measure.
    """
    duckdb = pytest.importorskip("duckdb")
    from data_aggregator_mcp import duckquery

    monkeypatch.setattr(duckquery, "_LOAD_HTTPFS", "SELECT 1;")
    opened: list = []
    real = duckdb.connect

    def connect(*args, **kwargs):
        con = real(*args, **kwargs)
        opened.append(con)
        return con

    monkeypatch.setattr(duckdb, "connect", connect)
    return opened


def _closed(con) -> bool:
    import duckdb

    try:
        con.execute("SELECT 1")
    except duckdb.ConnectionException as exc:
        return str(exc) == "Connection Error: Connection already closed!"
    return False


@pytest.mark.parametrize(
    ("path", "file", "query", "kwargs", "error"),
    [
        ("/u.csv", "u.csv", "SELECT nope FROM data", {}, "BinderException"),
        ("/u.csv", "u.csv", "SELECT * FROM data", {"max_bytes": 10}, "OperateNotSupportedError"),
        ("/missing.csv", "missing.csv", "SELECT * FROM data", {}, "NotFoundError"),
        ("/bad.parquet", "bad.parquet", "SELECT * FROM data", {}, "InvalidInputException"),
    ],
    ids=["bad-sql", "over-ceiling", "404", "unreadable-source"],
)
def test_every_failed_query_closes_its_connection_and_removes_its_download(
    engine: list,
    tmpdir_root: Path,
    path: str,
    file: str,
    query: str,
    kwargs: dict,
    error: str,
) -> None:
    import duckdb

    from data_aggregator_mcp import duckquery

    u16 = codecs.BOM_UTF16_LE + "a,b\n1,2\n3,4\n".encode("utf-16-le")
    with listener() as host:
        host.routes["/u.csv"] = serve(u16)
        host.routes["/bad.parquet"] = serve(b"PAR1garbagePAR1")
        # Positive control: the same source answers a valid query, and is cleaned up.
        ok = asyncio.run(duckquery.run_sql(host.url("/u.csv"), "u.csv", "SELECT * FROM data"))
        assert ok["rows"] == [{"a": 1, "b": 2}, {"a": 3, "b": 4}]
        assert len(engine) == 1 and _closed(engine[0])

        kinds = {
            "BinderException": duckdb.BinderException,
            "OperateNotSupportedError": OperateNotSupportedError,
            "NotFoundError": NotFoundError,
            "InvalidInputException": duckdb.InvalidInputException,
        }
        with pytest.raises(kinds[error]) as failed:
            asyncio.run(duckquery.run_sql(host.url(path), file, query, **kwargs))
        assert type(failed.value) is kinds[error]
        assert len(engine) == 2 and _closed(engine[1])
        assert _listing(tmpdir_root) == []
        assert _sockets_to(host.port) == 0


async def test_a_query_cancelled_mid_download_still_cleans_up_once_its_thread_ends(
    engine: list, tmpdir_root: Path
) -> None:
    """operate's wall-clock limit cancels the await while the worker thread is still
    downloading. The thread cannot be stopped there; what it holds must still go when
    it ends: the connection, the temp download and the socket."""
    from data_aggregator_mcp import duckquery

    body = b"a\n" + b"1\n" * 2000
    started, release = threading.Event(), threading.Event()

    def dribble(h: BaseHTTPRequestHandler) -> None:
        h.send_response(200)
        h.send_header("Content-Length", str(len(body)))
        h.end_headers()
        h.wfile.write(body[:100])
        h.wfile.flush()
        started.set()
        release.wait(30)  # a hang guard: the test sets it as soon as it has cancelled
        h.wfile.write(body[100:])

    with listener() as host:
        host.routes["/slow.csv"] = dribble
        host.routes["/fast.csv"] = serve(body)
        # Positive control: the uncancelled query returns its exact answer, cleaned up.
        count = "SELECT count(*) AS n FROM data"
        ok = await duckquery.run_sql(host.url("/fast.csv"), "fast.csv", count)
        assert ok["rows"] == [{"n": 2000}]
        assert _listing(tmpdir_root) == []

        call = asyncio.ensure_future(duckquery.run_sql(host.url("/slow.csv"), "slow.csv", count))
        try:
            assert await asyncio.to_thread(started.wait, 30)
            assert len(_listing(tmpdir_root)) == 1  # the download is under way, on disk
            call.cancel()
            with pytest.raises(asyncio.CancelledError):
                await call
        finally:
            release.set()  # also on a failure above, so the route never waits out its guard
        await asyncio.gather(*duckquery._STOPPING)  # until the worker thread has ended

        assert len(engine) == 2 and all(_closed(c) for c in engine)
        assert _listing(tmpdir_root) == []
        assert _sockets_to(host.port) == 0


# ---------------------------------------------------------------------------
# fetch: a failed download gives its pooled connection back
# ---------------------------------------------------------------------------


def _record(*files: FileEntry) -> DataResource:
    return DataResource(
        id="zenodo:1", source="zenodo", kind="dataset", title="t", files=list(files)
    )


async def test_a_failed_download_does_not_hold_the_clients_only_connection(
    tmp_path: Path,
) -> None:
    """A streamed response left open keeps its connection out of the pool. With a pool
    of one, the next download would wait for it (fetch's own 300 s stream timeout)."""
    big, small = b"x" * 50_000, b"small file\n"
    with listener() as host:
        host.routes["/big.bin"] = serve(big)
        host.routes["/small.bin"] = serve(small)
        host.routes["/html.pdf"] = serve(b"<!doctype html><p>sign in")
        limits = httpx.Limits(max_connections=1, max_keepalive_connections=1)
        async with httpx.AsyncClient(limits=limits) as client:
            failures = [
                (
                    FileEntry(name="big.bin", url=host.url("/big.bin")),
                    {"max_bytes": 1000},
                    FetchTooLargeError,
                ),
                (FileEntry(name="gone.bin", url=host.url("/gone.bin")), {}, NotFoundError),
                (
                    FileEntry(name="p.pdf", url=host.url("/html.pdf"), mime="application/pdf"),
                    {},
                    UpstreamUnavailableError,
                ),
            ]
            for entry, kwargs, error in failures:
                with pytest.raises(error):
                    await fetch.fetch_files(client, _record(entry), dest=str(tmp_path), **kwargs)
                # Positive control on the same one-connection pool. The guard only stops
                # a hang; a leaked connection makes the download wait 300 s for the pool.
                entry_ok = FileEntry(name="small.bin", url=host.url("/small.bin"))
                got = await asyncio.wait_for(
                    fetch.fetch_files(client, _record(entry_ok), dest=str(tmp_path), force=True),
                    60,
                )
                assert got.paths == [str(tmp_path / "zenodo" / "1" / "small.bin")]
                assert (tmp_path / "zenodo" / "1" / "small.bin").read_bytes() == small
            target = tmp_path / "zenodo" / "1"
            assert sorted(p.name for p in target.iterdir()) == [".dataresource.json", "small.bin"]
        assert _sockets_to(host.port) == 0


async def test_a_fetch_whose_extraction_fails_leaves_no_partial_and_no_member(
    tmp_path: Path,
) -> None:
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w:gz") as tf:
        for name, data in (("ok.txt", b"hello"), ("../escape.txt", b"x")):
            info = tarfile.TarInfo(name)
            info.size = len(data)
            tf.addfile(info, io.BytesIO(data))
    with listener() as host:
        host.routes["/a.tar.gz"] = serve(buf.getvalue())
        async with httpx.AsyncClient() as client:
            entry = FileEntry(name="a.tar.gz", url=host.url("/a.tar.gz"))
            # Positive control: without extract the same archive is simply downloaded.
            got = await fetch.fetch_files(client, _record(entry), dest=str(tmp_path))
            assert got.paths == [str(tmp_path / "zenodo" / "1" / "a.tar.gz")]
            with pytest.raises(UpstreamUnavailableError, match="escapes the extraction dir"):
                await fetch.fetch_files(
                    client, _record(entry), dest=str(tmp_path), extract=True, force=True
                )
        target = tmp_path / "zenodo" / "1"
        # The verified download stays (by design); the member extracted before the
        # refusal and the temp part do not.
        assert sorted(p.name for p in target.iterdir()) == [".dataresource.json", "a.tar.gz"]
        assert not (tmp_path / "zenodo" / "escape.txt").exists()
        assert _fds_on(target / "a.tar.gz") == []
        assert _sockets_to(host.port) == 0


# ---------------------------------------------------------------------------
# server: the shared client on the error path
# ---------------------------------------------------------------------------


async def test_a_serve_session_that_fails_still_closes_its_client(monkeypatch) -> None:
    seen: list[httpx.AsyncClient] = []

    async def failing_resolve(client, rid):
        seen.append(client)
        raise UpstreamUnavailableError("upstream down")

    monkeypatch.setattr(server.router, "resolve", failing_resolve)
    with pytest.raises(RuntimeError, match="^session body failed$"):
        async with server.shared_http_client():
            with pytest.raises(UpstreamUnavailableError):
                await server._dispatch("resolve", {"id": "geo:GSE1"})
            assert not seen[0].is_closed  # a failed dispatch does not close the session's
            raise RuntimeError("session body failed")
    assert seen[0].is_closed
    assert server._SHARED_CLIENT is None
    # Positive control: the next session starts, with a new client.
    async with server.shared_http_client():
        assert server._SHARED_CLIENT is not None and server._SHARED_CLIENT is not seen[0]
    assert server._SHARED_CLIENT is None

    # Without a session, a dispatch that fails closes the client it made.
    with pytest.raises(UpstreamUnavailableError):
        await server._dispatch("resolve", {"id": "geo:GSE2"})
    assert len(seen) == 2 and seen[1].is_closed


# ---------------------------------------------------------------------------
# _ratelimit: the cross-process schedule file
# ---------------------------------------------------------------------------


async def test_the_shared_schedule_holds_its_lock_file_only_while_claiming(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    pytest.importorskip("fcntl")
    waits: list[float] = []

    async def sleep(s: float) -> None:
        waits.append(s)

    clock = iter([100.0, 100.0, 100.0])
    path = tmp_path / "ncbi.schedule"
    sched = _ratelimit.SharedSchedule(path, 2.0, now=lambda: next(clock), sleep=sleep)
    await sched.acquire()
    await sched.acquire()
    assert waits == [0.5]  # the second claim waits one slot
    assert path.read_bytes() == b"101.0"
    assert _fds_on(path) == []

    # A directory that cannot hold the file: the claim fails, nothing stays open, and
    # pacing falls back to this process alone.
    blocker = tmp_path / "not-a-dir"
    blocker.write_text("")
    bad = _ratelimit.SharedSchedule(blocker / "ncbi.schedule", 1000.0, sleep=sleep)
    await bad.acquire()
    assert bad._local is not None
    assert "cannot lock" in caplog.text
    assert _fds_on(blocker) == []


# ---------------------------------------------------------------------------
# egress: threads and the approval cache
# ---------------------------------------------------------------------------


def test_the_sync_egress_hook_leaves_no_resolver_thread_behind(monkeypatch) -> None:
    """Each call runs the check on an event loop of its own, which resolves the name in
    that loop's executor. Every call must shut its executor down, or a worker thread is
    left per request."""
    monkeypatch.delenv(egress.ALLOW_PRIVATE_ENV, raising=False)
    before = sorted(t.name for t in threading.enumerate())
    for i in range(20):
        egress._clear_cache()  # resolve every time, not from the cache
        egress.enforce_on_request_sync(httpx.Request("GET", f"http://8.8.{i}.8/x"))
    assert sorted(t.name for t in threading.enumerate()) == before
    # Positive control: the hook still refuses, so it did run the check.
    with pytest.raises(ValidationError, match="resolves to the non-public address 127.0.0.1"):
        egress.enforce_on_request_sync(httpx.Request("GET", "http://127.0.0.1/x"))
    assert sorted(t.name for t in threading.enumerate()) == before


@pytest.fixture
def frozen_loop_clock(monkeypatch) -> Iterator[list[float]]:
    """The running loop's clock, offset by a value the test moves."""
    loop = asyncio.get_event_loop()
    real = loop.time
    offset = [0.0]
    monkeypatch.setattr(loop, "time", lambda: real() + offset[0])
    yield offset


@pytest.mark.xfail(
    strict=True,
    reason="egress._approved never drops an expired approval: each host the guard ever "
    "approved stays in the module-level dict for the life of the process, so it grows "
    "by one entry per distinct public host",
)
async def test_an_expired_approval_is_not_kept(monkeypatch, frozen_loop_clock) -> None:
    monkeypatch.delenv(egress.ALLOW_PRIVATE_ENV, raising=False)
    egress._clear_cache()
    resolved: list[str] = []
    loop = asyncio.get_running_loop()
    real_getaddrinfo = loop.getaddrinfo

    async def counting(host, *args, **kwargs):
        resolved.append(host)
        return await real_getaddrinfo(host, *args, **kwargs)

    monkeypatch.setattr(loop, "getaddrinfo", counting)
    hosts = [f"8.8.{i}.8" for i in range(50)]
    for h in hosts:
        await egress.assert_public_url(f"http://{h}/x", what="t")
    # Positive control: within the TTL an approval is reused, not resolved again.
    await egress.assert_public_url(f"http://{hosts[0]}/y", what="t")
    assert resolved == hosts
    assert sorted(egress._approved) == sorted(hosts)

    frozen_loop_clock[0] += egress._APPROVAL_TTL_S + 1  # every approval above has lapsed
    await egress.assert_public_url("http://9.9.9.9/x", what="t")
    assert resolved == [*hosts, "9.9.9.9"]
    assert sorted(egress._approved) == ["9.9.9.9"]
