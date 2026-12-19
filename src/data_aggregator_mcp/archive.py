"""Safe extraction of downloaded zip/tar archives (opt-in, used by fetch).

The archive's name decides its format: ``is_archive`` and ``extract_archive`` read the
same suffix tables. Sniffing the bytes cannot decide it, because ``zipfile.is_zipfile``
finds a zip's end record anywhere in the last 64 KiB, so a plain ``.tar`` whose last
member is a ``.zip`` sniffs as that zip.

Guards every member against path-traversal (zip-slip, tar '../', absolute paths,
symlink/hardlink members) and bounds the cumulative extracted size. A hostile, runaway
or unreadable archive fails loud rather than writing outside ``dest`` or filling disk.

Members are written into a private staging directory inside ``dest`` and moved into
place only once the whole archive has been read and checked against what ``dest``
already holds, so a failed extraction leaves ``dest`` as it found it: the files a
previous extraction (or a download) left there survive a refused or interrupted one.
"""

from __future__ import annotations

import os
import tarfile
import tempfile
import zipfile
from collections.abc import Generator, Iterator
from contextlib import closing, contextmanager
from pathlib import Path, PurePath
from typing import IO

from data_aggregator_mcp.errors import FetchTooLargeError, UpstreamUnavailableError

_ZIP_SUFFIXES = (".zip",)
_TAR_SUFFIXES = (".tar", ".tar.gz", ".tgz", ".tar.bz2", ".tbz2", ".tar.xz")
_ARCHIVE_SUFFIXES = _ZIP_SUFFIXES + _TAR_SUFFIXES
_CHUNK = 1 << 16  # 64 KiB: the most of one member held in memory at a time

_Members = Generator[tuple[str, IO[bytes]], None, None]


def is_archive(name: str) -> bool:
    return name.lower().endswith(_ARCHIVE_SUFFIXES)


@contextmanager
def _reading(path: Path) -> Iterator[None]:
    """Report a failure to decode the archive's bytes (corrupt, truncated, encrypted, an
    unsupported compression method) as the archive's, not as a bare library error."""
    try:
        yield
    except Exception as exc:
        raise UpstreamUnavailableError(
            f"{path.name} could not be read as an archive ({type(exc).__name__}: {exc})"
        ) from exc


@contextmanager
def _writing(path: Path, member_name: str) -> Iterator[None]:
    """Report a member that cannot be created where its name puts it (a file where a
    directory must go, a directory where a file must go, a name too long for the
    filesystem) as the archive's refusal, not as a bare OSError naming a local path."""
    try:
        yield
    except OSError as exc:
        raise UpstreamUnavailableError(
            f"archive member {member_name!r} of {path.name} cannot be written "
            f"({exc.strerror}) — refusing"
        ) from exc


def _make_dirs(top: Path, rel: PurePath, known: dict[Path, None], *, exist_ok: bool) -> None:
    """Create each directory of ``rel`` under ``top``, one level at a time, recording
    each in ``known`` (in creation order) and skipping those already there.

    Not ``Path.mkdir(parents=True)`` or ``os.makedirs``: both recurse once per missing
    level, so a member 1,200 directories deep raised RecursionError."""
    cur = top
    for part in rel.parts:
        cur = cur / part
        if cur not in known:
            cur.mkdir(exist_ok=exist_ok)
            known[cur] = None


def _in_the_way(root: Path, rel: PurePath, checked: dict[Path, None]) -> Path | None:
    """What already in ``root`` would stop ``rel`` from being moved into place: a
    directory at ``rel`` itself, or a non-directory where one of its parents must go."""
    for parent in reversed(rel.parents[:-1]):
        here = root / parent
        if here not in checked:
            if here.exists() and not here.is_dir():
                return here
            checked[here] = None
    return root / rel if (root / rel).is_dir() else None


def _safe_dest(root: Path, member_name: str) -> Path:
    """Resolve a member to a file path strictly inside ``root`` or fail loud."""
    if "\x00" in member_name:
        # A tar's PAX path header can carry one; no file name can, and resolve() would
        # raise a bare ValueError ("embedded null character in path").
        raise UpstreamUnavailableError(
            f"archive member {member_name!r} holds a NUL byte, which no file name can — refusing"
        )
    target = (root / member_name).resolve()
    if target == root or not target.is_relative_to(root):
        raise UpstreamUnavailableError(
            f"archive member {member_name!r} escapes the extraction dir — refusing"
        )
    return target


def _zip_members(path: Path) -> _Members:
    with _reading(path):
        zf = zipfile.ZipFile(path)
    with zf:
        for info in zf.infolist():
            if info.is_dir():
                continue
            with _reading(path):
                src = zf.open(info)
            yield info.filename, src


def _tar_members(path: Path) -> _Members:
    with _reading(path):
        # Opened apart from its `with` so that only a failure to open is the archive's.
        tf = tarfile.open(path)  # noqa: SIM115 - closed by the `with tf` below
    with tf:
        with _reading(path):
            members = tf.getmembers()
        for member in members:
            if member.issym() or member.islnk():
                raise UpstreamUnavailableError(
                    f"archive member {member.name!r} is a link — refusing"
                )
            if not member.isfile():  # a directory, device or fifo: nothing to write
                continue
            src = tf.extractfile(member)  # builds a reader; a failure surfaces on read
            assert src is not None  # extractfile returns None only for a non-file member
            yield member.name, src


def _chunks(src: IO[bytes], path: Path) -> Iterator[bytes]:
    while True:
        with _reading(path):
            chunk = src.read(_CHUNK)
        if not chunk:
            return
        yield chunk


def extract_archive(path: Path, dest: Path, *, max_bytes: int) -> list[Path]:
    """Extract ``path`` (zip or tar*, by its name) into ``dest``; return the written paths.

    Fails loud (``UpstreamUnavailableError``) on a traversal/link member, a member that
    cannot be written where its name puts it (under another member's file, or onto a
    directory already in ``dest``), or an unreadable archive, and
    (``FetchTooLargeError``) when the cumulative extracted size exceeds ``max_bytes``.
    A member replaces a file of its name already in ``dest`` only once the whole
    extraction has succeeded; on any failure ``dest`` is left as it was found.
    """
    low = path.name.lower()
    if low.endswith(_ZIP_SUFFIXES):
        members = _zip_members(path)
    elif low.endswith(_TAR_SUFFIXES):
        members = _tar_members(path)
    else:
        raise UpstreamUnavailableError(f"{path.name} is not named as a zip/tar archive")
    dest.mkdir(parents=True, exist_ok=True)
    root = dest.resolve()
    # In ``dest``, so the move into place is a same-filesystem rename; a short name, like
    # fetch's ``.fetch-*.part``, because it lengthens every staged member's path.
    staging = Path(tempfile.mkdtemp(prefix=".extract-", dir=root))
    # Insertion-ordered sets. A repeated member is one file; a staged directory is
    # removed after the files in it, in the reverse of the order it was created.
    staged: dict[Path, str] = {}  # final path -> the member name that put it there
    staged_dirs: dict[Path, None] = {}
    total = 0
    try:
        with closing(members):
            for name, src in members:
                # The member reader is closed however its member is refused: a zip's
                # reader holds the archive's file open past ZipFile.close(), so one left
                # to the error's traceback kept the descriptor for as long as the caller
                # held the error.
                with src:
                    out = _safe_dest(root, name)
                    rel = out.relative_to(root)
                    with _writing(path, name):
                        # Every directory under ``staging`` is one this loop made, so one
                        # that already exists as a file is a member's, which is the clash.
                        _make_dirs(staging, rel.parent, staged_dirs, exist_ok=False)
                        fh = (staging / rel).open("wb")
                    with fh:
                        staged.setdefault(out, name)
                        for chunk in _chunks(src, path):
                            total += len(chunk)
                            if total > max_bytes:
                                raise FetchTooLargeError(
                                    f"extracted size exceeds max_bytes={max_bytes} for {path.name}"
                                )
                            fh.write(chunk)
        # Every check that can refuse runs before the first member is moved into place.
        checked: dict[Path, None] = {}
        for out, name in staged.items():
            clash = _in_the_way(root, out.relative_to(root), checked)
            if clash is not None:
                raise UpstreamUnavailableError(
                    f"archive member {name!r} of {path.name} cannot be written: "
                    f"{clash.relative_to(root).as_posix()!r} is already in the extraction "
                    "dir — refusing"
                )
        made: dict[Path, None] = {}
        for out in staged:
            rel = out.relative_to(root)
            _make_dirs(root, rel.parent, made, exist_ok=True)
            os.replace(staging / rel, out)
    finally:
        for out in staged:
            (staging / out.relative_to(root)).unlink(missing_ok=True)
        for d in reversed(staged_dirs):
            d.rmdir()
        staging.rmdir()
    return list(staged)
