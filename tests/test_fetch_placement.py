"""Where fetch puts things: the record dir an id maps to, the path a manifest name maps
to, and where an extracted archive's members go beside the record's own downloads.

Each test asserts the legitimate layout beside the refusal or rename it pins. Downloads
are served by ``httpx.MockTransport``; nothing touches the network.
"""

from __future__ import annotations

import hashlib
import io
import json
import os
import zipfile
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
