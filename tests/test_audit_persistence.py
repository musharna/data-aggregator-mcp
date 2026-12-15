"""Persistence audit: what one run (or one version) writes and another reads.

Covers the fetch cache directory (downloads, extracted archive members, the
``.dataresource.json`` provenance sidecar) across a first run and a resumed one, the
pagination cursor as a serialized format a later call reads back, and the shipped
``SKILL.md`` files as written to disk by a checkout.

Each ``xfail(strict=True)`` test reproduces a bug that is still present; it turns into an
XPASS (a failure under strict) the day the bug is fixed, so the marker must then go.
Every test also asserts the legitimate path, so a test cannot pass by everything failing.
No test touches the network: downloads are served by ``httpx.MockTransport``.
"""

from __future__ import annotations

import hashlib
import io
import json
import zipfile
from pathlib import Path

import httpx
import pytest

from data_aggregator_mcp import archive, skills
from data_aggregator_mcp import fetch as fetch_mod
from data_aggregator_mcp.errors import FetchTooLargeError, ValidationError
from data_aggregator_mcp.models import (
    Creator,
    DataResource,
    FileEntry,
    Link,
    SearchResult,
    Taxon,
)
from tests.test__cursor_answers import _continue, _genuine


def _md5(data: bytes) -> str:
    return "md5:" + hashlib.md5(data).hexdigest()  # noqa: S324 - a checksum label, not security


def _zip(members: dict[str, bytes]) -> bytes:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        for name, data in members.items():
            zf.writestr(name, data)
    return buf.getvalue()


def _serving(bodies: dict[str, bytes], seen: list[str]) -> httpx.AsyncClient:
    """A client whose every request is answered from ``bodies`` by URL and logged."""

    def handler(request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        seen.append(url)
        return httpx.Response(200, content=bodies[url])

    return httpx.AsyncClient(transport=httpx.MockTransport(handler))


def _entry(name: str, body: bytes) -> FileEntry:
    return FileEntry(name=name, size=len(body), url=f"https://h/{name}", checksum=_md5(body))


# --- fetch: an extracted archive and the downloads beside it ---------------------------


@pytest.mark.xfail(
    strict=True,
    reason="fetch extract=True overwrites a verified sibling download with a same-named "
    "archive member, so a resumed fetch re-downloads that file on every run",
)
async def test_an_extracted_member_does_not_replace_a_verified_sibling_download(
    tmp_path: Path, monkeypatch
) -> None:
    """A Zenodo deposit routinely ships ``README.md`` beside ``code.zip`` whose root also
    holds a ``README.md``. Extraction writes members straight into the record directory
    (``archive.extract_archive(out, target, ...)``), the same directory the downloads go
    to, so the archive's README replaces the record's verified one. The file the record
    describes, by name and checksum, is then not on disk; the next fetch finds it fails its
    checksum, downloads it again, re-extracts the resumed archive over it, and so on: the
    resume never settles. ``paths`` also lists the one file twice."""
    # One download at a time, in manifest order: README.md is written, then code.zip is
    # downloaded and extracted. (Under the default concurrency the order is a race.)
    monkeypatch.setattr(fetch_mod, "_MAX_CONCURRENCY", 1)
    readme = b"the record's own README\n"
    code = _zip({"README.md": b"the archive's README\n", "src/main.py": b"print(1)\n"})
    record = DataResource(
        id="zenodo:7",
        source="zenodo",
        kind="dataset",
        title="t",
        files=[_entry("README.md", readme), _entry("code.zip", code)],
    )
    bodies = {"https://h/README.md": readme, "https://h/code.zip": code}
    target = tmp_path / "zenodo" / "7"

    seen: list[str] = []
    async with _serving(bodies, seen) as client:
        first = await fetch_mod.fetch_files(client, record, dest=str(tmp_path), extract=True)
    # Positive control: both files were downloaded once and the archive was extracted.
    assert sorted(seen) == ["https://h/README.md", "https://h/code.zip"]
    assert (target / "code.zip").read_bytes() == code
    assert (target / "src" / "main.py").read_bytes() == b"print(1)\n"
    assert str(target / "src" / "main.py") in first.paths

    # The record's README, the bytes its checksum names, must still be what is on disk.
    assert (target / "README.md").read_bytes() == readme
    assert len(first.paths) == len(set(first.paths))

    seen.clear()
    async with _serving(bodies, seen) as client:
        second = await fetch_mod.fetch_files(client, record, dest=str(tmp_path), extract=True)
    assert seen == []  # both files are on disk and verified: nothing to download
    assert second.resumed == ["README.md", "code.zip"]


@pytest.mark.xfail(
    strict=True,
    reason="archive.extract_archive's failure cleanup unlinks a file that existed in dest "
    "before extraction began, whenever the archive has a member of the same name",
)
def test_a_refused_archive_leaves_files_it_did_not_create(tmp_path: Path) -> None:
    """``extract_archive`` promises that "a failed extraction removes every member it
    wrote". It records a member as written once it opens the output path, which truncates
    a file already there. When the archive is then refused (here: over ``max_bytes`` on
    its second member), the cleanup unlinks that pre-existing file. In a fetch, the
    pre-existing file is the record's own verified download of that name: an archive
    refused for size deletes it, and the fetch raises with it gone."""
    dest = tmp_path / "rec"
    dest.mkdir()
    (dest / "notes.txt").write_bytes(b"downloaded before the archive was opened\n")
    (dest / "other.txt").write_bytes(b"not in the archive\n")
    bundle = dest / "bundle.zip"
    bundle.write_bytes(_zip({"notes.txt": b"n", "big.bin": b"b" * 100}))

    with pytest.raises(
        FetchTooLargeError,
        match=r"^\[FetchTooLargeError\] extracted size exceeds max_bytes=50 for bundle\.zip$",
    ):
        archive.extract_archive(bundle, dest, max_bytes=50)
    # Positive control: the refusal cleaned up the member it created and left the
    # unrelated file and the archive alone.
    assert not (dest / "big.bin").exists()
    assert (dest / "other.txt").read_bytes() == b"not in the archive\n"
    assert bundle.exists()

    assert (dest / "notes.txt").read_bytes() == b"downloaded before the archive was opened\n"


# --- fetch: the provenance sidecar ---------------------------------------------------


async def test_the_sidecar_reads_back_as_the_fetched_record_and_tracks_a_refetch(
    tmp_path: Path,
) -> None:
    """``.dataresource.json`` is the on-disk statement of what a directory holds. It is
    read later by another process (an agent, a pipeline, a later version of this server),
    so it must parse back into exactly the record that was fetched, nested models and
    free-form dicts included, and a later fetch of the changed record must replace it,
    not leave the earlier one standing."""
    body = b"a,b\n1,2\n"
    record = DataResource(
        id="zenodo:42",
        source="zenodo",
        kind="dataset",
        title="Größe — résumé \U0001f9ec",
        creators=[Creator(name="Singh, Apoorv")],
        year=2024,
        doi="10.5281/zenodo.42",
        identifiers={"pmid": "123"},
        taxa=[Taxon(taxid=9606, name="Homo sapiens")],
        files=[_entry("d.csv", body)],
        links=[Link(rel="is_version_of", target_id="10.5281/zenodo.41")],
        croissant={"@context": {"cr": "http://mlcommons.org/croissant/"}, "n": [1, 2.5, None]},
        errors={},
        truncated={"links": "first 1 of 2"},
    )
    sidecar = tmp_path / "zenodo" / "42" / ".dataresource.json"

    seen: list[str] = []
    async with _serving({"https://h/d.csv": body}, seen) as client:
        await fetch_mod.fetch_files(client, record, dest=str(tmp_path))
        assert DataResource.model_validate_json(sidecar.read_bytes()) == record
        assert json.loads(sidecar.read_text(encoding="utf-8"))["title"] == record.title

        renamed = record.model_copy(update={"title": "v2"})
        again = await fetch_mod.fetch_files(client, renamed, dest=str(tmp_path))
    assert again.resumed == ["d.csv"] and seen == ["https://h/d.csv"]  # one download only
    reread = DataResource.model_validate_json(sidecar.read_bytes())
    assert reread == renamed
    assert reread != record  # the earlier sidecar did not survive the refetch


@pytest.mark.xfail(
    strict=True,
    reason="fetch writes .dataresource.json over a downloaded file of that name, so the "
    "returned path holds the sidecar and every refetch downloads the file again",
)
async def test_a_record_file_named_like_the_sidecar_is_not_overwritten(tmp_path: Path) -> None:
    """A file's name is uploader-controlled, and a directory fetched with this tool and
    deposited again carries a ``.dataresource.json``. ``_plan_paths`` keeps that name, the
    file is downloaded and verified there, and then ``fetch_files`` writes its sidecar to
    the same path. The caller is handed a path, reported as fetched, whose bytes are the
    sidecar's; the file the record lists is nowhere on disk."""
    body = b'{"deposited": "by the uploader"}\n'
    plain = b"x\n"
    record = DataResource(
        id="zenodo:9",
        source="zenodo",
        kind="dataset",
        title="t",
        files=[_entry(".dataresource.json", body), _entry("plain.txt", plain)],
    )
    target = tmp_path / "zenodo" / "9"
    bodies = {"https://h/.dataresource.json": body, "https://h/plain.txt": plain}

    seen: list[str] = []
    async with _serving(bodies, seen) as client:
        first = await fetch_mod.fetch_files(client, record, dest=str(tmp_path))
    # Positive control: the ordinary file is fetched and resolvable from the result.
    assert (target / "plain.txt").read_bytes() == plain
    assert str(target / "plain.txt") in first.paths
    assert len(first.paths) == 2

    # Every path the result names must hold the bytes of the file the record lists.
    held = {Path(p).name: Path(p).read_bytes() for p in first.paths}
    assert sorted(held.values()) == sorted([body, plain])

    seen.clear()
    async with _serving(bodies, seen) as client:
        second = await fetch_mod.fetch_files(client, record, dest=str(tmp_path))
    assert seen == []
    assert second.resumed == [".dataresource.json", "plain.txt"]


# --- the pagination cursor: a serialized state read back by a later call ---------------


@pytest.mark.xfail(
    strict=True,
    reason="_cursor.decode accepts 'variants': null, which no search mints; search_page "
    "then raises a bare TypeError from _multi_query_page instead of a ValidationError",
)
async def test_a_cursor_with_null_variants_is_refused_as_corrupt(monkeypatch) -> None:
    """``decode`` "refuses every state a search could not have minted, field by field,
    before the router reads it". It lets ``variants`` be null (the check is
    ``variants is not None and ...``), but the router branches on the key being present,
    not on its value, and hands None to ``_multi_query_page``, which takes ``len`` of it.
    The existing type sweep missed this because it only rewrites keys a genuine cursor
    has: a single-query cursor has no ``variants``, and on a multi-query one the
    ``raw_variants`` length check refuses the change first."""
    state, ups = await _genuine(monkeypatch, multi_query=False)
    # Positive controls: the genuine cursor continues, and so does the legacy multi-query
    # shape (no raw_variants) whose branch the null value takes.
    assert isinstance(await _continue(state), SearchResult)
    legacy_multi = {k: v for k, v in state.items() if k != "eq"} | {"variants": [state["q"]]}
    assert isinstance(await _continue(legacy_multi), SearchResult)

    for up in ups:
        up.calls.clear()
    with pytest.raises(
        ValidationError, match=r"^\[ValidationError\] invalid or corrupt cursor: 'variants' "
    ):
        await _continue({**state, "variants": None})
    assert [up.calls for up in ups] == [[], []]  # refused before any upstream request


# --- shipped skills: SKILL.md as a checkout writes it ----------------------------------


_SKILL_MD = (
    "---\n"
    "name: find-data\n"
    "description: Find research datasets across archives\n"
    "---\n"
    "\n"
    "# Find data\n"
)


@pytest.mark.xfail(
    strict=True,
    reason="skills._parse_frontmatter refuses a SKILL.md with CRLF line endings, so a "
    "Windows checkout (core.autocrlf=true) cannot import the server",
)
def test_a_skill_md_with_crlf_line_endings_loads_like_the_lf_one(tmp_path: Path) -> None:
    """Git for Windows checks text out with CRLF by default (``core.autocrlf=true``) and
    the repository has no ``.gitattributes`` pinning ``eol=lf``. ``server`` builds its
    ``SkillSet`` from ``skill_files/`` at import, and ``_parse_frontmatter`` looks for
    ``"---\\n"`` and ``"\\n---\\n"`` literally, so an editable install from such a checkout
    raises ``SkillError`` on ``import data_aggregator_mcp.server``. The frontmatter is the
    same YAML either way; the served bytes (and their digest) would be the file's own."""
    lf_root, crlf_root = tmp_path / "lf", tmp_path / "crlf"
    for root, text in ((lf_root, _SKILL_MD), (crlf_root, _SKILL_MD.replace("\n", "\r\n"))):
        (root / "find-data").mkdir(parents=True)
        (root / "find-data" / "SKILL.md").write_bytes(text.encode())

    # Positive control: the LF file loads with exactly its two keys.
    (lf,) = skills.load_skills(lf_root)
    expected = {"name": "find-data", "description": "Find research datasets across archives"}
    assert lf.frontmatter == expected

    (crlf,) = skills.load_skills(crlf_root)
    assert crlf.frontmatter == expected
    assert crlf.files[0].data == _SKILL_MD.replace("\n", "\r\n").encode()
