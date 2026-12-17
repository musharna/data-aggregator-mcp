"""Concurrency and re-entrancy audit: parallel callers on shared files and schedules,
cancelled and retried runs.

Each test drives the real code path: real files under ``tmp_path``, real ``flock``, real
tar archives, and an ``httpx.MockTransport`` in place of the network. The strict xfails
are bugs found by this audit, left unfixed here (source edits were out of scope); each
one's reason names what a caller sees.
"""

from __future__ import annotations

import asyncio
import hashlib
import io
import json
import tarfile
import threading
from collections.abc import AsyncIterator
from pathlib import Path

import httpx
import pytest

from data_aggregator_mcp import _ratelimit, archive
from data_aggregator_mcp import fetch as fetch_mod
from data_aggregator_mcp.errors import FetchTooLargeError
from data_aggregator_mcp.models import DataResource, FileEntry

_FROZEN = 1000.0  # every claim reads the same wall clock: the worst case, all at once


def _tgz(members: dict[str, bytes]) -> bytes:
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w:gz") as tf:
        for name, data in members.items():
            info = tarfile.TarInfo(name)
            info.size = len(data)
            tf.addfile(info, io.BytesIO(data))
    return buf.getvalue()


def _resource(name: str, body: bytes, rid: str = "zenodo:7") -> DataResource:
    return DataResource(
        id=rid,
        source="zenodo",
        kind="dataset",
        title="t",
        files=[
            FileEntry(
                name=name,
                size=len(body),
                url=f"https://x/{name}",
                checksum=f"md5:{hashlib.md5(body, usedforsecurity=False).hexdigest()}",
            )
        ],
    )


def _serving(body: bytes) -> httpx.AsyncClient:
    return httpx.AsyncClient(
        transport=httpx.MockTransport(lambda _: httpx.Response(200, content=body))
    )


def _parts(target: Path) -> list[str]:
    return sorted(p.name for p in target.rglob(".fetch-*.part"))


# --- NCBI's machine-wide schedule ---------------------------------------------------


def test_threads_of_one_process_claim_distinct_evenly_spaced_slots(tmp_path: Path) -> None:
    """``SharedSchedule.acquire`` claims through ``asyncio.to_thread``, so the claims of
    one process race each other in threads, not only across processes. ``flock`` locks an
    open file description, and each claim opens its own, so 40 threads released at once
    must still get 40 slots exactly ``1/rate`` apart, none shared."""
    rate = _ratelimit._ncbi_rate()
    assert rate == 2.0  # the keyless production rate (conftest clears NCBI_API_KEY)
    schedule = _ratelimit.SharedSchedule(tmp_path / "ncbi.schedule", rate, now=lambda: _FROZEN)
    n = 40  # 20 s of slots: inside the 30 s horizon
    start = threading.Barrier(n)
    waits: list[float] = []
    lock = threading.Lock()

    def claim() -> None:
        start.wait()
        wait = schedule._claim()
        with lock:
            waits.append(wait)

    threads = [threading.Thread(target=claim) for _ in range(n)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert sorted(waits) == [k / rate for k in range(n)]
    # The file holds the next free slot, for the next process to read.
    assert float((tmp_path / "ncbi.schedule").read_text()) == _FROZEN + n / rate


@pytest.mark.xfail(
    strict=True,
    reason="a queue of NCBI claims past _MAX_AHEAD (30 s, 61 claims at the keyless 2/s) is "
    "taken for a corrupt file and reset to now: claim 62 gets claim 1's slot, claim 63 "
    "claim 2's, so requests go out in pairs at twice the paced rate",
)
def test_a_backlog_past_the_horizon_keeps_every_slot_distinct(tmp_path: Path) -> None:
    """The horizon exists to recover from a clock that jumped back or a file that is not
    ours. A real backlog that reaches it (stream deadlines cancel waiters but never give
    their slots back, so one search can leave many claimed) is reset the same way, and
    every slot after the reset is one already handed out."""
    rate = _ratelimit._ncbi_rate()
    assert rate == 2.0
    schedule = _ratelimit.SharedSchedule(tmp_path / "ncbi.schedule", rate, now=lambda: _FROZEN)
    waits = [schedule._claim() for _ in range(64)]
    # Positive control: up to the horizon, the slots are exactly 1/rate apart.
    assert waits[:61] == [k / rate for k in range(61)]
    # The defect: 62, 63 and 64 are granted the slots of 1, 2 and 3 (0.0, 0.5, 1.0).
    assert waits[61:] == [61 / rate, 62 / rate, 63 / rate]


# --- fetch: work on the event loop while other calls wait --------------------------


@pytest.mark.xfail(
    strict=True,
    reason="fetch(extract=true) unpacks the archive synchronously on the event-loop thread "
    "(fetch.py _extract -> archive.extract_archive): every other download in the fetch and "
    "every other tool call on the server stalls until the archive is fully written",
)
async def test_archive_extraction_leaves_the_event_loop_free(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    body = _tgz({"a.txt": b"A" * 500, "b.txt": b"B" * 500})
    resource = _resource("bundle.tar.gz", body)
    loop_thread = threading.get_ident()
    on_loop: list[bool] = []
    real = archive.extract_archive

    def spy(path: Path, dest: Path, *, max_bytes: int) -> list[Path]:
        # On the loop's own thread nothing else on the loop can run until this returns.
        on_loop.append(threading.get_ident() == loop_thread)
        return real(path, dest, max_bytes=max_bytes)

    monkeypatch.setattr(archive, "extract_archive", spy)
    async with _serving(body) as client:
        out = await fetch_mod.fetch_files(client, resource, dest=str(tmp_path), extract=True)
    target = tmp_path / "zenodo" / "7"
    # Positive control: the archive was fetched and its members written whole.
    assert out.paths == [
        str(target / "a.txt"),
        str(target / "b.txt"),
        str(target / "bundle.tar.gz"),
    ]
    assert (target / "a.txt").read_bytes() == b"A" * 500
    assert (target / "b.txt").read_bytes() == b"B" * 500
    assert on_loop == [False]


@pytest.mark.xfail(
    strict=True,
    reason="a resumed fetch hashes the whole file already on disk synchronously on the "
    "event-loop thread (fetch.py _download_one -> _already_complete -> hashlib.file_digest): "
    "re-fetching a multi-GB record freezes every other tool call for the length of the hash",
)
async def test_resume_verification_leaves_the_event_loop_free(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    body = b"col1,col2\n1,2\n" * 100
    resource = _resource("d.csv", body)
    target = tmp_path / "zenodo" / "7"
    target.mkdir(parents=True)
    (target / "d.csv").write_bytes(body)  # a complete copy from an earlier run
    loop_thread = threading.get_ident()
    on_loop: list[bool] = []
    real = fetch_mod._already_complete

    def spy(out: Path, f: FileEntry) -> bool:
        on_loop.append(threading.get_ident() == loop_thread)
        return real(out, f)

    monkeypatch.setattr(fetch_mod, "_already_complete", spy)
    requested: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        requested.append(str(request.url))
        return httpx.Response(200, content=body)

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        out = await fetch_mod.fetch_files(client, resource, dest=str(tmp_path))
    # Positive control: the copy on disk was verified and kept, nothing downloaded.
    assert out.resumed == ["d.csv"]
    assert out.bytes == 0
    assert requested == []
    assert on_loop == [False]


# --- fetch: a retry must not destroy an earlier run's output -------------------------


@pytest.mark.xfail(
    strict=True,
    reason="a re-extraction that fails (here: a retry with a smaller max_bytes) unlinks every "
    "member it rewrote, so the members a previous successful fetch extracted are deleted "
    "(archive.py extract_archive's except BaseException cleanup)",
)
async def test_a_failed_reextraction_keeps_the_members_an_earlier_run_extracted(
    tmp_path: Path,
) -> None:
    """The same class as ``test_fetch_atomic``'s "a failed re-fetch leaves the good copy
    untouched", one step later: the archive is kept, but what it held is not."""
    body = _tgz({"a.txt": b"A" * 500, "b.txt": b"B" * 500})
    resource = _resource("bundle.tar.gz", body)
    target = tmp_path / "zenodo" / "7"
    async with _serving(body) as client:
        first = await fetch_mod.fetch_files(client, resource, dest=str(tmp_path), extract=True)
    assert first.paths == [
        str(target / "a.txt"),
        str(target / "b.txt"),
        str(target / "bundle.tar.gz"),
    ]
    # The retry resumes the verified archive and re-extracts it under a budget its
    # 1,000 extracted bytes do not fit: refused, as it should be.
    assert len(body) < 600
    async with _serving(body) as client:
        with pytest.raises(FetchTooLargeError, match="extracted size exceeds max_bytes=600"):
            await fetch_mod.fetch_files(
                client, resource, dest=str(tmp_path), extract=True, max_bytes=600
            )
    assert (target / "bundle.tar.gz").read_bytes() == body  # positive control: archive kept
    # The defect: the first run's members are gone.
    assert (target / "a.txt").read_bytes() == b"A" * 500
    assert (target / "b.txt").read_bytes() == b"B" * 500


# --- fetch: overlapping and cancelled downloads of one file ---------------------------


async def test_two_overlapping_fetches_of_one_file_both_land_it_whole(tmp_path: Path) -> None:
    """An agent can call fetch twice for one record before the first returns. Both
    streams are held open until both have started, so their writes truly overlap: each
    must stream to a partial of its own, and the file must end up whole."""
    body = b"0123456789" * 1000
    half = len(body) // 2
    resource = _resource("d.bin", body)
    started = 0
    both = asyncio.Event()

    async def stream() -> AsyncIterator[bytes]:
        nonlocal started
        yield body[:half]
        started += 1
        if started == 2:
            both.set()
        await both.wait()
        yield body[half:]

    def handler(_: httpx.Request) -> httpx.Response:
        return httpx.Response(200, content=stream())

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        first, second = await asyncio.gather(
            fetch_mod.fetch_files(client, resource, dest=str(tmp_path), force=True),
            fetch_mod.fetch_files(client, resource, dest=str(tmp_path), force=True),
        )
    target = tmp_path / "zenodo" / "7"
    assert started == 2  # the two streams overlapped
    assert first.paths == second.paths == [str(target / "d.bin")]
    assert first.bytes == second.bytes == len(body)
    assert (target / "d.bin").read_bytes() == body
    assert _parts(target) == []
    sidecar = json.loads((target / ".dataresource.json").read_text())
    assert sidecar["id"] == "zenodo:7"


async def test_a_fetch_cancelled_mid_stream_keeps_the_old_copy_and_no_partial(
    tmp_path: Path,
) -> None:
    """The caller (an MCP cancel, a client gone) cancels the fetch itself while a body is
    half written. The partial must go and the complete copy from an earlier run stay."""
    old = b"old complete copy\n" * 50
    new = b"new copy, finished on the retry\n" * 50
    resource = _resource("d.bin", new)
    target = tmp_path / "zenodo" / "7"
    target.mkdir(parents=True)
    (target / "d.bin").write_bytes(old)
    half_written = asyncio.Event()
    never = asyncio.Event()

    async def stream() -> AsyncIterator[bytes]:
        yield new[:100]
        # Resumed for the next chunk only after the first was written to disk.
        half_written.set()
        await never.wait()
        yield new[100:]

    def handler(_: httpx.Request) -> httpx.Response:
        return httpx.Response(200, content=stream())

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        call = asyncio.ensure_future(
            fetch_mod.fetch_files(client, resource, dest=str(tmp_path), force=True)
        )
        await half_written.wait()
        call.cancel()
        with pytest.raises(asyncio.CancelledError):
            await call
    # Nothing but the old copy: no partial under any name, no sidecar for a failed fetch.
    assert sorted(p.name for p in target.iterdir()) == ["d.bin"]
    assert (target / "d.bin").read_bytes() == old
    # Positive control: the retry, not cut off, replaces it with the whole new body.
    async with _serving(new) as client:
        again = await fetch_mod.fetch_files(client, resource, dest=str(tmp_path), force=True)
    assert again.paths == [str(target / "d.bin")]
    assert again.bytes == len(new)
    assert (target / "d.bin").read_bytes() == new
    assert sorted(p.name for p in target.iterdir()) == [".dataresource.json", "d.bin"]
