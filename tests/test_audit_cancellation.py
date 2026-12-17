"""Cancellation and interruption: what a cut-off call leaves behind.

Each test drives one way a call is stopped part-way: a task cancelled from outside
(the router's deadline, operate's wall clock, a client that gives up), a byte budget
running out mid-extraction, the event loop shutting down after a timeout, a reader that
closes its end of a pipe, and SIGINT to the stdio server. Each asserts the exact state
left on disk or in the process, beside a positive control showing the same path
completes when nothing stops it.

The strict xfails are defects found by this audit; their reasons name them.
"""

from __future__ import annotations

import asyncio
import contextlib
import io
import json
import os
import signal
import subprocess
import sys
import tempfile
import threading
import zipfile
from collections.abc import AsyncIterator, Iterator
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import httpx
import pytest

from data_aggregator_mcp import duckquery, router
from data_aggregator_mcp import fetch as fetch_mod
from data_aggregator_mcp._ratelimit import TokenBucket
from data_aggregator_mcp.errors import FetchTooLargeError
from data_aggregator_mcp.models import DataResource, FileEntry

duckdb = pytest.importorskip("duckdb")

OLD = b"the good copy already on disk\n" * 10
NEW_HEAD = b"a newer upstream copy, first half\n" * 10
NEW_TAIL = b"a newer upstream copy, second half\n" * 10


def _record(*files: FileEntry) -> DataResource:
    return DataResource(
        id="zenodo:1", source="zenodo", kind="dataset", title="t", files=list(files)
    )


def _partials(d: Path) -> list[str]:
    return sorted(p.name for p in d.iterdir() if p.name.startswith(".fetch-"))


class _PausedBody(httpx.AsyncByteStream):
    """A body that sends its first chunk, then waits on ``gate`` before the rest."""

    def __init__(self, started: asyncio.Event, gate: asyncio.Event) -> None:
        self._started = started
        self._gate = gate

    async def __aiter__(self) -> AsyncIterator[bytes]:
        yield NEW_HEAD
        self._started.set()
        await self._gate.wait()
        yield NEW_TAIL


def _paused_client(started: asyncio.Event, gate: asyncio.Event) -> httpx.AsyncClient:
    async def handler(request: httpx.Request) -> httpx.Response:
        assert str(request.url) == "https://h/counts.txt"
        return httpx.Response(200, stream=_PausedBody(started, gate))

    return httpx.AsyncClient(transport=httpx.MockTransport(handler))


# --- fetch ---------------------------------------------------------------------------


async def test_a_fetch_cancelled_mid_stream_removes_its_partial_and_keeps_the_good_copy(
    tmp_path: Path,
) -> None:
    """The caller gives up (a client cancel, an outer timeout) while a re-fetch is half
    way through the body. The cancellation propagates, the ``.part`` file is gone, the
    good copy on disk is untouched, and no provenance sidecar claims a finished fetch."""
    entry = FileEntry(name="counts.txt", url="https://h/counts.txt")  # no size, no checksum
    record_dir = tmp_path / "zenodo" / "1"
    record_dir.mkdir(parents=True)
    out = record_dir / "counts.txt"
    out.write_bytes(OLD)

    started, gate = asyncio.Event(), asyncio.Event()
    async with _paused_client(started, gate) as client:
        call = asyncio.ensure_future(
            fetch_mod.fetch_files(client, _record(entry), dest=str(tmp_path))
        )
        await started.wait()
        # Mid-stream for real: the partial exists beside the good copy.
        assert len(_partials(record_dir)) == 1
        call.cancel()
        with pytest.raises(asyncio.CancelledError):
            await call
    assert call.cancelled() is True
    assert _partials(record_dir) == []
    assert out.read_bytes() == OLD
    assert sorted(p.name for p in record_dir.iterdir()) == ["counts.txt"]

    # Positive control: the same re-fetch, let finish, replaces the copy and records it.
    started, gate = asyncio.Event(), asyncio.Event()
    gate.set()
    async with _paused_client(started, gate) as client:
        result = await fetch_mod.fetch_files(client, _record(entry), dest=str(tmp_path))
    assert result.paths == [str(out)]
    assert result.bytes == len(NEW_HEAD) + len(NEW_TAIL)
    assert out.read_bytes() == NEW_HEAD + NEW_TAIL
    assert _partials(record_dir) == []
    assert sorted(p.name for p in record_dir.iterdir()) == [".dataresource.json", "counts.txt"]


def _bundle() -> bytes:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as zf:
        zf.writestr("a.csv", b"a" * 1000)
        zf.writestr("b.csv", b"b" * 1000)
    return buf.getvalue()


@pytest.mark.xfail(
    strict=True,
    reason=(
        "archive.extract_archive writes members over the files a previous fetch "
        "extracted and unlinks them when it is interrupted, so a failed re-fetch "
        "deletes a finished extraction"
    ),
)
async def test_an_interrupted_re_extraction_keeps_the_previous_extraction(
    tmp_path: Path,
) -> None:
    """fetch(extract=True) resumes a verified archive and extracts it again ("extraction
    overwrites its members, so redoing a finished one is safe", fetch.py). When that
    second extraction is cut off part way (here by the byte budget, the same handler
    takes a cancellation or a KeyboardInterrupt), its cleanup unlinks every member it
    opened: members the FIRST fetch extracted and handed to the caller. The invariant
    ``tests/test_fetch_atomic.py`` states for downloads, "a fetch never damages a file
    already on disk", does not hold for extraction."""
    blob = _bundle()
    entry = FileEntry(name="bundle.zip", url="https://h/bundle.zip", size=len(blob))
    record_dir = tmp_path / "zenodo" / "1"

    def handler(request: httpx.Request) -> httpx.Response:
        assert str(request.url) == "https://h/bundle.zip"
        return httpx.Response(200, content=blob)

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        # Positive control: the first fetch extracts both members.
        first = await fetch_mod.fetch_files(
            client, _record(entry), dest=str(tmp_path), extract=True
        )
        assert first.paths == [
            str(record_dir / "a.csv"),
            str(record_dir / "b.csv"),
            str(record_dir / "bundle.zip"),
        ]
        assert (record_dir / "a.csv").read_bytes() == b"a" * 1000
        assert (record_dir / "b.csv").read_bytes() == b"b" * 1000

        # The re-fetch resumes the archive (size matches) and is stopped mid-extraction:
        # 1500 bytes fit a.csv, not b.csv.
        with pytest.raises(FetchTooLargeError, match=r"extracted size exceeds max_bytes=1500"):
            await fetch_mod.fetch_files(
                client, _record(entry), dest=str(tmp_path), extract=True, max_bytes=1500
            )
    assert (record_dir / "bundle.zip").read_bytes() == blob
    # The first fetch's members must still be there, as it left them.
    assert sorted(p.name for p in record_dir.iterdir()) == [
        ".dataresource.json",
        "a.csv",
        "b.csv",
        "bundle.zip",
    ]
    assert (record_dir / "a.csv").read_bytes() == b"a" * 1000
    assert (record_dir / "b.csv").read_bytes() == b"b" * 1000


# --- search fan-out --------------------------------------------------------------------


async def test_a_search_page_cancelled_from_outside_raises_and_cancels_every_stream(
    monkeypatch,
) -> None:
    """The fan-out gathers its streams with ``return_exceptions=True``, which turns a
    STREAM's own CancelledError into an ``errors`` entry. A cancellation of the PAGE
    (the client gave up) must not be absorbed the same way: it propagates, and every
    stream still running is cancelled rather than left running in the background."""
    entered: dict[str, int] = {}
    ended: dict[str, str] = {}
    both_in = asyncio.Event()
    gate = asyncio.Event()

    def adapter(source: str):
        async def search(client, query, *, size=10, offset=0):
            entered[source] = entered.get(source, 0) + 1
            if len(entered) == 2:
                both_in.set()
            try:
                await gate.wait()
            except asyncio.CancelledError:
                ended[source] = "cancelled"
                raise
            ended[source] = "answered"
            res = DataResource(
                id=f"{source}:ok", source=source, kind="dataset", title="t", doi=f"10.x/{source}"
            )
            return 1, [res]

        return search

    monkeypatch.setattr("data_aggregator_mcp.zenodo.search", adapter("zenodo"))
    monkeypatch.setattr("data_aggregator_mcp.datacite.search", adapter("datacite"))

    async with httpx.AsyncClient() as client:
        page = asyncio.ensure_future(
            router.search_page(client, query="rna", sources=["zenodo", "datacite"])
        )
        await both_in.wait()
        page.cancel()
        with pytest.raises(asyncio.CancelledError):
            await page
        assert page.cancelled() is True
        assert ended == {"zenodo": "cancelled", "datacite": "cancelled"}

        # Positive control: the same page, not cancelled, answers from both streams.
        entered.clear()
        ended.clear()
        gate.set()
        result = await router.search_page(client, query="rna", sources=["zenodo", "datacite"])
    assert ended == {"zenodo": "answered", "datacite": "answered"}
    assert sorted(r.id for r in result.results) == ["datacite:ok", "zenodo:ok"]
    assert result.errors == {}


# --- rate limiting ---------------------------------------------------------------------


async def test_a_cancelled_rate_limit_waiter_spends_no_token_and_frees_the_lock() -> None:
    """A request cut off while it waits for a token (the router's stream deadline) is
    holding the bucket's lock across that wait. Cancelled there, it must release the lock
    and must not have spent a token: the next request, a second later, goes at once."""
    now = [0.0]
    slept: list[float] = []
    never = asyncio.Event()

    async def sleep(seconds: float) -> None:
        slept.append(seconds)
        await never.wait()

    bucket = TokenBucket(1.0, 1.0, now=lambda: now[0], sleep=sleep)
    await bucket.acquire()  # positive control: the one token goes at once
    assert slept == []

    waiter = asyncio.ensure_future(bucket.acquire())
    while not slept:
        await asyncio.sleep(0)
    assert slept == [1.0]
    assert bucket._lock().locked() is True
    waiter.cancel()
    with pytest.raises(asyncio.CancelledError):
        await waiter

    assert bucket._lock().locked() is False
    now[0] = 1.0  # one token refilled; the cancelled waiter took none of it
    await bucket.acquire()
    assert slept == [1.0]  # no new wait
    # And that token is really spent: the next request has to wait a full second.
    follower = asyncio.ensure_future(bucket.acquire())
    while len(slept) < 2:
        await asyncio.sleep(0)
    assert slept == [1.0, 1.0]
    follower.cancel()
    with pytest.raises(asyncio.CancelledError):
        await follower


# --- operate's DuckDB engine -----------------------------------------------------------

_HEAVY = "SELECT sum(hash(i)) FROM range(400000000) t(i)"  # ~2 s, far over one interrupt period


def _stalled_query(release: threading.Event, outcome: dict[str, str]):
    """An engine call whose connection is open but whose query starts only once
    ``release`` is set: the shape of a source still downloading when operate gives up."""

    def fn(opened) -> dict:
        con = duckdb.connect(database=":memory:")
        opened(con)
        try:
            release.wait(30)  # guard only: each test releases it itself
            try:
                con.execute(_HEAVY).fetchall()
                outcome["end"] = "completed"
            except duckdb.InterruptException:
                outcome["end"] = "interrupted"
        finally:
            con.close()
        return {}

    return fn


def _cancel_then(release: threading.Event, outcome: dict[str, str], *, shutdown: bool) -> None:
    async def main() -> None:
        assert set() == duckquery._STOPPING
        call = asyncio.ensure_future(duckquery._interruptible(_stalled_query(release, outcome)))
        await asyncio.sleep(0)
        call.cancel()  # operate's wall-clock limit
        with pytest.raises(asyncio.CancelledError):
            await call
        (stopping,) = duckquery._STOPPING
        if shutdown:
            # The loop ends now (stdin closed, the server exiting): asyncio.run cancels
            # every task left, the interrupter among them, and only then is the query
            # let go, so it runs with nothing left to interrupt it.
            stopping.add_done_callback(lambda _: release.set())
            return
        release.set()
        await stopping

    asyncio.run(main())


@pytest.mark.xfail(
    strict=True,
    reason=(
        "duckquery._stop runs as an ordinary task: when the event loop shuts down after "
        "an operate timeout, asyncio.run cancels it and the timed-out query runs to its end "
        "uninterrupted, holding process exit until it does"
    ),
)
def test_a_timed_out_query_is_still_interrupted_when_the_loop_shuts_down() -> None:
    """operate's wall clock cancels the await; ``_interruptible`` then interrupts the
    connection every 50 ms until its thread ends. That interrupter is a task on the
    loop. If the server exits before the query starts (the source is still downloading,
    which an interrupt cannot stop), loop shutdown cancels the interrupter, the query
    then runs unopposed (a runaway user SELECT runs without end), and ``asyncio.run``
    waits for the default executor's thread before the process can exit."""
    # Positive control: with the loop alive, the same query is interrupted.
    release, outcome = threading.Event(), {}
    _cancel_then(release, outcome, shutdown=False)
    assert outcome == {"end": "interrupted"}
    assert set() == duckquery._STOPPING

    release, outcome = threading.Event(), {}
    _cancel_then(release, outcome, shutdown=True)
    assert outcome == {"end": "interrupted"}


class _SlowCSV(BaseHTTPRequestHandler):
    body = b"a,b\n1,x\n2,y\n"
    requested: threading.Event
    gate: threading.Event

    def do_GET(self) -> None:  # noqa: N802 - http.server's name
        self.send_response(200)
        self.send_header("Content-Type", "text/csv")
        self.send_header("Content-Length", str(len(self.body)))
        self.end_headers()
        self.wfile.write(self.body[:4])
        self.wfile.flush()
        self.requested.set()
        self.gate.wait(30)  # guard only: the test opens it
        self.wfile.write(self.body[4:])

    def log_message(self, *args) -> None:
        pass


@pytest.fixture
def slow_csv():
    requested, gate = threading.Event(), threading.Event()
    handler = type("H", (_SlowCSV,), {"requested": requested, "gate": gate})
    httpd = ThreadingHTTPServer(("127.0.0.1", 0), handler)
    thread = threading.Thread(target=httpd.serve_forever, daemon=True)
    thread.start()
    try:
        yield f"http://127.0.0.1:{httpd.server_address[1]}/data.csv", requested, gate
    finally:
        gate.set()
        httpd.shutdown()
        httpd.server_close()
        thread.join(10)


async def test_an_operate_query_cancelled_mid_download_is_interrupted_and_cleans_up(
    slow_csv, tmp_path: Path, monkeypatch
) -> None:
    """Real socket, real DuckDB. operate gives up while the source is still arriving.
    The download cannot be interrupted, but once it lands the query must be, and the
    temporary copy must be removed: no ``dam-operate-*`` directory, no interrupter task
    left behind."""
    url, requested, gate = slow_csv
    scratch = tmp_path / "tmp"
    scratch.mkdir()
    monkeypatch.setattr(tempfile, "tempdir", str(scratch))

    ends: list[str] = []
    real_run = duckquery._run

    def recording_run(*args):
        try:
            out = real_run(*args)
        except duckdb.InterruptException:
            ends.append("interrupted")
            raise
        ends.append("completed")
        return out

    monkeypatch.setattr(duckquery, "_run", recording_run)

    # A cross join that runs for seconds if nothing stops it.
    heavy = "SELECT count(*) AS n FROM data, range(400000000) r(i)"
    call = asyncio.ensure_future(duckquery.run_sql(url, "data.csv", heavy))
    assert await asyncio.to_thread(requested.wait, 30) is True
    assert [p.name.startswith("dam-operate-") for p in scratch.iterdir()] == [True]
    call.cancel()
    with pytest.raises(asyncio.CancelledError):
        await call
    stopping = set(duckquery._STOPPING)
    assert len(stopping) == 1
    gate.set()
    await asyncio.gather(*stopping)

    assert ends == ["interrupted"]
    assert list(scratch.iterdir()) == []
    assert set() == duckquery._STOPPING

    # Positive control: the same source, not cancelled, answers exactly.
    ends.clear()
    result = await duckquery.run_sql(url, "data.csv", "SELECT a, b FROM data ORDER BY a")
    assert result == {
        "columns": [{"name": "a", "type": "BIGINT"}, {"name": "b", "type": "VARCHAR"}],
        "rows": [{"a": 1, "b": "x"}, {"a": 2, "b": "y"}],
        "truncated": False,
    }
    assert ends == ["completed"]
    assert list(scratch.iterdir()) == []


# --- processes: pipes and signals ------------------------------------------------------

_SEARCH_CLI = """
from data_aggregator_mcp import server

async def answer(name, args, ctx=None):
    assert name == "search" and args["query"] == "rna"
    return {"results": [{"id": "zenodo:1", "title": "t"}], "errors": {}}

server._dispatch = answer
server.main(["search", "rna"])
"""


@pytest.mark.xfail(
    strict=True,
    reason=(
        "server._run_search_cli writes its JSON with no BrokenPipeError handling: piped "
        "into a reader that has exited (`| head`), the CLI dies with a Python traceback"
    ),
)
def test_the_search_cli_into_a_closed_pipe_exits_without_a_traceback() -> None:
    """``data-aggregator-mcp search q | head -c1``: the reader leaves before the writer
    is done. Real process, real pipe; only the upstream answer is stubbed (no network)."""
    cmd = [sys.executable, "-c", _SEARCH_CLI]
    # Positive control: an open pipe gets the JSON and exit 0.
    ok = subprocess.run(cmd, capture_output=True, timeout=120, check=False)
    assert (ok.returncode, ok.stdout, ok.stderr) == (
        0,
        b'[{"id": "zenodo:1", "title": "t"}]\n',
        b"",
    )

    read_end, write_end = os.pipe()
    os.close(read_end)  # the reader has already gone
    try:
        closed = subprocess.run(
            cmd, stdout=write_end, stderr=subprocess.PIPE, timeout=120, check=False
        )
    finally:
        os.close(write_end)
    assert b"BrokenPipeError" not in closed.stderr
    assert b"Traceback" not in closed.stderr


_INIT = {
    "jsonrpc": "2.0",
    "id": 1,
    "method": "initialize",
    "params": {
        "protocolVersion": "2025-06-18",
        "capabilities": {},
        "clientInfo": {"name": "audit", "version": "0"},
    },
}


@contextlib.contextmanager
def _serving() -> Iterator[subprocess.Popen]:
    """A stdio server that has answered ``initialize``: it is in its serve loop.

    On exit it is killed and its three pipes are closed (``Popen.__exit__``), however the
    block ends. Pipes left to the garbage collector were finalized during a later test,
    which pytest's unraisable-exception hook then failed with their ResourceWarnings."""
    with subprocess.Popen(
        [sys.executable, "-m", "data_aggregator_mcp"],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
    ) as proc:
        try:
            assert proc.stdin is not None and proc.stdout is not None
            proc.stdin.write((json.dumps(_INIT) + "\n").encode())
            proc.stdin.flush()
            answer = json.loads(proc.stdout.readline())
            assert answer["result"]["serverInfo"]["name"] == "data-aggregator-mcp"
            yield proc
        finally:
            proc.kill()


def _exit_code(proc: subprocess.Popen, within: float) -> int | None:
    try:
        return proc.wait(within)
    except subprocess.TimeoutExpired:
        return None


@pytest.mark.xfail(
    strict=True,
    reason=(
        "the stdio server ignores SIGINT while the client is idle: the cancelled serve "
        "loop waits on the SDK's stdin reader thread, so it exits only when another line "
        "or EOF arrives on stdin"
    ),
)
def test_the_stdio_server_stops_on_sigint_while_its_client_is_idle() -> None:
    """Ctrl-C on ``data-aggregator-mcp`` run from a terminal, or SIGINT from a client.
    ``asyncio.run`` turns the signal into a cancellation of the serve task, but the
    mcp SDK's ``stdio_server`` reads stdin in a worker thread that cannot be cancelled,
    so the process stays up until stdin yields a line (then dies with a KeyboardInterrupt
    traceback) or EOF."""
    # Positive control: EOF on stdin, the shutdown the MCP spec gives a stdio client,
    # stops the server cleanly.
    with _serving() as proc:
        assert proc.stdin is not None and proc.stderr is not None
        proc.stdin.close()
        assert _exit_code(proc, 30) == 0
        assert proc.stderr.read() == b""

    with _serving() as proc:
        proc.send_signal(signal.SIGINT)
        # 0.2 s is typical for the EOF above; the budget only bounds the wait for a
        # process that does not exit at all.
        assert _exit_code(proc, 15) is not None
