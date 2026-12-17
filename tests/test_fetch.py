from __future__ import annotations

import asyncio
import hashlib
import signal
from pathlib import Path

import httpx
import pytest
from pytest_httpx import HTTPXMock

from data_aggregator_mcp import fetch as fetch_mod
from data_aggregator_mcp.errors import FetchTooLargeError, ValidationError
from data_aggregator_mcp.models import DataResource, FileEntry


def _resource(content: bytes) -> DataResource:
    return DataResource(
        id="zenodo:1",
        source="zenodo",
        kind="dataset",
        title="t",
        files=[
            FileEntry(
                name="d.csv",
                size=len(content),
                url="https://zenodo.org/api/records/1/files/d.csv/content",
                checksum=f"md5:{hashlib.md5(content).hexdigest()}",
            )
        ],
    )


async def test_fetch_writes_file_and_sidecar(httpx_mock: HTTPXMock, tmp_path: Path) -> None:
    content = b"col1,col2\n1,2\n"
    httpx_mock.add_response(
        url="https://zenodo.org/api/records/1/files/d.csv/content", content=content
    )
    async with httpx.AsyncClient() as client:
        out = await fetch_mod.fetch_files(client, _resource(content), dest=str(tmp_path))
    assert len(out.paths) == 1
    written = Path(out.paths[0])
    assert written.read_bytes() == content
    assert (written.parent / ".dataresource.json").exists()


async def test_fetch_rejects_over_max_bytes(httpx_mock: HTTPXMock, tmp_path: Path) -> None:
    content = b"x" * 100
    async with httpx.AsyncClient() as client:
        with pytest.raises(FetchTooLargeError):
            await fetch_mod.fetch_files(
                client, _resource(content), dest=str(tmp_path), max_bytes=10
            )


async def test_fetch_glob_filters_files(httpx_mock: HTTPXMock, tmp_path: Path) -> None:
    content = b"data"
    r = _resource(content)
    r.files.append(FileEntry(name="readme.txt", size=4, url="https://x/readme", checksum=None))
    httpx_mock.add_response(
        url="https://zenodo.org/api/records/1/files/d.csv/content", content=content
    )
    async with httpx.AsyncClient() as client:
        out = await fetch_mod.fetch_files(client, r, dest=str(tmp_path), files="*.csv")
    assert len(out.paths) == 1 and out.paths[0].endswith("d.csv")


async def test_concurrent_fetches_to_distinct_dests(httpx_mock: HTTPXMock, tmp_path: Path) -> None:
    """Concurrent-write check (async analog of the multiprocessing.Pool default):
    two fetches racing to distinct dirs must both land their file without collision."""
    content = b"data"
    for _ in range(2):
        httpx_mock.add_response(
            url="https://zenodo.org/api/records/1/files/d.csv/content", content=content
        )
    r = _resource(content)
    async with httpx.AsyncClient() as client:
        outs = await asyncio.gather(
            fetch_mod.fetch_files(client, r, dest=str(tmp_path / "a")),
            fetch_mod.fetch_files(client, r, dest=str(tmp_path / "b")),
        )
    assert all(len(o.paths) == 1 for o in outs)
    assert (tmp_path / "a" / "zenodo" / "1" / "d.csv").read_bytes() == content
    assert (tmp_path / "b" / "zenodo" / "1" / "d.csv").read_bytes() == content


async def test_fetch_sanitizes_path_traversal_name(httpx_mock: HTTPXMock, tmp_path: Path) -> None:
    """An uploader-controlled file key with parent-dir segments must not escape dest."""
    content = b"evil"
    r = DataResource(
        id="zenodo:1",
        source="zenodo",
        kind="dataset",
        title="t",
        files=[
            FileEntry(
                name="../../../escaped.txt",
                size=4,
                url="https://zenodo.org/api/records/1/files/x/content",
                checksum=None,
            )
        ],
    )
    httpx_mock.add_response(url="https://zenodo.org/api/records/1/files/x/content", content=content)
    async with httpx.AsyncClient() as client:
        out = await fetch_mod.fetch_files(client, r, dest=str(tmp_path))
    for p in out.paths:
        assert Path(p).resolve().is_relative_to(tmp_path.resolve())
    assert not (tmp_path.parent / "escaped.txt").exists()


async def test_fetch_stream_404_raises_not_found(httpx_mock: HTTPXMock, tmp_path: Path) -> None:
    from data_aggregator_mcp.errors import NotFoundError

    r = _resource(b"x")
    httpx_mock.add_response(url=r.files[0].url, status_code=404)
    async with httpx.AsyncClient() as client:
        with pytest.raises(NotFoundError):
            await fetch_mod.fetch_files(client, r, dest=str(tmp_path))


async def test_fetch_stream_500_raises_upstream(httpx_mock: HTTPXMock, tmp_path: Path) -> None:
    from data_aggregator_mcp.errors import UpstreamUnavailableError

    r = _resource(b"x")
    httpx_mock.add_response(url=r.files[0].url, status_code=503)
    async with httpx.AsyncClient() as client:
        with pytest.raises(UpstreamUnavailableError):
            await fetch_mod.fetch_files(client, r, dest=str(tmp_path))


async def test_fetch_stream_transport_error_raises_upstream(
    httpx_mock: HTTPXMock, tmp_path: Path
) -> None:
    from data_aggregator_mcp.errors import UpstreamUnavailableError

    r = _resource(b"x")
    httpx_mock.add_exception(httpx.ConnectError("boom"), url=r.files[0].url)
    async with httpx.AsyncClient() as client:
        with pytest.raises(UpstreamUnavailableError):
            await fetch_mod.fetch_files(client, r, dest=str(tmp_path))


async def test_fetch_extract_unpacks_archive(httpx_mock: HTTPXMock, tmp_path: Path) -> None:
    import io
    import tarfile

    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w:gz") as tf:
        data = b"inner"
        info = tarfile.TarInfo("inner.txt")
        info.size = len(data)
        tf.addfile(info, io.BytesIO(data))
    content = buf.getvalue()
    r = DataResource(
        id="zenodo:9",
        source="zenodo",
        kind="dataset",
        title="t",
        files=[
            FileEntry(
                name="bundle.tar.gz",
                size=len(content),
                url="https://zenodo.org/api/records/9/files/bundle.tar.gz/content",
                checksum=None,
            )
        ],
    )
    httpx_mock.add_response(url=r.files[0].url, content=content)
    async with httpx.AsyncClient() as client:
        out = await fetch_mod.fetch_files(client, r, dest=str(tmp_path), extract=True)
    assert any(p.endswith("inner.txt") for p in out.paths)  # member extracted
    assert any(p.endswith("bundle.tar.gz") for p in out.paths)  # archive kept


def _pdf_resource(url: str) -> DataResource:
    return DataResource(
        id="pubmed:1",
        source="pubmed",
        kind="publication",
        title="t",
        files=[FileEntry(name="fulltext.pdf", mime="application/pdf", url=url, checksum=None)],
    )


async def test_fetch_unverified_html_instead_of_pdf_fails_loud(
    httpx_mock: HTTPXMock, tmp_path: Path
) -> None:
    from data_aggregator_mcp.errors import UpstreamUnavailableError

    url = "https://pub.example/paywall"
    httpx_mock.add_response(url=url, content=b"<!DOCTYPE html><html><body>Sign in</body></html>")
    async with httpx.AsyncClient() as client:
        with pytest.raises(UpstreamUnavailableError, match="not the declared"):
            await fetch_mod.fetch_files(client, _pdf_resource(url), dest=str(tmp_path))
    # the bogus file must not be left on disk
    assert not any(tmp_path.rglob("fulltext.pdf"))


async def test_fetch_unverified_real_pdf_ok(httpx_mock: HTTPXMock, tmp_path: Path) -> None:
    url = "https://pub.example/real.pdf"
    httpx_mock.add_response(url=url, content=b"%PDF-1.7\n...bytes...")
    async with httpx.AsyncClient() as client:
        out = await fetch_mod.fetch_files(client, _pdf_resource(url), dest=str(tmp_path))
    assert out.paths and Path(out.paths[0]).read_bytes().startswith(b"%PDF")


# --- Task 3: resume (idempotent re-fetch) -------------------------------------
#
# These use a hand-rolled httpx.MockTransport rather than the pytest_httpx
# fixture so we can count exactly which URLs were actually requested (to prove a
# resumed file was NOT downloaded again).


def _counting_client(bodies: dict[str, bytes], requested: list[str]) -> httpx.AsyncClient:
    """An AsyncClient whose transport records every requested URL into
    ``requested`` and returns ``bodies[url]`` (404 if absent)."""

    def _handler(request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        requested.append(url)
        if url in bodies:
            return httpx.Response(200, content=bodies[url])
        return httpx.Response(404)

    return httpx.AsyncClient(transport=httpx.MockTransport(_handler))


async def test_fetch_resume_checksum_match_skips_download(tmp_path: Path) -> None:
    content = b"col1,col2\n1,2\n"
    r = _resource(content)
    url = r.files[0].url
    target = tmp_path / "zenodo" / "1"
    target.mkdir(parents=True)
    (target / "d.csv").write_bytes(content)  # pre-existing, checksum-correct

    requested: list[str] = []
    async with _counting_client({url: content}, requested) as client:
        out = await fetch_mod.fetch_files(client, r, dest=str(tmp_path))

    assert url not in requested  # NO network request for the resumed file
    assert out.resumed == ["d.csv"]
    assert out.bytes == 0  # nothing transferred
    assert len(out.paths) == 1 and out.paths[0].endswith("d.csv")


async def test_fetch_resume_size_match_skips_download(tmp_path: Path) -> None:
    content = b"abcd"
    r = DataResource(
        id="zenodo:1",
        source="zenodo",
        kind="dataset",
        title="t",
        files=[FileEntry(name="d.bin", size=4, url="https://x/d.bin", checksum=None)],
    )
    target = tmp_path / "zenodo" / "1"
    target.mkdir(parents=True)
    (target / "d.bin").write_bytes(content)  # size matches, no checksum

    requested: list[str] = []
    async with _counting_client({"https://x/d.bin": content}, requested) as client:
        out = await fetch_mod.fetch_files(client, r, dest=str(tmp_path))

    assert "https://x/d.bin" not in requested
    assert out.resumed == ["d.bin"]


async def test_fetch_resume_checksum_mismatch_redownloads(tmp_path: Path) -> None:
    content = b"col1,col2\n1,2\n"
    r = _resource(content)
    url = r.files[0].url
    target = tmp_path / "zenodo" / "1"
    target.mkdir(parents=True)
    (target / "d.csv").write_bytes(b"stale corrupt bytes")  # checksum will NOT match

    requested: list[str] = []
    async with _counting_client({url: content}, requested) as client:
        out = await fetch_mod.fetch_files(client, r, dest=str(tmp_path))

    assert url in requested  # re-downloaded
    assert out.resumed == []
    assert (target / "d.csv").read_bytes() == content


async def test_fetch_resume_no_checksum_no_size_redownloads(tmp_path: Path) -> None:
    content = b"unknowable"
    r = DataResource(
        id="zenodo:1",
        source="zenodo",
        kind="dataset",
        title="t",
        files=[FileEntry(name="d.bin", size=None, url="https://x/d.bin", checksum=None)],
    )
    target = tmp_path / "zenodo" / "1"
    target.mkdir(parents=True)
    (target / "d.bin").write_bytes(content)  # can't verify → must re-download

    requested: list[str] = []
    async with _counting_client({"https://x/d.bin": content}, requested) as client:
        out = await fetch_mod.fetch_files(client, r, dest=str(tmp_path))

    assert "https://x/d.bin" in requested
    assert out.resumed == []


async def test_fetch_resume_force_redownloads_despite_match(tmp_path: Path) -> None:
    content = b"col1,col2\n1,2\n"
    r = _resource(content)
    url = r.files[0].url
    target = tmp_path / "zenodo" / "1"
    target.mkdir(parents=True)
    (target / "d.csv").write_bytes(content)  # checksum-correct, but force overrides

    requested: list[str] = []
    async with _counting_client({url: content}, requested) as client:
        out = await fetch_mod.fetch_files(client, r, dest=str(tmp_path), force=True)

    assert url in requested  # force re-downloads
    assert out.resumed == []


# --- Task 4: parallel downloads ----------------------------------------------


class _SlowStream(httpx.AsyncByteStream):
    """Streams ``content`` in chunks, sleeping ``delay`` seconds before each
    chunk so multiple in-flight downloads measurably overlap."""

    def __init__(self, content: bytes, *, chunk: int, delay: float) -> None:
        self._content = content
        self._chunk = chunk
        self._delay = delay

    async def __aiter__(self):
        for i in range(0, len(self._content), self._chunk):
            await asyncio.sleep(self._delay)
            yield self._content[i : i + self._chunk]

    async def aclose(self) -> None:  # noqa: D401
        return None


def _multi_resource(files: list[FileEntry]) -> DataResource:
    return DataResource(id="zenodo:1", source="zenodo", kind="dataset", title="t", files=files)


async def test_fetch_four_files_all_land_stable_order(tmp_path: Path) -> None:
    bodies = {f"https://x/f{i}.bin": f"body-{i}".encode() for i in range(4)}
    files = [
        FileEntry(
            name=f"f{i}.bin", size=len(b), url=u, checksum=f"md5:{hashlib.md5(b).hexdigest()}"
        )
        for i, (u, b) in enumerate(bodies.items())
    ]

    def _handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, content=bodies[str(request.url)])

    async with httpx.AsyncClient(transport=httpx.MockTransport(_handler)) as client:
        out = await fetch_mod.fetch_files(client, _multi_resource(files), dest=str(tmp_path))

    target = tmp_path / "zenodo" / "1"
    for i, b in enumerate(bodies.values()):
        assert (target / f"f{i}.bin").read_bytes() == b
    assert len(out.paths) == 4
    assert out.paths == sorted(out.paths)  # stable regardless of completion order


class _RendezvousStream(httpx.AsyncByteStream):
    """Streams ``content``, but before its first chunk waits at ``barrier`` until every
    download is mid-stream at once: only downloads that overlap can all pass it. A
    download that waits ``stall_s`` without the others arriving is recorded in
    ``stalled`` and breaks the barrier, so a serial fetch ends in a failed assertion
    instead of a hang. ``live`` counts the streams in flight and keeps its peak."""

    def __init__(
        self,
        content: bytes,
        *,
        barrier: asyncio.Barrier,
        live: dict[str, int],
        stalled: list[int],
        stall_s: float,
    ) -> None:
        self._content = content
        self._barrier = barrier
        self._live = live
        self._stalled = stalled
        self._stall_s = stall_s

    async def __aiter__(self):
        self._live["now"] += 1
        self._live["peak"] = max(self._live["peak"], self._live["now"])
        try:
            try:
                await asyncio.wait_for(self._barrier.wait(), self._stall_s)
            except TimeoutError:
                self._stalled.append(self._live["now"])
                await self._barrier.abort()
            except asyncio.BrokenBarrierError:
                self._stalled.append(self._live["now"])
            for i in range(0, len(self._content), 8):
                yield self._content[i : i + 8]
        finally:
            self._live["now"] -= 1

    async def aclose(self) -> None:  # noqa: D401
        return None


async def test_fetch_parallel_overlaps_in_time(tmp_path: Path) -> None:
    """REAL-EXECUTION concurrency proof: as many files as the fetch runs at once
    (_MAX_CONCURRENCY, 4), each holding its download open at a barrier until all of
    them are mid-stream together. Bounded-concurrency gather must run them overlapping
    to get past it; a serial fetch leaves the first download alone at the barrier.
    Proved by ordering, not timing: the stall guard only ends a deadlock, so a slow
    host cannot fail it and a fast serial run cannot pass it."""
    n_files = fetch_mod._MAX_CONCURRENCY
    assert n_files == 4
    barrier = asyncio.Barrier(n_files)
    live = {"now": 0, "peak": 0}
    stalled: list[int] = []
    bodies = {f"https://x/f{i}.bin": (b"z" * 32) for i in range(n_files)}
    files = [
        FileEntry(name=f"f{i}.bin", size=len(b), url=u, checksum=None)
        for i, (u, b) in enumerate(bodies.items())
    ]

    def _handler(request: httpx.Request) -> httpx.Response:
        stream = _RendezvousStream(
            bodies[str(request.url)], barrier=barrier, live=live, stalled=stalled, stall_s=30.0
        )
        return httpx.Response(200, stream=stream)

    async with httpx.AsyncClient(transport=httpx.MockTransport(_handler)) as client:
        out = await fetch_mod.fetch_files(client, _multi_resource(files), dest=str(tmp_path))

    # Positive control: every file still lands whole.
    assert len(out.paths) == n_files
    for i in range(n_files):
        assert (tmp_path / "zenodo" / "1" / f"f{i}.bin").read_bytes() == b"z" * 32
    # The overlap itself: no download was left waiting, all four were in flight at once.
    assert stalled == [], f"no overlap: downloads gave up waiting with {stalled} in flight"
    assert live["peak"] == n_files


async def test_fetch_parallel_one_404_raises_and_cleans_partial(tmp_path: Path) -> None:
    """One file 404s while siblings are mid-stream. The whole fetch must raise
    (fail-loud), the 404'd file leaves no partial, and the run does not hang."""
    from data_aggregator_mcp.errors import NotFoundError

    # Siblings stream slowly (long per-chunk sleep) so the immediate 404
    # cancels them while they are still mid-stream — exercising the
    # CancelledError → partial-cleanup path rather than a clean completion.
    delay = 0.25
    good = {f"https://x/f{i}.bin": (b"z" * 320) for i in range(3)}
    bad_url = "https://x/bad.bin"
    files = [
        FileEntry(name=f"f{i}.bin", size=320, url=u, checksum=None) for i, u in enumerate(good)
    ]
    files.append(FileEntry(name="bad.bin", size=320, url=bad_url, checksum=None))

    def _handler(request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        if url == bad_url:
            return httpx.Response(404)
        return httpx.Response(200, stream=_SlowStream(good[url], chunk=8, delay=delay))

    async with httpx.AsyncClient(transport=httpx.MockTransport(_handler)) as client:
        with pytest.raises(NotFoundError):
            await asyncio.wait_for(
                fetch_mod.fetch_files(client, _multi_resource(files), dest=str(tmp_path)),
                timeout=5.0,  # guards against a hang
            )

    target = tmp_path / "zenodo" / "1"
    assert not (target / "bad.bin").exists()  # 404 partial removed
    # Cancellation cleanup is load-bearing: the slow siblings were cancelled
    # mid-stream (their first chunk is gated behind asyncio.sleep), so their
    # BaseException(CancelledError) handler must have unlinked each partial. No
    # *.bin file may survive a failed fetch.
    assert sorted(p.name for p in target.glob("*.bin")) == []


async def test_fetch_parallel_under_declared_stream_blows_budget(tmp_path: Path) -> None:
    """A file under-declares its size; the real stream blows the shared byte
    budget → FetchTooLargeError (fail-loud), even under concurrency."""
    big = b"y" * 10_000
    # Declare a tiny size so the upfront pre-check passes, then stream far more.
    files = [
        FileEntry(name="a.bin", size=10, url="https://x/a.bin", checksum=None),
        FileEntry(name="b.bin", size=10, url="https://x/b.bin", checksum=None),
    ]
    bodies = {"https://x/a.bin": big, "https://x/b.bin": big}

    def _handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, content=bodies[str(request.url)])

    async with httpx.AsyncClient(transport=httpx.MockTransport(_handler)) as client:
        with pytest.raises(FetchTooLargeError):
            await fetch_mod.fetch_files(
                client, _multi_resource(files), dest=str(tmp_path), max_bytes=100
            )


# --- Task 5: progress notifications ------------------------------------------


async def test_fetch_invokes_on_progress_once_per_file(tmp_path: Path) -> None:
    """on_progress is awaited once per file with a running done-count covering
    1..N and a constant total==N. Completion order under concurrency is
    nondeterministic, so assert the SET of done-values rather than strict order."""
    n = 5
    bodies = {f"https://x/f{i}.bin": f"body-{i}".encode() for i in range(n)}
    files = [
        FileEntry(
            name=f"f{i}.bin", size=len(b), url=u, checksum=f"md5:{hashlib.md5(b).hexdigest()}"
        )
        for i, (u, b) in enumerate(bodies.items())
    ]

    def _handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, content=bodies[str(request.url)])

    calls: list[tuple[int, int, str]] = []

    async def _recorder(done: int, total: int, name: str) -> None:
        calls.append((done, total, name))

    async with httpx.AsyncClient(transport=httpx.MockTransport(_handler)) as client:
        out = await fetch_mod.fetch_files(
            client, _multi_resource(files), dest=str(tmp_path), on_progress=_recorder
        )

    assert len(out.paths) == n
    assert len(calls) == n  # once per file
    dones = sorted(c[0] for c in calls)
    assert dones == list(range(1, n + 1))  # done covers 1..N
    assert {c[1] for c in calls} == {n}  # total constant == N
    assert {c[2] for c in calls} == {f"f{i}.bin" for i in range(n)}


async def test_fetch_none_on_progress_is_noop(tmp_path: Path) -> None:
    """on_progress=None (the default) must not break the fetch."""
    body = b"hello"
    files = [
        FileEntry(
            name="a.bin",
            size=len(body),
            url="https://x/a.bin",
            checksum=f"md5:{hashlib.md5(body).hexdigest()}",
        )
    ]

    def _handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, content=body)

    async with httpx.AsyncClient(transport=httpx.MockTransport(_handler)) as client:
        out = await fetch_mod.fetch_files(
            client, _multi_resource(files), dest=str(tmp_path), on_progress=None
        )
    assert len(out.paths) == 1


# --- Fix 2: extraction budget shares download budget -------------------------


async def test_fetch_extract_budget_shared_with_download(
    httpx_mock: HTTPXMock, tmp_path: Path
) -> None:
    """Extraction max_bytes must be the REMAINING budget after the download, not
    the original cap. If the download already consumed most of the budget, an
    archive whose extracted content would exceed the remainder must raise
    FetchTooLargeError — not silently write up to 2x max_bytes total."""
    import io
    import tarfile as tarfile_mod

    # plain_body is 400 bytes (download budget cost: 400).
    # arc_inner is 500 bytes uncompressed but compresses to ~105 bytes (gzip).
    # Total download cost: ~505 bytes → well under max_bytes=1000.
    # Remaining budget after downloads: ~495 bytes.
    # Extraction needs 500 bytes → must fail with shared budget, but would succeed
    # if extraction receives the full original cap (1000) instead of the remainder.
    # size=None on both entries so the pre-flight declared-total check cannot interfere.
    plain_body = b"P" * 400  # 400-byte plain file; download cost ≈ 400
    arc_inner = b"I" * 500  # 500 bytes uncompressed; ~105 bytes compressed

    buf = io.BytesIO()
    with tarfile_mod.open(fileobj=buf, mode="w:gz") as tf:
        info = tarfile_mod.TarInfo("inner.bin")
        info.size = len(arc_inner)
        tf.addfile(info, io.BytesIO(arc_inner))
    arc_body = buf.getvalue()
    # Verify the test invariant: downloads fit, extraction alone busts the remainder.
    assert len(plain_body) + len(arc_body) < 1000, "downloads must fit within budget"
    assert len(arc_inner) > 1000 - len(plain_body) - len(arc_body), (
        "extraction must exceed remainder"
    )

    # size=None on all entries so the pre-flight declared-total check is bypassed;
    # only the shared runtime budget can enforce the ceiling.
    resource = DataResource(
        id="zenodo:99",
        source="zenodo",
        kind="dataset",
        title="t",
        files=[
            FileEntry(name="plain.bin", size=None, url="https://x/plain.bin"),
            FileEntry(name="bundle.tar.gz", size=None, url="https://x/bundle.tar.gz"),
        ],
    )
    httpx_mock.add_response(url="https://x/plain.bin", content=plain_body)
    httpx_mock.add_response(url="https://x/bundle.tar.gz", content=arc_body)

    async with httpx.AsyncClient() as client:
        with pytest.raises(FetchTooLargeError):
            await fetch_mod.fetch_files(
                client, resource, dest=str(tmp_path), max_bytes=1000, extract=True
            )


async def test_fetch_extract_small_archive_within_budget_succeeds(
    httpx_mock: HTTPXMock, tmp_path: Path
) -> None:
    """A small archive whose extracted content fits within the remaining budget
    must succeed normally — the shared-budget fix must not break the happy path."""
    import io
    import tarfile as tarfile_mod

    arc_inner = b"OK" * 10  # 20 bytes extracted

    buf = io.BytesIO()
    with tarfile_mod.open(fileobj=buf, mode="w:gz") as tf:
        info = tarfile_mod.TarInfo("inner.txt")
        info.size = len(arc_inner)
        tf.addfile(info, io.BytesIO(arc_inner))
    arc_body = buf.getvalue()

    resource = DataResource(
        id="zenodo:88",
        source="zenodo",
        kind="dataset",
        title="t",
        files=[FileEntry(name="tiny.tar.gz", size=len(arc_body), url="https://x/tiny.tar.gz")],
    )
    httpx_mock.add_response(url="https://x/tiny.tar.gz", content=arc_body)

    async with httpx.AsyncClient() as client:
        out = await fetch_mod.fetch_files(
            client, resource, dest=str(tmp_path), max_bytes=10_000, extract=True
        )
    assert any(p.endswith("inner.txt") for p in out.paths)


# --- Fix 3: URL scheme allowlist for downloads --------------------------------


async def test_fetch_rejects_file_scheme_url(tmp_path: Path) -> None:
    """A FileEntry with a file:// URL must be rejected with UpstreamUnavailableError
    before any I/O — a poisoned metadata record must not read local files."""
    from data_aggregator_mcp.errors import UpstreamUnavailableError

    resource = DataResource(
        id="zenodo:1",
        source="zenodo",
        kind="dataset",
        title="t",
        files=[FileEntry(name="passwd", url="file:///etc/passwd")],
    )
    async with httpx.AsyncClient() as client:
        with pytest.raises(UpstreamUnavailableError, match="file://"):
            await fetch_mod.fetch_files(client, resource, dest=str(tmp_path))
    # Nothing should have been written
    assert not list(tmp_path.rglob("passwd"))


# --- checksum verification must not fail *silently* ------------------------------------


def _one(checksum: str | None, body: bytes) -> DataResource:
    return DataResource(
        id="zenodo:1",
        source="zenodo",
        kind="dataset",
        title="t",
        files=[FileEntry(name="d.bin", url="https://x/d.bin", checksum=checksum, size=len(body))],
    )


def _serve(body: bytes):
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, content=body)

    return httpx.MockTransport(handler)


@pytest.mark.parametrize("algo", ["dandi-etag", "notanalgo", "blake3"])
async def test_unsupported_checksum_algorithm_is_reported_not_swallowed(
    tmp_path: Path, algo: str
) -> None:
    """A declared checksum we cannot compute must not look like a verified download.

    `_hasher` returns None for an unknown algorithm and the verify branch is
    `if h is not None and f.checksum`, so before this the file completed with no signal at
    all — indistinguishable from a record that declared nothing. The algorithm is
    upstream's choice (dataone, dryad and zenodo pass it straight through), so DANDI's
    `dandi-etag` reaches this for real; raising would break working fetches, hence a report
    rather than an error.
    """
    body = b"content\n"
    async with httpx.AsyncClient(transport=_serve(body)) as client:
        out = await fetch_mod.fetch_files(client, _one(f"{algo}:abc", body), dest=str(tmp_path))
    assert len(out.paths) == 1, "the file should still download"
    assert out.unverified == ["d.bin"], "an unverifiable checksum must be surfaced"


async def test_a_verified_download_is_not_flagged_unverified(tmp_path: Path) -> None:
    """Positive control: flagging everything would satisfy the test above and be useless."""
    body = b"content\n"
    good = "md5:" + hashlib.md5(body).hexdigest()
    async with httpx.AsyncClient(transport=_serve(body)) as client:
        out = await fetch_mod.fetch_files(client, _one(good, body), dest=str(tmp_path))
    assert out.paths and out.unverified == []


async def test_no_declared_checksum_is_deliberately_not_listed(tmp_path: Path) -> None:
    """`unverified` names records whose integrity claim we could not honour. A record that
    makes no claim is visible from `files[].checksum` already, and listing every one would
    bury the case that actually misleads."""
    body = b"content\n"
    async with httpx.AsyncClient(transport=_serve(body)) as client:
        out = await fetch_mod.fetch_files(client, _one(None, body), dest=str(tmp_path))
    assert out.paths and out.unverified == []


async def test_a_supported_checksum_that_mismatches_still_raises(tmp_path: Path) -> None:
    """The control itself must be untouched: where it binds, it still fails loud."""
    from data_aggregator_mcp.errors import UpstreamUnavailableError

    body = b"content\n"
    async with httpx.AsyncClient(transport=_serve(body)) as client:
        with pytest.raises(UpstreamUnavailableError, match="checksum mismatch"):
            await fetch_mod.fetch_files(client, _one("md5:" + "0" * 32, body), dest=str(tmp_path))


# --- audit 2026-09-22: H1 empty fetch, H2 name collisions, L20 checksum case ------------


def _by_url(bodies: dict[str, bytes]):
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, content=bodies[str(request.url)])

    return httpx.MockTransport(handler)


async def test_a_fetch_that_downloads_nothing_is_an_error_not_success(tmp_path: Path) -> None:
    """H1: a restricted/metadata-only record (files=[]), a glob matching nothing, and a
    manifest whose every entry is unfetchable all used to return success with paths=[]
    — indistinguishable from "fetched" to a caller reading only the status."""
    from data_aggregator_mcp.errors import NotFoundError, ValidationError

    body = b"a,b\n1,2\n"
    good = _one(None, body)
    empty = good.model_copy(update={"files": []})
    no_urls = good.model_copy(update={"files": [FileEntry(name="d.bin", url=None)]})
    async with httpx.AsyncClient(transport=_serve(body)) as client:
        with pytest.raises(NotFoundError, match="no downloadable files"):
            await fetch_mod.fetch_files(client, empty, dest=str(tmp_path))
        with pytest.raises(ValidationError, match=r"matched none of the 1 file"):
            await fetch_mod.fetch_files(client, good, dest=str(tmp_path), files="*.tsv")
        with pytest.raises(NotFoundError, match="none of the 1 selected file"):
            await fetch_mod.fetch_files(client, no_urls, dest=str(tmp_path))
        # Positive control: the same record with a real file and a matching glob succeeds.
        out = await fetch_mod.fetch_files(client, good, dest=str(tmp_path), files="*.bin")
    assert len(out.paths) == 1 and Path(out.paths[0]).read_bytes() == body


async def test_files_sharing_a_basename_do_not_overwrite_each_other(tmp_path: Path) -> None:
    """H2: fetch reduced every name to its basename, so hf:nyu-mll/glue's
    ``cola/train.parquet`` and ``sst2/train.parquet`` landed on ONE path (30/69 files
    lost, the survivor chosen by completion order). Relative directories are kept."""
    bodies = {
        "https://x.example/a/data.csv": b"AAAA from dir a\n",
        "https://x.example/b/data.csv": b"BBBB from dir b\n",
        "https://x.example/top.csv": b"top\n",
    }
    r = DataResource(
        id="hf:o/n",
        source="huggingface",
        kind="dataset",
        title="t",
        files=[
            FileEntry(name="a/data.csv", url="https://x.example/a/data.csv"),
            FileEntry(name="b/data.csv", url="https://x.example/b/data.csv"),
            FileEntry(name="top.csv", url="https://x.example/top.csv"),
        ],
    )
    async with httpx.AsyncClient(transport=_by_url(bodies)) as client:
        out = await fetch_mod.fetch_files(client, r, dest=str(tmp_path))
    assert len(set(out.paths)) == 3, out.paths
    base = tmp_path / "hf" / "o" / "n"
    got = {Path(p).relative_to(base).as_posix(): Path(p).read_bytes() for p in out.paths}
    assert got == {
        "a/data.csv": bodies["https://x.example/a/data.csv"],
        "b/data.csv": bodies["https://x.example/b/data.csv"],
        "top.csv": b"top\n",
    }


async def test_identical_names_are_disambiguated_not_overwritten(tmp_path: Path) -> None:
    """H2, second shape: cellxgene names files by dataset TITLE, so two datasets titled
    "Lung" both became ``Lung.h5ad``. Colliding names get a stable, distinct path; the
    first keeps the plain name (positive control: a unique name is untouched)."""
    bodies = {"https://x.example/d1.h5ad": b"DATA-D1", "https://x.example/d2.h5ad": b"DATA-D2"}
    r = DataResource(
        id="cellxgene:c1",
        source="cellxgene",
        kind="dataset",
        title="t",
        files=[
            FileEntry(name="Lung.h5ad", url="https://x.example/d1.h5ad"),
            FileEntry(name="Lung.h5ad", url="https://x.example/d2.h5ad"),
        ],
    )
    async with httpx.AsyncClient(transport=_by_url(bodies)) as client:
        out = await fetch_mod.fetch_files(client, r, dest=str(tmp_path))
        again = await fetch_mod.fetch_files(client, r, dest=str(tmp_path), force=True)
    contents = sorted(Path(p).read_bytes() for p in out.paths)
    assert contents == [b"DATA-D1", b"DATA-D2"], out.paths
    assert any(Path(p).name == "Lung.h5ad" for p in out.paths)
    assert again.paths == out.paths, "disambiguated names must be stable across runs"


async def test_traversal_segments_are_dropped_but_the_relative_path_kept(tmp_path: Path) -> None:
    """Keeping directories must not reopen the traversal hole the basename cut closed."""
    r = DataResource(
        id="zenodo:1",
        source="zenodo",
        kind="dataset",
        title="t",
        files=[
            FileEntry(name="../../sub/../x.txt", url="https://x.example/x"),
            FileEntry(name="/abs/y.txt", url="https://x.example/y"),
        ],
    )
    bodies = {"https://x.example/x": b"x", "https://x.example/y": b"y"}
    async with httpx.AsyncClient(transport=_by_url(bodies)) as client:
        out = await fetch_mod.fetch_files(client, r, dest=str(tmp_path))
    base = (tmp_path / "zenodo" / "1").resolve()
    assert len(out.paths) == 2
    for p in out.paths:
        assert Path(p).resolve().is_relative_to(base), p
    assert not (tmp_path.parent / "x.txt").exists()


@pytest.mark.parametrize("declared", ["upper-hex", "upper-algo"])
async def test_checksum_comparison_ignores_hex_and_algorithm_case(
    tmp_path: Path, declared: str
) -> None:
    """L20: DataONE publishes ``MD5`` / upper-case hex; the correct bytes were rejected
    as a checksum mismatch because the comparison was case-sensitive."""
    from data_aggregator_mcp.errors import UpstreamUnavailableError

    body = b"hello"
    hexd = hashlib.md5(body).hexdigest()
    checksum = f"md5:{hexd.upper()}" if declared == "upper-hex" else f"MD5:{hexd}"
    async with httpx.AsyncClient(transport=_serve(body)) as client:
        out = await fetch_mod.fetch_files(client, _one(checksum, body), dest=str(tmp_path))
        assert out.paths and out.unverified == []
        # The resume path compares the same way (no pointless re-download).
        again = await fetch_mod.fetch_files(client, _one(checksum, body), dest=str(tmp_path))
        assert again.resumed == ["d.bin"]
        # Negative control: wrong bytes still fail, whatever the case.
        with pytest.raises(UpstreamUnavailableError, match="checksum mismatch"):
            await fetch_mod.fetch_files(
                client, _one("MD5:" + "A" * 32, body), dest=str(tmp_path), force=True
            )


def _within(seconds: int, fn, *args):
    """Run a synchronous call, failing (not hanging) if it does not return in time."""

    def expire(*_):
        raise TimeoutError(f"{fn.__name__} did not return within {seconds} s")

    previous = signal.signal(signal.SIGALRM, expire)
    signal.alarm(seconds)
    try:
        return fn(*args)
    finally:
        signal.alarm(0)
        signal.signal(signal.SIGALRM, previous)


def test_a_path_through_a_planned_file_gets_its_own_directory_instead_of_hanging() -> None:
    """A file ``Data`` then ``data/x.csv``: renaming the leaf never clears a clash on its
    directory, so planning looped forever, synchronously, on the server's event loop.
    Names are uploader-controlled, and a case-insensitive pair is a legal git tree."""
    entries = [
        FileEntry(name="Data", url="https://h/1"),
        FileEntry(name="data/x.csv", url="https://h/2"),
        FileEntry(name="data/y.csv", url="https://h/3"),
        FileEntry(name="other/z.csv", url="https://h/4"),  # positive control: no clash, untouched
    ]
    planned = _within(5, fetch_mod._plan_paths, entries)
    # The directory's tag is taken from its own path, so its files stay together.
    assert [p.as_posix() for p in planned] == [
        "Data",
        "data~fa80af8f/x.csv",
        "data~fa80af8f/y.csv",
        "other/z.csv",
    ]


async def test_a_dest_holding_a_nul_byte_is_refused_before_any_request(tmp_path: Path) -> None:
    """Issue 338: ``dest`` comes straight from the fetch tool's arguments, and a NUL in it
    surfaced as a bare ``ValueError`` from the first mkdir ("embedded null character in
    path"), naming neither the argument nor what was refused."""
    content = b"col1,col2\n1,2\n"
    sent: list[str] = []

    def handle(request: httpx.Request) -> httpx.Response:
        sent.append(str(request.url))
        return httpx.Response(200, content=content)

    async with httpx.AsyncClient(transport=httpx.MockTransport(handle)) as client:
        with pytest.raises(ValidationError, match=r"dest '.*foo\\x00bar' holds a NUL byte"):
            await fetch_mod.fetch_files(client, _resource(content), dest=f"{tmp_path}/foo\x00bar")
        assert sent == []
        # Positive control: the same fetch into a plain dest writes the file.
        out = await fetch_mod.fetch_files(client, _resource(content), dest=f"{tmp_path}/foobar")
    assert [Path(p).read_bytes() for p in out.paths] == [content]
