"""Where fetch puts things: the record dir an id maps to, the path a manifest name maps
to, and where an extracted archive's members go beside the record's own downloads.

Each test asserts the legitimate layout beside the refusal or rename it pins. Downloads
are served by ``httpx.MockTransport``; nothing touches the network.
"""

from __future__ import annotations

import asyncio
import hashlib
import io
import json
import os
import threading
import zipfile
from collections.abc import AsyncIterator
from pathlib import Path, PurePosixPath, PureWindowsPath

import httpx
import pytest

from data_aggregator_mcp import fetch as fetch_mod
from data_aggregator_mcp.errors import FetchTooLargeError
from data_aggregator_mcp.models import DataResource, FileEntry


def _md5(data: bytes) -> str:
    return "md5:" + hashlib.md5(data, usedforsecurity=False).hexdigest()


def _zip(members: dict[str, bytes]) -> bytes:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        for name, data in members.items():
            zf.writestr(name, data)
    return buf.getvalue()


def _record(*files: FileEntry, rid: str = "zenodo:1") -> DataResource:
    return DataResource(id=rid, source="zenodo", kind="dataset", title="t", files=list(files))


def _entry(name: str, body: bytes) -> FileEntry:
    return FileEntry(name=name, size=len(body), url=f"https://h/{name}", checksum=_md5(body))


def _serving(bodies: dict[str, bytes]) -> httpx.AsyncClient:
    return httpx.AsyncClient(
        transport=httpx.MockTransport(lambda r: httpx.Response(200, content=bodies[str(r.url)]))
    )


def _staging_left(target: Path) -> list[str]:
    return sorted(p.name for p in target.glob(".extract-*"))


# --- _plan_paths: a repeated entry -------------------------------------------------------


def test_k_identical_entries_cost_k_minus_one_renames_and_keep_their_names(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Each repeat of one (name, url) costs one rename, and gets the name the planner
    always gave it (``n`` = its rank), so a cache written before resumes unchanged."""
    real = fetch_mod._renamed
    calls: list[int] = []

    def counted(name: str, basis: str | None, n: int) -> str:
        calls.append(n)
        return real(name, basis, n)

    monkeypatch.setattr(fetch_mod, "_renamed", counted)
    url = "https://h/x.csv"
    planned = fetch_mod._plan_paths([FileEntry(name="x.csv", url=url)] * 300)
    assert planned[0] == PurePosixPath("x.csv")
    assert planned[1:4] == [PurePosixPath(real("x.csv", url, n)) for n in (1, 2, 3)]
    assert len({p.as_posix() for p in planned}) == 300
    assert calls == list(range(1, 300))


# --- _target_dir: one directory per record id --------------------------------------------


def test_every_record_id_gets_its_own_directory_inside_dest(tmp_path: Path) -> None:
    base = tmp_path / "dest"
    # Positive control: ordinary ids keep the layout earlier caches were written in.
    assert fetch_mod._target_dir(_record(rid="zenodo:1"), str(base)) == base / "zenodo" / "1"
    doi = _record(rid="datacite:10.5061/dryad.x")
    assert fetch_mod._target_dir(doi, str(base)) == base / "datacite" / "10.5061" / "dryad.x"

    ids = [
        "s:a:b",
        "s:a/b",
        "s:a%3Ab",
        "s:a\\b",
        "s:a%5Cb",
        "s:x..y",
        "s:x_y",
        "s:.",
        "s:..",
        "s:",
        "s:%",
        "s",
        "s/x",
        "s:x",
        "s:x/../y",
        "s:x//y",
        "s:x/y",
        "..:x",
    ]
    dirs = [fetch_mod._target_dir(_record(rid=i), str(base)) for i in ids]
    assert len(set(dirs)) == len(ids), dict(zip(ids, dirs, strict=True))
    for rid, d in zip(ids, dirs, strict=True):
        rel = d.relative_to(base)
        assert all(p not in ("", ".", "..") and "\\" not in p for p in rel.parts), (rid, d)
        assert Path(os.path.normpath(d)).is_relative_to(base), (rid, d)


def test_an_unknown_user_after_a_tilde_is_left_as_written(tmp_path: Path) -> None:
    """``Path.expanduser`` raises a bare RuntimeError for ``~nosuchuser``; a shell
    leaves it as written, and so does fetch. A plain ``~`` is still the home dir."""
    r = _record(rid="zenodo:1")
    odd = "~no-such-user-for-fetch-tests/x"
    assert fetch_mod._target_dir(r, odd) == Path(odd) / "zenodo" / "1"
    assert fetch_mod._target_dir(r, "~/x") == Path.home() / "x" / "zenodo" / "1"


# --- _relative_path: a Windows drive in any component ------------------------------------


@pytest.mark.parametrize(
    ("name", "expected"),
    [
        ("plain.csv", "plain.csv"),  # control
        ("sub/sample:1.csv", "sub/sample:1.csv"),  # control: a colon past the 2nd char
        ("sub/C:x.csv", "sub/x.csv"),  # Python 3.11 joins this as drive C:
        ("C:C:x.csv", "x.csv"),
        ("C:..\\x.csv", "x.csv"),
        ("C:\\D:\\x.csv", "x.csv"),
        ("C:", None),
    ],
)
def test_no_drive_survives_in_a_planned_path(name: str, expected: str | None) -> None:
    [rel] = fetch_mod._plan_paths([FileEntry(name=name, url="https://h/f")])
    assert (rel.as_posix() if rel is not None else None) == expected
    if rel is not None:
        target = PureWindowsPath("D:/cache/zenodo/1")
        assert (target / rel).is_relative_to(target)


# --- extraction: members are placed around the record's own files ------------------------


async def test_members_are_renamed_around_planned_files_dirs_and_the_sidecar(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Member ``data`` would be a file where the download ``data/x.csv`` needs a dir;
    ``a.zip/inner.txt`` a dir where the archive itself is a file; ``.dataresource.json``
    the provenance sidecar. Each is renamed, the way a colliding download is."""
    monkeypatch.setattr(fetch_mod, "_MAX_CONCURRENCY", 1)  # x.csv first, then the archive
    x = b"x,y\n1,2\n"
    members = {
        "keep.txt": b"keep",
        "data": b"member data",
        "a.zip/inner.txt": b"inner",
        ".dataresource.json": b"not the sidecar",
    }
    arc = _zip(members)
    record = _record(_entry("data/x.csv", x), _entry("a.zip", arc))
    target = tmp_path / "zenodo" / "1"
    bodies = {"https://h/data/x.csv": x, "https://h/a.zip": arc}
    async with _serving(bodies) as client:
        out = await fetch_mod.fetch_files(client, record, dest=str(tmp_path), extract=True)
        again = await fetch_mod.fetch_files(client, record, dest=str(tmp_path), extract=True)

    # Positive control: the downloads, the plain member and the sidecar are where planned.
    assert (target / "data" / "x.csv").read_bytes() == x
    assert (target / "a.zip").read_bytes() == arc
    assert (target / "keep.txt").read_bytes() == b"keep"
    assert json.loads((target / ".dataresource.json").read_text())["id"] == "zenodo:1"
    # Every member is on disk with its own bytes, at a path of its own: the three that
    # clash are renamed (the tag hashes the archive's url and the member's path).
    assert [Path(p).relative_to(target).as_posix() for p in out.paths] == [
        ".dataresource~aef56301.json",
        "a.zip",
        "a~626509a4.zip/inner.txt",
        "data/x.csv",
        "data~76a40352",
        "keep.txt",
    ]
    assert {Path(p).read_bytes() for p in out.paths} == {x, arc, *members.values()}
    # A resume re-extracts to the same names, and leaves no staging dir behind.
    assert again.resumed == ["a.zip", "data/x.csv"]
    assert again.paths == out.paths
    assert _staging_left(target) == []


async def test_a_refused_archive_leaves_the_sibling_download_and_no_staging(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The archive's own member ``README.md`` is opened, then the archive is refused for
    size. The record's verified ``README.md`` beside it must still be there, whole."""
    monkeypatch.setattr(fetch_mod, "_MAX_CONCURRENCY", 1)
    readme = b"the record's README\n"
    arc = _zip({"README.md": b"r", "big.bin": b"b" * 4000})
    record = _record(_entry("README.md", readme), _entry("code.zip", arc))
    bodies = {"https://h/README.md": readme, "https://h/code.zip": arc}
    target = tmp_path / "zenodo" / "1"
    async with _serving(bodies) as client:
        with pytest.raises(FetchTooLargeError, match="for code.zip"):
            await fetch_mod.fetch_files(
                client, record, dest=str(tmp_path), extract=True, max_bytes=len(readme) + 2000
            )
        assert (target / "README.md").read_bytes() == readme
        assert _staging_left(target) == []
        # Positive control: with room for it, the same archive extracts beside the README.
        out = await fetch_mod.fetch_files(client, record, dest=str(tmp_path), extract=True)
    assert (target / "README.md").read_bytes() == readme
    assert (target / "big.bin").read_bytes() == b"b" * 4000
    assert len(out.paths) == len(set(out.paths)) == 4
    assert _staging_left(target) == []


# --- the size pre-check ------------------------------------------------------------------


async def test_a_damaged_copy_on_disk_is_still_charged_against_max_bytes(tmp_path: Path) -> None:
    """Only a copy that verifies is free; a damaged one will be downloaded again."""
    a = b"a" * 64
    record = _record(_entry("a.bin", a), _entry("b.bin", a))
    target = tmp_path / "zenodo" / "1"
    target.mkdir(parents=True)
    (target / "b.bin").write_bytes(a)  # verified: free
    (target / "a.bin").write_bytes(b"x" * 64)  # same size, wrong bytes: still to download
    async with _serving({"https://h/a.bin": a, "https://h/b.bin": a}) as client:
        with pytest.raises(FetchTooLargeError, match="total 64 bytes exceed max_bytes=63"):
            await fetch_mod.fetch_files(client, record, dest=str(tmp_path), max_bytes=63)
        out = await fetch_mod.fetch_files(client, record, dest=str(tmp_path), max_bytes=64)
    assert (out.resumed, out.bytes) == (["b.bin"], 64)
    assert (target / "a.bin").read_bytes() == a


async def test_two_members_differing_only_in_case_get_two_names(tmp_path: Path) -> None:
    """``File.txt`` and ``file.txt`` are two files here and one file on a case-insensitive
    filesystem, where the second would replace the first: each member is placed around
    the members placed before it, compared as the plan is, case-folded."""
    arc = _zip({"File.txt": b"upper", "file.txt": b"lower", "other.txt": b"o"})
    record = _record(_entry("a.zip", arc))
    target = tmp_path / "zenodo" / "1"
    async with _serving({"https://h/a.zip": arc}) as client:
        out = await fetch_mod.fetch_files(client, record, dest=str(tmp_path), extract=True)
        again = await fetch_mod.fetch_files(client, record, dest=str(tmp_path), extract=True)
    rels = [Path(p).relative_to(target).as_posix() for p in out.paths]
    # Positive control: the archive, the first of the twins and an unrelated member keep
    # their names.
    assert {"a.zip", "File.txt", "other.txt"} <= set(rels)
    assert len({r.lower() for r in rels}) == len(rels) == 4
    assert {Path(p).read_bytes() for p in out.paths} == {arc, b"upper", b"lower", b"o"}
    assert again.paths == out.paths  # a resume re-extracts to the same names


async def _race_a_sibling_against_an_extraction(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, max_bytes: int, *, force: bool = False
) -> tuple[list[str], object]:
    """Fetch ``a.zip`` (extracting 2,000 bytes) beside ``s.bin`` (1,000 bytes), whose body
    is only sent once the extraction has started. The extraction then waits until the
    sibling has either charged its chunk or is waiting to (the 30 s bound only ends a
    deadlock). Returns the order of events and the fetch's result or error."""
    arc = _zip({"inner.bin": b"I" * 2000})
    sibling = b"S" * 1000
    loop = asyncio.get_running_loop()
    extracting = asyncio.Event()
    settled = threading.Event()
    log: list[str] = []

    real_extract = fetch_mod.archive.extract_archive

    def spy(path: Path, dest: Path, *, max_bytes: int) -> list[Path]:
        log.append("extract-start")
        loop.call_soon_threadsafe(extracting.set)
        assert settled.wait(30)
        try:
            return real_extract(path, dest, max_bytes=max_bytes)
        finally:
            log.append("extract-end")

    real_debit = fetch_mod._Budget.debit

    async def debit(self: fetch_mod._Budget, n: int, name: str) -> None:
        if name != "s.bin":
            return await real_debit(self, n, name)
        if self.lock.locked():
            settled.set()  # the sibling waits on the budget: let the extraction go on
        await real_debit(self, n, name)
        log.append("sibling-charged")
        settled.set()

    monkeypatch.setattr(fetch_mod.archive, "extract_archive", spy)
    monkeypatch.setattr(fetch_mod._Budget, "debit", debit)

    async def late_body() -> AsyncIterator[bytes]:
        await extracting.wait()
        yield sibling

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/s.bin":
            return httpx.Response(200, content=late_body())
        return httpx.Response(200, content=arc)

    record = _record(_entry("a.zip", arc), _entry("s.bin", sibling))
    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        try:
            result: object = await fetch_mod.fetch_files(
                client, record, dest=str(tmp_path), extract=True, max_bytes=max_bytes, force=force
            )
        except FetchTooLargeError as exc:
            result = exc
    return log, result


def _bytes_on_disk(target: Path) -> int:
    return sum(p.stat().st_size for p in target.rglob("*") if p.is_file())


async def test_a_sibling_download_cannot_spend_the_bytes_an_extraction_is_using(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The extraction ceiling is the headroom left when it starts. A sibling download
    that charged its chunk while the archive unpacked in its thread spent the same
    bytes: the archive's members landed, then its charge was refused, with more than
    max_bytes on disk. The sibling's chunk now waits for the extraction to be charged."""
    arc_len = len(_zip({"inner.bin": b"I" * 2000}))

    # Positive control: with room for everything, both land and the fetch succeeds.
    roomy = tmp_path / "roomy"
    log, out = await _race_a_sibling_against_an_extraction(
        roomy, monkeypatch, arc_len + 2000 + 1000
    )
    assert isinstance(out, fetch_mod.FetchResult), out
    assert [Path(p).name for p in out.paths] == ["a.zip", "inner.bin", "s.bin"]

    tight = tmp_path / "tight"
    max_bytes = arc_len + 2000 + 500
    log, err = await _race_a_sibling_against_an_extraction(tight, monkeypatch, max_bytes)
    assert log[:2] == ["extract-start", "extract-end"], log
    assert isinstance(err, FetchTooLargeError)
    assert str(err) == "[FetchTooLargeError] stream exceeded max_bytes while fetching s.bin"
    assert _bytes_on_disk(tight / "zenodo" / "1") <= max_bytes

    # With force no charge is refused, so the sibling has nothing to wait for: its chunk
    # is charged while the archive unpacks, and both land.
    log, out = await _race_a_sibling_against_an_extraction(
        tmp_path / "forced", monkeypatch, max_bytes, force=True
    )
    assert log == ["extract-start", "sibling-charged", "extract-end"]
    assert isinstance(out, fetch_mod.FetchResult), out


@pytest.mark.parametrize("first", ["a.zip", "b.zip"])
async def test_a_members_name_does_not_depend_on_which_archive_extracted_first(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, first: str
) -> None:
    """Each archive places its members around the plan and its own earlier members, never
    around another archive's: a name that turned on extraction order would change from
    one run to the next (the order is a race), leaving the last run's copy behind.
    Twins across two archives are not renamed yet (one file on a case-insensitive
    filesystem); a rule for them must not depend on that order either."""
    monkeypatch.setattr(fetch_mod, "_MAX_CONCURRENCY", 1)  # manifest order = extract order
    a = _zip({"a.txt": b"from a", "x.txt": b"ax"})
    b = _zip({"A.TXT": b"from b", "y.txt": b"by"})
    entries = {"a.zip": _entry("a.zip", a), "b.zip": _entry("b.zip", b)}
    order = [first, *(n for n in entries if n != first)]
    target = tmp_path / "zenodo" / "1"
    async with _serving({"https://h/a.zip": a, "https://h/b.zip": b}) as client:
        out = await fetch_mod.fetch_files(
            client, _record(*(entries[n] for n in order)), dest=str(tmp_path), extract=True
        )
    rels = sorted(Path(p).relative_to(target).as_posix() for p in out.paths)
    assert rels == ["A.TXT", "a.txt", "a.zip", "b.zip", "x.txt", "y.txt"]
    assert (target / "a.txt").read_bytes() == b"from a"
    assert (target / "A.TXT").read_bytes() == b"from b"


def _staging_dir(path: str | os.PathLike[str]) -> str | None:
    """The name of the ``.extract-*`` directory ``path`` sits in, if any."""
    return next((p.name for p in Path(path).parents if p.name.startswith(".extract-")), None)


async def test_extractions_take_turns_placing_their_members_even_with_force(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Each archive places its members around its own copy of the plan, which is right
    only while no other archive of the fetch is moving members into the same dir. With
    force the budget lock was skipped, so two archives extracted at once, and each moved
    the members both ship (``LICENSE``, ``NOTICE``) over the other's: the record dir
    ended with one archive's LICENSE beside the other's NOTICE, which no extraction
    order produces. Extractions of one fetch now take turns, force or not.

    A rendezvous drives the overlap, with no timing. The first archive to move a member
    into place moves ``LICENSE``, then waits until the other archive's extraction has
    taken its first step on the event loop, which either hands it to a worker thread or
    holds it back; if it was handed over, the first waits until it has moved both its
    twins. The 30 s bound only ends a deadlock."""
    a = _zip({"LICENSE": b"license a", "NOTICE": b"notice a", "a.txt": b"a"})
    b = _zip({"LICENSE": b"license b", "NOTICE": b"notice b", "b.txt": b"b"})
    record = _record(_entry("a.zip", a), _entry("b.zip", b))
    bodies = {"https://h/a.zip": a, "https://h/b.zip": b}
    expected = ["LICENSE", "LICENSE", "NOTICE", "NOTICE", "a.txt", "a.zip", "b.txt", "b.zip"]

    def placed(dest: Path, out: fetch_mod.FetchResult) -> tuple[list[str], dict[str, bytes]]:
        target = dest / "zenodo" / "1"
        rels = sorted(Path(p).relative_to(target).as_posix() for p in out.paths)
        return rels, {n: (target / n).read_bytes() for n in ("LICENSE", "NOTICE", "a.txt", "b.txt")}

    # Positive control: one archive at a time (manifest order), the placement as before.
    # Each archive reports the twins it moved; the later one's copies are what remain.
    with monkeypatch.context() as m:
        m.setattr(fetch_mod, "_MAX_CONCURRENCY", 1)
        async with _serving(bodies) as client:
            out = await fetch_mod.fetch_files(
                client, record, dest=str(tmp_path / "seq"), extract=True, force=True
            )
    assert placed(tmp_path / "seq", out) == (
        expected,
        {"LICENSE": b"license b", "NOTICE": b"notice b", "a.txt": b"a", "b.txt": b"b"},
    )

    cond = threading.Condition()
    order: list[str] = []  # staging dirs, in the order they first moved a member
    moved: dict[str, int] = {}  # staging dir -> members it has moved into place
    seen = {"stepped": 0, "handed": 0}  # extractions past their first step / in a thread

    real_replace = os.replace

    def replace(src: str | os.PathLike[str], dst: str | os.PathLike[str]) -> None:
        stage = _staging_dir(src)
        if stage is None or _staging_dir(dst) is not None:  # not a move into place
            return real_replace(src, dst)
        with cond:
            if stage not in order:
                order.append(stage)
            first, n = order[0], moved.get(stage, 0)
            if stage == first and n == 1:
                assert cond.wait_for(
                    lambda: (
                        seen["stepped"] == 2
                        and (seen["handed"] == 1 or any(moved[s] >= 2 for s in order[1:]))
                    ),
                    30,
                )
            elif stage != first and n == 0:
                assert cond.wait_for(lambda: moved.get(first, 0) >= 1, 30)
        real_replace(src, dst)
        with cond:
            moved[stage] = n + 1
            cond.notify_all()

    real_to_thread = asyncio.to_thread

    async def to_thread(func, /, *args, **kwargs):  # type: ignore[no-untyped-def]
        if func.__qualname__.startswith("_extract."):
            with cond:
                seen["handed"] += 1
                cond.notify_all()
        return await real_to_thread(func, *args, **kwargs)

    real_extract = fetch_mod._extract

    async def extract(*args):  # type: ignore[no-untyped-def]
        task = asyncio.ensure_future(real_extract(*args))
        await asyncio.sleep(0)  # its first step: handed to a thread, or held back
        with cond:
            seen["stepped"] += 1
            cond.notify_all()
        return await task

    monkeypatch.setattr(os, "replace", replace)
    monkeypatch.setattr(asyncio, "to_thread", to_thread)
    monkeypatch.setattr(fetch_mod, "_extract", extract)
    async with _serving(bodies) as client:
        out = await fetch_mod.fetch_files(
            client, record, dest=str(tmp_path / "par"), extract=True, force=True
        )
    rels, content = placed(tmp_path / "par", out)
    assert seen["stepped"] == 2 and len(order) == 2  # both archives extracted
    assert rels == expected
    assert (content["a.txt"], content["b.txt"]) == (b"a", b"b")
    # The twins left behind are one archive's pair: whichever extracted last.
    assert (content["LICENSE"], content["NOTICE"]) in {
        (b"license a", b"notice a"),
        (b"license b", b"notice b"),
    }, content
