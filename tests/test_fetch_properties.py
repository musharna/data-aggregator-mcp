"""Property-based tests of ``fetch``'s invariants (hypothesis).

The invariants a caller relies on, stated over generated inputs rather than the handful
of names the example tests pick:

- every file of a record lands at one distinct path inside the record dir, whatever
  its uploader named it, and no planned file sits where a planned directory is;
- every path component fits a filesystem's 255-byte limit, and the plan is the same
  on every run, so a resume finds what the last run wrote;
- a declared checksum verifies the bytes it was computed from, in either case, and
  only those;
- the shared byte budget refuses exactly the debit that would pass it;
- the login-page guard reads a media type however it is cased or parameterised.

``derandomize`` gives the same examples every run, as ``test_fuzz_properties`` does.
"""

from __future__ import annotations

import asyncio
import hashlib
import os
import re
import tempfile
from pathlib import Path, PurePosixPath

import httpx
import pytest
from hypothesis import HealthCheck, example, given, settings
from hypothesis import strategies as st

from data_aggregator_mcp import fetch as fetch_mod
from data_aggregator_mcp.errors import FetchTooLargeError
from data_aggregator_mcp.models import DataResource, FileEntry

_FAST = settings(
    max_examples=200,
    derandomize=True,
    database=None,
    deadline=None,
    suppress_health_check=[HealthCheck.function_scoped_fixture, HealthCheck.too_slow],
)

# Components chosen to collide and to climb: case twins, the sidecar's name, traversal
# parts, a NUL, and names past the 255-byte limit in one- and three-byte characters.
_component = st.one_of(
    st.sampled_from(
        [
            "a",
            "A",
            "a.csv",
            "A.CSV",
            "data",
            ".",
            "..",
            "",
            ".dataresource.json",
            ".DataResource.JSON",
            "x" * 300 + ".h5ad",
            "x" * 300 + ".H5AD",
            "肺" * 100 + ".csv",
            "a\x00b",
            "n." + "e" * 300,
        ]
    ),
    st.text(min_size=1, max_size=12),
)
_name = st.one_of(
    st.lists(_component, min_size=1, max_size=4).flatmap(
        lambda parts: st.sampled_from(["/", "\\"]).map(lambda sep: sep.join(parts))
    ),
    st.text(max_size=40),
)
_manifest = st.lists(_name, min_size=1, max_size=8)


def _entries(names: list[str]) -> list[FileEntry]:
    return [FileEntry(name=n, url=f"https://h/{i}") for i, n in enumerate(names)]


def _fits(part: str) -> bool:
    return len(os.fsencode(part)) <= 255


# --- _relative_path ---------------------------------------------------------------------


@_FAST
@given(_name)
@example("../../etc/passwd")
@example("a\x00b")
def test_a_scrubbed_name_never_climbs_and_scrubbing_it_again_changes_nothing(name: str) -> None:
    rel = fetch_mod._relative_path(name)
    if rel is None:
        return
    assert not rel.is_absolute()
    assert all(part not in ("", ".", "..") and "\\" not in part for part in rel.parts)
    assert "\x00" not in rel.as_posix()
    assert fetch_mod._relative_path(rel.as_posix()) == rel


# --- _renamed ---------------------------------------------------------------------------


@_FAST
@given(_component.filter(bool), st.text(max_size=20), st.integers(min_value=0, max_value=50))
@example("a.~", "", 0)  # a suffix holding the tag's own "~" (#415 review)
@example("~" * 300 + ".~~", "u", 1)
def test_a_renamed_component_fits_keeps_a_short_suffix_and_is_stable(
    part: str, basis: str, n: int
) -> None:
    if "\x00" in part:
        return
    renamed = fetch_mod._renamed(part, basis, n)
    assert _fits(renamed)
    assert renamed == fetch_mod._renamed(part, basis, n)
    p = PurePosixPath(part)
    full_stem, suffix = p.stem, p.suffix
    if len(os.fsencode(suffix)) <= 127:
        assert renamed.endswith(suffix)
    else:
        full_stem, suffix = part, ""
    # The tag is located by position, from the end: the suffix and the stem may hold a
    # "~" of their own, so searching for one finds the wrong place (#415 review).
    tag_start = len(renamed) - len(suffix) - 9
    assert re.fullmatch(r"~[0-9a-f]{8}", renamed[tag_start : tag_start + 9])
    stem = renamed[:tag_start]
    # The stem kept is a prefix of the original: the cut never invents characters...
    assert full_stem.startswith(stem)
    # ...and it is the longest that fits: one more character would pass the limit.
    if stem != full_stem:
        assert len(os.fsencode(renamed + full_stem[len(stem)])) > 255
    # Positive control: a different n is a different name.
    assert fetch_mod._renamed(part, basis, n + 1) != renamed


# --- _plan_paths ------------------------------------------------------------------------


@_FAST
@given(_manifest)
@example([".dataresource.json"])
@example(["a", "a/b", "A/c"])
@example(["x" * 300 + ".h5ad", "x" * 300 + ".H5AD"])
def test_every_planned_path_is_distinct_inside_and_short_enough(names: list[str]) -> None:
    planned = fetch_mod._plan_paths(_entries(names))
    assert len(planned) == len(names)
    kept = []
    for name, rel in zip(names, planned, strict=True):
        # Skipped exactly when the scrub leaves nothing usable.
        assert (rel is None) == (fetch_mod._relative_path(name) is None)
        if rel is None:
            continue
        assert not rel.is_absolute()
        assert all(p not in ("", ".", "..") and _fits(p) for p in rel.parts)
        kept.append(rel.as_posix().lower())
    # Distinct, and none is the sidecar, compared as a case-insensitive filesystem would.
    assert len(set(kept)) == len(kept)
    assert ".dataresource.json" not in kept
    # No planned file sits where another planned path needs a directory.
    dirs = {a.as_posix().lower() for k in kept for a in PurePosixPath(k).parents}
    assert not dirs & set(kept)
    # The same manifest plans the same paths: a resume finds the files it wrote.
    assert fetch_mod._plan_paths(_entries(names)) == planned


@_FAST
@given(st.lists(st.from_regex(r"[a-z]{1,8}(/[a-z]{1,8}){0,2}\.csv", fullmatch=True), max_size=6))
def test_a_manifest_with_no_clash_is_planned_exactly_as_named(names: list[str]) -> None:
    """Positive control for the renames above: a name that fits, is no case twin of an
    earlier one and no file-vs-directory clash keeps its own path."""
    unique: list[str] = []
    for n in names:
        low = n.lower()
        if any(low == u.lower() for u in unique):
            continue
        unique.append(n)
    planned = fetch_mod._plan_paths(_entries(unique))
    assert [p.as_posix() for p in planned if p is not None] == unique


# --- checksums --------------------------------------------------------------------------

_FIXED = sorted(a for a in hashlib.algorithms_guaranteed if not a.startswith("shake_"))


@_FAST
@given(
    st.sampled_from(_FIXED),
    st.binary(max_size=256),
    st.binary(min_size=1, max_size=8),
    st.booleans(),
)
def test_a_declared_checksum_verifies_its_own_bytes_in_either_case_and_no_others(
    algo: str, body: bytes, extra: bytes, upper: bool
) -> None:
    digest = hashlib.new(algo, body).hexdigest()
    checksum = f"{algo.upper()}:{digest.upper()}" if upper else f"{algo}:{digest}"
    with tempfile.TemporaryDirectory() as d:
        out = Path(d) / "f"
        out.write_bytes(body)
        assert fetch_mod._already_complete(out, FileEntry(name="f", checksum=checksum))
        out.write_bytes(body + extra)
        assert not fetch_mod._already_complete(out, FileEntry(name="f", checksum=checksum))


@pytest.mark.parametrize("algo", ["shake_128", "SHAKE_256", "dandi-etag", "nope"])
def test_an_algorithm_without_a_fixed_digest_or_unknown_yields_no_hasher(algo: str) -> None:
    assert fetch_mod._hasher(f"{algo}:00") is None
    # Positive control: a fixed-length algorithm, labelled the way DataONE writes it.
    h = fetch_mod._hasher("SHA-256:00")
    assert h is not None and h.name == "sha256"


# --- the byte budget --------------------------------------------------------------------


@_FAST
@given(st.integers(min_value=0, max_value=1000), st.lists(st.integers(0, 400), max_size=10))
def test_the_budget_refuses_exactly_the_debit_that_would_pass_it(
    cap: int, debits: list[int]
) -> None:
    async def run() -> tuple[int, int | None]:
        budget = fetch_mod._Budget(remaining=cap, force=False, cap=cap)
        taken = 0
        for i, n in enumerate(debits):
            try:
                await budget.debit(n, "f")
            except FetchTooLargeError:
                return taken, i
            taken += n
        return taken, None

    taken, refused_at = asyncio.run(run())
    assert taken <= cap
    if refused_at is None:
        assert sum(debits) <= cap
    else:
        # Every debit before it fit; this one alone would have passed the cap.
        assert taken + debits[refused_at] > cap

    async def forced() -> int:
        budget = fetch_mod._Budget(remaining=cap, force=True, cap=cap)
        for n in debits:
            await budget.debit(n, "f")
        return await budget.headroom()

    # Positive control: force accepts every debit and the headroom still counts them.
    assert asyncio.run(forced()) == cap - sum(debits)


# --- the login-page guard ---------------------------------------------------------------


@_FAST
@given(
    st.sampled_from(fetch_mod._BINARY_MIMES),
    st.sampled_from([str.lower, str.upper, str.title]),
    st.sampled_from(["", "; charset=binary", ";q=1", " ; name=x.pdf"]),
    st.sampled_from(["", " ", "\t"]),
)
def test_a_media_type_reads_the_same_in_any_case_or_with_parameters(
    mime: str, case, params: str, pad: str
) -> None:
    assert fetch_mod._media_type(pad + case(mime) + params + pad) == mime


@_FAST
@given(
    st.sampled_from([b"", b"\xef\xbb\xbf"]),
    st.sampled_from([b"", b" ", b"\r\n\t "]),
    st.sampled_from([b"<!DOCTYPE html>", b"<!doctype HTML>", b"<html>", b"<HTML lang=en>"]),
    st.binary(max_size=64),
)
def test_an_html_page_is_seen_behind_a_bom_and_whitespace(
    bom: bytes, ws: bytes, opening: bytes, rest: bytes
) -> None:
    assert fetch_mod._looks_like_html(bom + ws + opening + rest)
    # Positive control: the file the page stood in for is not mistaken for one.
    assert not fetch_mod._looks_like_html(bom + ws + b"%PDF-1.7" + opening + rest)


# --- end to end -------------------------------------------------------------------------


@settings(_FAST, max_examples=40)
@given(_manifest)
@example(["a", "a/b", ".dataresource.json", "x" * 300 + ".h5ad", "a\x00b"])
def test_every_fetched_file_lands_inside_the_record_dir_with_its_own_bytes(
    names: list[str],
) -> None:
    """Driven through ``fetch_files`` with real files on disk: the plan's invariants hold
    for what is actually written, the sidecar survives, and nothing escapes."""
    bodies = {f"https://h/{i}": f"body-{i}".encode() for i in range(len(names))}

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, content=bodies[str(request.url)])

    usable = [n for n in names if fetch_mod._relative_path(n) is not None]

    async def run(dest: str):
        resource = DataResource(
            id="zenodo:1", source="zenodo", kind="dataset", title="t", files=_entries(names)
        )
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
            return await fetch_mod.fetch_files(client, resource, dest=dest)

    with tempfile.TemporaryDirectory() as d:
        if not usable:
            with pytest.raises(fetch_mod.NotFoundError, match="none of the"):
                asyncio.run(run(d))
            return
        out = asyncio.run(run(d))
        root = (Path(d) / "zenodo" / "1").resolve()
        assert len(out.paths) == len(usable)
        assert len(out.skipped) == len(names) - len(usable)
        landed = {Path(p).read_bytes() for p in out.paths}
        assert landed == {bodies[f"https://h/{i}"] for i, n in enumerate(names) if n in usable}
        assert all(Path(p).resolve().is_relative_to(root) for p in out.paths)
        assert out.bytes == sum(len(b) for b in landed)
        assert (root / ".dataresource.json").read_text("utf-8").lstrip().startswith("{")
        assert not [p for p in Path(d).rglob(".fetch-*")]
