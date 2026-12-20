"""Stream files to a content-addressed disk cache. Returns paths, never bytes."""

from __future__ import annotations

import asyncio
import contextlib
import fnmatch
import hashlib
import logging
import ntpath
import os
import shutil
import tempfile
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from pathlib import Path, PurePosixPath

import httpx

from data_aggregator_mcp import archive, egress
from data_aggregator_mcp.errors import (
    FetchTooLargeError,
    NotFoundError,
    UpstreamUnavailableError,
    ValidationError,
)
from data_aggregator_mcp.models import DataResource, FetchResult, FileEntry

DEFAULT_MAX_BYTES = 2_000_000_000  # ~2 GB
DEFAULT_CACHE_DIR = Path.home() / ".cache" / "data-aggregator-mcp"
_SNIFF = 512  # leading bytes kept to tell an HTML page from the declared file
_STREAM_TIMEOUT_S = 300.0  # per-file: a large download must not inherit a short default
_MAX_CONCURRENCY = 4  # bounded parallel downloads per resource

_log = logging.getLogger(__name__)

#: The provenance sidecar's name in the record dir. Reserved in ``_plan_paths``, so a
#: manifest entry of the same name cannot be downloaded to it and then overwritten.
_SIDECAR = ".dataresource.json"

#: Bytes one path component may hold. ext4, XFS and Btrfs count 255 bytes; APFS and NTFS
#: count 255 characters / UTF-16 units, so bytes is the bound that holds on all of them.
_NAME_MAX = 255

# Declared mimes whose body must NOT be HTML (the classic "paywall/login page
# served in place of the file" failure for unverified downloads).
_BINARY_MIMES = ("application/pdf", "application/xml", "text/xml")


def _media_type(mime: str | None) -> str:
    """``mime`` without its parameters, lower-cased: a media type is case-insensitive and
    ``application/pdf; charset=binary`` is ``application/pdf`` (RFC 2045 5.1). data.gov
    passes a publisher's ``mediaType`` through as written."""
    return (mime or "").partition(";")[0].strip().lower()


def _looks_like_html(head: bytes) -> bool:
    """``head`` is the body's first ``_SNIFF`` bytes (fewer if the body is shorter)."""
    sniff = head.removeprefix(b"\xef\xbb\xbf").lstrip().lower()
    return sniff.startswith((b"<!doctype html", b"<html"))


def _target_dir(resource: DataResource, dest: str | None) -> Path:
    if dest and "\x00" in dest:
        # No path can hold one, and the first mkdir would raise a bare ValueError
        # ("embedded null character in path") naming neither the argument nor the call.
        raise ValidationError(
            f"dest {dest!r} holds a NUL byte, which no path can; nothing was fetched"
        )
    # "~" is the home directory, as a shell would read it (os.path's expanduser leaves an
    # unknown "~user" as written, where Path.expanduser raises a bare RuntimeError).
    base = Path(os.path.expanduser(dest)) if dest else DEFAULT_CACHE_DIR
    # One directory per record id, and never one directory for two ids: "<source>:<id>"
    # is <source>/<id>, the id's own "/" kept as directories (a DOI's prefix); everything
    # else that could merge two ids or climb out is escaped, so "a:b" is not "a/b" and
    # "x..y" is not "x_y". An id with no source prefix is one component.
    source, sep, native = resource.id.partition(":")
    parts = [source, *native.split("/")] if sep else [resource.id]
    return base.joinpath(*map(_id_component, parts))


def _id_component(s: str) -> str:
    """``s`` as a single path component, reversibly: ``%`` is escaped first, so every
    escape decodes back to the one character it stood for. ``.``, ``..`` and the empty
    component (which a path drops or reads as a climb) get forms no other string has."""
    for ch in "%/\\:":
        s = s.replace(ch, f"%{ord(ch):02X}")
    if s in ("", ".", ".."):
        # No escape of a non-empty string is a bare "%" (each "%" is followed by hex).
        return s.replace(".", "%2E") or "%"
    return s


def _fs_cut(s: str, room: int) -> str:
    """The longest prefix of ``s`` that fits in ``room`` path bytes, never splitting a
    character."""
    used = 0
    for i, ch in enumerate(s):
        used += len(os.fsencode(ch))
        if used > room:
            return s[:i]
    return s


def _relative_path(name: str) -> PurePosixPath | None:
    """The file's path relative to the record dir, with every component that could
    climb out of it (``..``, ``.``, empty / absolute roots, backslash separators)
    dropped. None when nothing usable is left.

    Keeping the directories is the point: the name used to be cut to its basename, so
    ``cola/train.parquet`` and ``sst2/train.parquet`` wrote ONE file (the survivor
    picked by completion order). ``name`` is uploader-controlled, hence the scrub.

    A name holding a NUL byte is unusable as a whole: no path can hold one, and it used
    to reach ``os.replace`` as a bare ``ValueError`` that cancelled every other file."""
    if "\x00" in name:
        return None
    parts: list[str] = []
    for part in name.replace("\\", "/").split("/"):
        # "C:" names a drive on Windows, and joining a path that names one discards the
        # record dir ("C:evil.dll" is drive-relative). Python 3.11 re-parses every
        # component of a joined path, so a drive past the first ("sub/C:x") escapes too:
        # it is dropped from each component, as often as it repeats.
        while (split := ntpath.splitdrive(part))[0]:
            part = split[1]
        if part not in ("", ".", ".."):
            parts.append(part)
    return PurePosixPath(*parts) if parts else None


def _makedirs(path: Path) -> None:
    """``path.mkdir(parents=True, exist_ok=True)`` without the recursion: ``Path.mkdir``
    and ``os.makedirs`` create each missing parent by calling themselves, one frame per
    directory, so a file name 1,000 directories deep raised a bare RecursionError."""
    missing: list[Path] = []
    for p in (path, *path.parents):
        if p.is_dir():
            break
        missing.append(p)
    for d in reversed(missing):
        d.mkdir(exist_ok=True)


def _renamed(name: str, basis: str | None, n: int) -> str:
    """``name`` with ``~<hash8>`` before its suffix. The hash of ``basis|n`` keeps the
    choice stable across runs, so a resumed fetch finds the file it wrote before.

    The stem is cut so the result fits in ``_NAME_MAX`` bytes, never splitting a
    character; a suffix too long to keep beside the tag is cut along with the stem."""
    data = f"{basis}|{n}".encode()
    # usedforsecurity only declares intent (it matters on FIPS builds), not the digest.
    digest = hashlib.sha1(data, usedforsecurity=False)  # pragma: no mutate
    tag = f"~{digest.hexdigest()[:8]}"
    p = PurePosixPath(name)
    stem, suffix = p.stem, p.suffix
    if len(os.fsencode(suffix)) > _NAME_MAX // 2:
        stem, suffix = name, ""
    room = _NAME_MAX - len(tag) - len(os.fsencode(suffix))
    return f"{_fs_cut(stem, room)}{tag}{suffix}"


def _plan_paths(
    selected: list[FileEntry], taken: _Taken | None = None
) -> list[PurePosixPath | None]:
    """One distinct on-disk relative path per selected file, in manifest order.

    Two entries can still map to the same path — cellxgene names files by dataset
    title, so two datasets titled "Lung" are both ``Lung.h5ad``. The first keeps its
    name; a later collision gets ``<stem>~<hash8><suffix>``, the hash taken from its
    url so the choice is stable across runs (resume keeps working). A directory that
    would sit where a file is already planned is renamed the same way, the hash taken
    from the directory's path so its files stay together. Compared case-insensitively:
    the cache may live on a case-insensitive filesystem.

    A component over ``_NAME_MAX`` bytes is shortened the same way (n=0), since no
    filesystem would create it; and the sidecar's name at the top is taken before any
    file is placed, so the sidecar never overwrites a file of the deposit's.

    ``taken`` (a fresh ``_Taken`` when omitted) is filled with the plan, for the caller
    to place extracted members around."""
    if taken is None:
        taken = _Taken()
    next_n: dict[_Memo, int] = {}
    planned: list[PurePosixPath | None] = []
    for f in selected:
        rel = _relative_path(f.name)
        if rel is None:
            planned.append(None)
            continue
        planned.append(_place(rel, f.url, taken, next_n, claim=True))
    return planned


#: (parent components as placed, component, rename basis, is the leaf) — see ``_place``.
_Memo = tuple[tuple[str, ...], str, str | None, bool]


@dataclass
class _Taken:
    """The record dir's planned files (the sidecar's name among them) and the
    directories above them, lower-cased: the cache may be on a case-insensitive
    filesystem."""

    files: set[str] = field(default_factory=set)
    dirs: set[str] = field(default_factory=set)

    def __post_init__(self) -> None:
        self.files.add(_SIDECAR.lower())

    def add(self, path: PurePosixPath) -> None:
        self.files.add(path.as_posix().lower())
        for a in path.parents:
            self.dirs.add(a.as_posix().lower())


def _place(
    rel: PurePosixPath,
    leaf_basis: str | None,
    taken: _Taken,
    next_n: dict[_Memo, int],
    *,
    claim: bool,
) -> PurePosixPath:
    """``rel`` with each component that clashes with ``taken`` renamed (``_renamed``);
    with ``claim``, the result is added to ``taken``.

    Placed one component at a time, root first: a directory component must not be a taken
    file, and the file must be neither a taken file nor a taken directory. A clash is
    cleared by renaming the component that clashes; renaming only the file never clears a
    clash on a directory above it (that looped forever).

    ``next_n`` remembers, per (parent, component, basis), an ``n`` below which every
    name is taken; ``taken`` only grows, so starting there picks the same name as
    starting from 0, without re-deriving the names of every earlier repeat of the same
    entry (k identical entries cost k*(k-1)/2 renames). A claimed file takes its own
    name too, so a repeat starts past it; a directory does not (its siblings share it)."""
    parts: list[str] = []
    leaf = len(rel.parts) - 1
    for i, part in enumerate(rel.parts):
        basis = leaf_basis if i == leaf else "/".join(rel.parts[: i + 1])
        memo = (tuple(parts), part, basis, i == leaf)
        n = next_n.get(memo, 0)
        name = part
        if n or len(os.fsencode(part)) > _NAME_MAX:
            name = _renamed(part, basis, n)
        while (key := "/".join([*parts, name]).lower()) in taken.files or (
            i == leaf and key in taken.dirs
        ):
            n += 1
            name = _renamed(part, basis, n)
        next_n[memo] = n + (claim and i == leaf)
        parts.append(name)
    placed = PurePosixPath(*parts)
    if claim:
        taken.add(placed)
    return placed


def _split_checksum(checksum: str) -> tuple[str, str]:
    """``"MD5:ABC…"`` → ``("md5", "abc…")``. Upstreams disagree on case for both the
    algorithm label and the hex digest (DataONE publishes ``MD5`` and upper-case hex);
    a hex digest is case-insensitive, so the comparison must be too."""
    # "<algo>:<hex>" holds one ":", so rpartition would split it the same way.
    algo, _, digest = checksum.partition(":")  # pragma: no mutate
    return algo.strip().lower(), digest.strip().lower()


def _hasher(checksum: str | None):
    """A fresh hasher for ``checksum``'s algorithm, or None when we cannot compute it.

    ``shake_128`` / ``shake_256`` are available but have no fixed digest: their
    ``hexdigest()`` needs a length and raised a bare ``TypeError`` after the download.
    They are reported unverifiable like any algorithm hashlib lacks."""
    if not checksum or ":" not in checksum:
        return None
    algo, _ = _split_checksum(checksum)
    for name in (algo, algo.replace("-", "")):
        if name in hashlib.algorithms_available:
            h = hashlib.new(name)
            return h if h.digest_size else None
    return None


def _already_complete(out: Path, f: FileEntry) -> bool:
    """True iff the on-disk file can be *verified* complete: checksum match when
    a checksum is declared, else size match when ``f.size`` is known. With
    neither signal we cannot verify → re-download (safe default)."""
    if not out.exists():
        return False
    if f.checksum and ":" in f.checksum:
        h = _hasher(f.checksum)
        if h is None:
            return False
        with out.open("rb") as fh:
            digest = hashlib.file_digest(fh, lambda: h).hexdigest()
        return digest == _split_checksum(f.checksum)[1]
    if f.size is not None:
        return out.stat().st_size == f.size
    return False


@dataclass
class _Budget:
    """Shared byte budget across (eventually concurrent) downloads. ``debit``
    is serialized by a lock so the running total can't race; over-budget raises
    ``FetchTooLargeError`` unless ``force``."""

    remaining: int
    force: bool
    cap: int  # original max_bytes (used as the per-archive extraction ceiling)
    lock: asyncio.Lock = field(default_factory=asyncio.Lock)
    #: One extraction at a time, force or not: each claims its members' names in the
    #: fetch's ``_Taken`` from a worker thread, and moves them in beside the others'.
    extracting: asyncio.Lock = field(default_factory=asyncio.Lock)

    async def debit(self, n: int, name: str) -> None:
        async with self.lock:
            if not self.force and n > self.remaining:
                raise FetchTooLargeError(f"stream exceeded max_bytes while fetching {name}")
            self.remaining -= n

    async def headroom(self) -> int:
        """Return remaining bytes under the lock (snapshot for extraction ceiling)."""
        async with self.lock:
            return self.remaining

    async def spend_extracting(self, extract: Callable[[int], tuple[list[str], int]]) -> list[str]:
        """Run ``extract(ceiling)`` in a worker thread and charge the bytes it reports.

        Without force the ceiling is the headroom, and it must still be the headroom when
        the bytes are charged: the lock is held from the read to the charge, so a sibling
        download's next chunk waits for the extraction instead of spending the same bytes
        (on the event loop, the extraction froze siblings the same way). With force the
        ceiling is ``cap`` and no debit is refused, so siblings need not wait.

        Extractions take turns either way (``extracting``): the budget lock had been the
        only thing keeping them apart, so with force two archives moved their members
        into the record dir at once, each over the other's same-named ones."""
        held = contextlib.nullcontext() if self.force else self.lock
        async with self.extracting, held:
            ceiling = self.cap if self.force else self.remaining
            paths, n = await asyncio.to_thread(extract, ceiling)
            # Without force, extract is capped at self.remaining: this cannot go below 0.
            self.remaining -= n
            return paths


@dataclass
class _Outcome:
    name: str
    path: str | None = None  # on-disk path (downloaded or resumed)
    extracted: list[str] = field(default_factory=list)
    bytes: int = 0
    state: str = "downloaded"  # downloaded | resumed | skipped
    #: The record declared a checksum whose algorithm we cannot compute, so nothing was
    #: verified. Distinct from "no checksum declared", which is not tracked.
    checksum_unverifiable: bool = False


def _extract_beside(
    out: Path, target: Path, basis: str, taken: _Taken, max_bytes: int
) -> tuple[list[str], int]:
    """Extract ``out`` into ``target`` without replacing a file of the record's own.

    The members are unpacked into a fresh directory inside ``target`` (same filesystem,
    so the moves are atomic renames) and then moved beside the downloads, each placed by
    ``_place`` around ``taken``, the fetch's plan and every member placed before it: a
    member named like a planned download (the archive itself, a sibling README) or like
    an earlier member of this or an earlier archive, up to case (``File.txt`` then
    ``file.txt``, one file on a case-insensitive filesystem), is renamed, as a colliding
    download is, instead of replacing it. Each placement is claimed in ``taken``, which
    is safe from a worker thread because a fetch's archives extract one at a time, in
    manifest order (``_extract``), so a member's name never depends on which download
    finished first. The temporary directory goes, however this ends.

    Runs in a worker thread (see ``_extract``). Returns the members' paths and bytes."""
    staging = Path(tempfile.mkdtemp(prefix=".extract-", dir=target))
    try:
        members = archive.extract_archive(out, staging, max_bytes=max_bytes)
        root, home = staging.resolve(), target.resolve()
        next_n: dict[_Memo, int] = {}
        placed: list[str] = []
        total = 0
        for m in members:
            rel = PurePosixPath(m.relative_to(root).as_posix())
            final = home / _place(rel, f"{basis}!{rel.as_posix()}", taken, next_n, claim=True)
            total += m.stat().st_size
            _makedirs(final.parent)
            os.replace(m, final)
            placed.append(str(final))
        return placed, total
    finally:
        shutil.rmtree(staging, ignore_errors=True)


async def _extract(
    out: Path,
    target: Path,
    f: FileEntry,
    taken: _Taken,
    budget: _Budget,
    after: asyncio.Event | None,
) -> list[str]:
    """Extract the verified archive ``out`` into ``target``; return the written paths.

    The download limit and the zip-bomb guard share the budget: the extraction ceiling is
    the REMAINING headroom, so download + extraction together cannot exceed max_bytes.
    With force the ceiling is max_bytes itself: force lifts the download limit, not the
    per-archive zip-bomb guard. The actual extracted bytes are charged afterward so later
    archives in the same fetch share the ceiling (``_Budget.spend_extracting``).

    The unpacking runs in a worker thread: on the event loop it stalled every other tool
    call until the archive was written.

    ``after`` is set once the archive before this one in the manifest has been extracted
    (None for the first): the members claim names in ``taken`` in manifest order, so two
    archives shipping a ``LICENSE`` name theirs the same way whichever downloads first."""

    def extract(ceiling: int) -> tuple[list[str], int]:
        return _extract_beside(out, target, str(f.url), taken, ceiling)

    if after is not None:
        await after.wait()
    return await budget.spend_extracting(extract)


def _extracts(rel: PurePosixPath | None) -> bool:
    """Whether a file planned at ``rel`` is extracted once it is on disk, in a fetch that
    extracts (a file with no url is skipped before that)."""
    return rel is not None and archive.is_archive(rel.name)


async def _download_one(
    client: httpx.AsyncClient,
    f: FileEntry,
    target: Path,
    rel: PurePosixPath | None,
    *,
    verified: bool,
    budget: _Budget,
    force: bool,
) -> _Outcome:
    """Download a single file into ``target``, verifying checksum / sniffing for
    HTML decoys and cleaning up its partial on failure. Returns an ``_Outcome``
    describing what happened; ``fetch_files`` extracts an archive afterwards.

    ``verified`` is ``fetch_files``' verdict that the copy on disk is complete (see
    ``_already_complete``)."""
    if not f.url:
        return _Outcome(f.name, state="skipped")
    # Fix 3: reject non-http/https schemes before any I/O (poisoned metadata guard).
    _scheme = egress.split_url(f.url, what=f"fetch {f.name}").scheme.lower()
    if _scheme not in ("http", "https"):
        raise UpstreamUnavailableError(
            f"fetch {f.name}: URL scheme {_scheme!r} is not allowed "
            f"(only http/https); refusing to fetch {f.url}"
        )
    # The scheme says how, not where. f.url is uploader-controlled on every source that
    # accepts uploads, so a record can point it into private address space.
    await egress.assert_public_url(f.url, what=f"fetch {f.name}")
    # ``rel`` is the scrubbed, collision-free relative path from _plan_paths (f.name is
    # uploader-controlled); None = nothing usable survived the scrub.
    if rel is None:
        return _Outcome(f.name, state="skipped")
    out = target / rel
    _makedirs(out.parent)
    if verified:
        return _Outcome(f.name, path=str(out), state="resumed")
    h = _hasher(f.checksum)
    # A declared checksum we cannot compute is NOT the same as no checksum, and the two
    # completed identically before this — so a caller could not tell an honoured integrity
    # claim from a silently ignored one. Reported on the result rather than raised: the
    # algorithm is upstream's choice (dataone, dryad and zenodo all pass it through), so
    # DANDI's `dandi-etag` and friends would otherwise turn working fetches into errors.
    checksum_unverifiable = bool(f.checksum) and h is None
    if checksum_unverifiable:
        _log.warning(
            "fetch %s: record declares checksum %r but its algorithm is not available; "
            "downloading WITHOUT verification",
            f.name,
            f.checksum,
        )
    written = 0
    head = b""
    # The body streams into a temp file beside ``out`` and replaces it only once
    # verified: writing over ``out`` truncated a good copy on open, and the cleanup
    # below then unlinked it, so a failed re-fetch destroyed a file it had not written.
    # Same directory, because os.replace is atomic only within one filesystem; a short
    # name, because one built from ``out``'s could pass the name-length limit.
    fd, part_name = tempfile.mkstemp(prefix=".fetch-", suffix=".part", dir=out.parent)
    os.close(fd)
    part = Path(part_name)
    # Concurrency: a sibling task's failure cancels this one mid-stream
    # (CancelledError). ANY escape before the replace must remove our partial; the
    # broad ``except BaseException`` covers cancellation, which the typed handlers
    # below do not.
    try:
        try:
            # httpx upper-cases the method, so "get" would send the same request. The
            # timeout is pinned by test_a_download_gets_its_own_timeout_not_the_clients.
            # pragma: no mutate start
            async with client.stream("GET", f.url, timeout=_STREAM_TIMEOUT_S) as resp:
                # pragma: no mutate end
                resp.raise_for_status()
                with part.open("wb") as fh:
                    async for chunk in resp.aiter_bytes():
                        await budget.debit(len(chunk), f.name)
                        written += len(chunk)
                        head = (head + chunk[:_SNIFF])[:_SNIFF]
                        if h is not None:
                            h.update(chunk)
                        fh.write(chunk)
        except httpx.HTTPStatusError as exc:
            sc = exc.response.status_code
            if sc == 404:
                raise NotFoundError(f"fetch {f.name} → HTTP 404 ({f.url})") from exc
            raise UpstreamUnavailableError(
                f"fetch {f.name} → HTTP {sc} ({f.url})", down=sc == 429 or sc >= 500
            ) from exc
        except (httpx.TimeoutException, httpx.TransportError) as exc:
            raise UpstreamUnavailableError(
                f"fetch {f.name} transport failure: {exc!r}", down=True
            ) from exc
        except httpx.RequestError as exc:
            # The rest of RequestError: a body that is not the Content-Encoding it
            # declares (DecodingError), a redirect loop (TooManyRedirects). The host
            # answered, so it is not down; the answer was unusable.
            raise UpstreamUnavailableError(
                f"fetch {f.name} → unusable response ({f.url}): {exc!r}"
            ) from exc
        if h is not None and f.checksum:
            expected = _split_checksum(f.checksum)[1]
            if h.hexdigest() != expected:
                raise UpstreamUnavailableError(f"checksum mismatch for {f.name}")
        if h is None and _media_type(f.mime) in _BINARY_MIMES and _looks_like_html(head):
            raise UpstreamUnavailableError(
                f"fetch {f.name}: body is HTML, not the declared {f.mime} "
                "(the URL likely served a login/paywall/error page)"
            )
        os.replace(part, out)
    except BaseException:
        # ``part`` always exists here (the replace is the try's last step), so
        # missing_ok only keeps an outside deletion from masking the real error.
        part.unlink(missing_ok=True)  # pragma: no mutate
        raise
    # From here ``out`` is a verified download, so a failed extraction leaves it in place.
    return _Outcome(
        f.name,
        path=str(out),
        bytes=written,
        checksum_unverifiable=checksum_unverifiable,
    )


async def fetch_files(
    client: httpx.AsyncClient,
    resource: DataResource,
    *,
    dest: str | None = None,
    files: str | None = None,
    max_bytes: int = DEFAULT_MAX_BYTES,
    force: bool = False,
    extract: bool = False,
    on_progress: Callable[[int, int, str], Awaitable[None]] | None = None,
) -> FetchResult:
    """Download ``resource`` files to disk. ``files`` is an optional glob over
    file names. Fails loud over ``max_bytes`` unless ``force``. Verifies
    checksums when present; writes a ``.dataresource.json`` provenance sidecar.

    ``on_progress`` (optional) is awaited once per file as it reaches a terminal
    state, with ``(completed_count, total_count, last_name)`` where ``total`` is
    ``len(selected)`` and ``completed_count`` runs 1..total. Completion order
    under concurrency is nondeterministic, so the count is monotonic but file
    names arrive in finish order. None → no callback. ``on_progress`` is part of
    the fetch's own success path: if it raises, that raises (callers wanting
    fail-soft telemetry must swallow inside their callback).
    """
    target = _target_dir(resource, dest)

    # A fetch that writes nothing is a failure, never an empty success: a restricted /
    # embargoed / metadata-only record, a glob that matches nothing and a manifest of
    # unfetchable entries all used to return ``paths=[]`` with no error.
    if not resource.files:
        raise NotFoundError(
            f"{resource.id} lists no downloadable files (restricted, embargoed, or "
            "metadata-only record); nothing was fetched"
        )
    selected = resource.files
    if files:
        selected = [f for f in resource.files if fnmatch.fnmatch(f.name, files)]
        if not selected:
            names = [f.name for f in resource.files]
            shown = ", ".join(names[:20]) + (" ..." if len(names) > 20 else "")
            raise ValidationError(
                f"files={files!r} matched none of the {len(names)} file(s) in "
                f"{resource.id}: {shown}"
            )
    taken = _Taken()
    planned = _plan_paths(selected, taken)
    # _plan_paths returns one entry per selected file, so strict= cannot change behaviour.
    pairs = list(zip(selected, planned, strict=True))  # pragma: no mutate
    target.mkdir(parents=True, exist_ok=True)
    sem = asyncio.Semaphore(_MAX_CONCURRENCY)

    async def _verified(
        f: FileEntry, rel: PurePosixPath | None
    ) -> tuple[FileEntry, PurePosixPath | None, bool]:
        """``f``, its planned path, and whether the copy on disk is already complete.
        Hashing a multi-GB file is slow blocking I/O, so it runs in a worker thread,
        never on the event loop."""
        if force or not f.url or rel is None:
            return f, rel, False
        async with sem:
            return f, rel, await asyncio.to_thread(_already_complete, target / rel, f)

    # Decided once, before the size pre-check: a file already verified on disk is not
    # downloaded again, so it costs nothing against max_bytes (as in ``_Budget``).
    checked = await asyncio.gather(*(_verified(f, rel) for f, rel in pairs))
    declared_total = sum(f.size or 0 for f, _, done in checked if not done)
    if declared_total > max_bytes and not force:
        raise FetchTooLargeError(
            f"selected files total {declared_total} bytes exceed max_bytes={max_bytes}; "
            "pass force=true to override"
        )

    budget = _Budget(remaining=max_bytes, force=force, cap=max_bytes)

    # Download up to _MAX_CONCURRENCY files at once. The first failure
    # propagates = fail-loud; the remaining in-flight tasks are cancelled and
    # each cleans its own partial (see _download_one's BaseException handler).
    # We must AWAIT that cancellation cleanup before re-raising: bare
    # asyncio.gather propagates the first error while sibling cleanup is still
    # pending, leaking 0-byte/partial files. So on any failure we cancel every
    # task and await them all (suppressing their CancelledError) first.

    total = len(selected)
    progress_lock = asyncio.Lock()
    done = 0

    async def _guarded(
        f: FileEntry,
        rel: PurePosixPath | None,
        ok: bool,
        turn: tuple[asyncio.Event | None, asyncio.Event] | None,
    ) -> _Outcome:
        nonlocal done
        async with sem:
            outcome = await _download_one(
                client, f, target, rel, verified=ok, budget=budget, force=force
            )
        # A resumed archive is extracted too: a verified archive on disk says the
        # DOWNLOAD finished, not the extraction (it may have been fetched without
        # extract, or its extraction failed or was killed). Redoing a finished one claims
        # the same names in the same order, so it overwrites its own members. Outside the
        # semaphore: the wait for the earlier archives must not hold a download's slot.
        if turn is not None:
            after, mine = turn
            if outcome.path is not None:
                outcome.extracted = await _extract(
                    Path(outcome.path), target, f, taken, budget, after
                )
            # Not on a failure: then every task is cancelled, the waiters too.
            mine.set()
        if on_progress is not None:
            # Serialize the counter bump AND the emit so callbacks fire in
            # counter order — otherwise a slow callback for file N can be
            # overtaken by N+1 and the client sees ``done`` go backwards.
            async with progress_lock:
                done += 1
                await on_progress(done, total, outcome.name)
        return outcome

    # Archives extract in manifest order, each after the one before it (see _extract).
    # Without extract nothing is extracted, so no file is asked whether it would be.
    turns: list[tuple[asyncio.Event | None, asyncio.Event] | None] = [None] * len(checked)
    last: asyncio.Event | None = None
    for i, (_f, rel, _ok) in enumerate(checked if extract else ()):
        if _extracts(rel):
            mine = asyncio.Event()
            turns[i] = (last, mine)
            last = mine
    tasks = [
        asyncio.create_task(_guarded(f, rel, ok, turn))
        for (f, rel, ok), turn in zip(checked, turns, strict=True)
    ]
    try:
        outcomes: list[_Outcome] = list(await asyncio.gather(*tasks))
    except BaseException:
        for t in tasks:
            t.cancel()
        # Drain so every task's partial-cleanup finishes before we propagate.
        await asyncio.gather(*tasks, return_exceptions=True)
        raise

    paths: list[str] = []
    skipped: list[str] = []
    resumed: list[str] = []
    unverified: list[str] = []
    written_total = 0
    for o in outcomes:
        # A skipped outcome is the only one without a path; downloaded and resumed
        # outcomes always carry theirs.
        if o.path is None:
            skipped.append(o.name)
            continue
        if o.state == "resumed":
            resumed.append(o.name)
        if o.checksum_unverifiable:
            unverified.append(o.name)
        paths.append(o.path)
        paths.extend(o.extracted)
        written_total += o.bytes

    if not paths:
        raise NotFoundError(
            f"{resource.id}: none of the {len(selected)} selected file(s) could be fetched "
            f"(no download URL or no usable file name): {', '.join(sorted(skipped)[:20])}"
        )

    # Sort for order-stability: completion order under gather is nondeterministic.
    paths.sort()
    skipped.sort()
    resumed.sort()
    unverified.sort()

    # JSON is UTF-8 (RFC 8259); the locale's encoding failed on a non-ASCII title under
    # an ASCII locale or a Windows code page, after every file had downloaded.
    (target / _SIDECAR).write_text(resource.model_dump_json(indent=2), encoding="utf-8")
    return FetchResult(
        paths=paths,
        bytes=written_total,
        skipped=skipped,
        resumed=resumed,
        unverified=unverified,
    )
