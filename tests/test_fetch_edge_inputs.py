"""Edge inputs that broke a whole fetch, or let a guard through, before the fix.

Each test pins one defect a correctness review of ``fetch.py`` reproduced, and keeps a
positive control in the same test: the legitimate input beside the bad one still
lands, so a fix that refuses everything cannot pass.
"""

from __future__ import annotations

import gzip
import hashlib
import json
import os
import subprocess
import sys
import textwrap
from pathlib import Path

import httpx
import pytest

from data_aggregator_mcp import fetch as fetch_mod
from data_aggregator_mcp.errors import UpstreamUnavailableError
from data_aggregator_mcp.models import DataResource, FileEntry


def _record(*files: FileEntry, title: str = "t") -> DataResource:
    return DataResource(
        id="zenodo:1", source="zenodo", kind="dataset", title=title, files=list(files)
    )


def _entry(name: str, url: str | None = None, **kw) -> FileEntry:
    return FileEntry(name=name, url=url if url is not None else f"https://h/{len(name)}", **kw)


def _serving(bodies: dict[str, bytes]) -> httpx.AsyncClient:
    def handler(request: httpx.Request) -> httpx.Response:
        body = bodies.get(str(request.url))
        return httpx.Response(404) if body is None else httpx.Response(200, content=body)

    return httpx.AsyncClient(transport=httpx.MockTransport(handler))


def _leftovers(root: Path) -> list[str]:
    return sorted(p.name for p in root.rglob("*") if p.name.startswith(".fetch-"))


# --- a file name no filesystem can hold -------------------------------------------------


async def test_a_file_name_holding_a_nul_byte_is_skipped_and_the_rest_still_land(
    tmp_path: Path,
) -> None:
    """``name`` is uploader-controlled. A NUL in it reached ``os.replace`` as a bare
    ``ValueError`` ("embedded null character"), which cancelled every sibling download:
    one bad entry broke the whole fetch."""
    name = "a\x00b.csv"
    bad = _entry(name, "https://h/bad")
    good = _entry("ok.csv", "https://h/ok")
    async with _serving({"https://h/bad": b"bad", "https://h/ok": b"ok"}) as client:
        out = await fetch_mod.fetch_files(client, _record(bad, good), dest=str(tmp_path))
    assert out.skipped == [name]
    assert out.paths == [str(tmp_path / "zenodo" / "1" / "ok.csv")]
    assert Path(out.paths[0]).read_bytes() == b"ok"


def _components_fit(rel: str) -> bool:
    # 255 written out, not read from the module: a bound the test takes from the code
    # under test moves with it.
    return all(len(part.encode()) <= 255 for part in rel.split("/"))


async def test_an_over_long_file_name_is_shortened_to_fit_and_keeps_its_suffix(
    tmp_path: Path,
) -> None:
    """A path component over 255 bytes (cellxgene names a file by its dataset title; a
    title in CJK passes 255 bytes at 86 characters) failed at ``os.replace`` with a bare
    ``OSError`` [Errno 36], again cancelling every sibling download."""
    long_ascii = "x" * 300 + ".h5ad"
    long_cjk = "肺" * 100 + ".h5ad"  # 300 bytes in UTF-8, 100 characters
    long_dir = "d" * 300 + "/inner.csv"
    names = [long_ascii, long_cjk, long_dir, "ok.csv"]
    bodies = {f"https://h/{i}": f"body{i}".encode() for i in range(len(names))}
    # A size lets the second fetch verify the file on disk and resume it.
    entries = [
        _entry(n, f"https://h/{i}", size=len(bodies[f"https://h/{i}"])) for i, n in enumerate(names)
    ]
    async with _serving(bodies) as client:
        out = await fetch_mod.fetch_files(client, _record(*entries), dest=str(tmp_path))
        again = await fetch_mod.fetch_files(client, _record(*entries), dest=str(tmp_path))
    root = tmp_path / "zenodo" / "1"
    rels = [Path(p).relative_to(root).as_posix() for p in out.paths]
    assert len(rels) == 4 and all(_components_fit(r) for r in rels)
    by_body = {Path(p).read_bytes(): Path(p).relative_to(root).as_posix() for p in out.paths}
    assert by_body[b"body0"].endswith(".h5ad") and by_body[b"body0"].startswith("x" * 200)
    assert by_body[b"body1"].endswith(".h5ad") and by_body[b"body1"].startswith("肺" * 60)
    assert by_body[b"body2"].endswith("/inner.csv")
    # Positive control: a name that fits is left exactly as it was.
    assert by_body[b"body3"] == "ok.csv"
    # The shortened name is stable, so the second fetch resumes rather than re-downloads.
    assert again.paths == out.paths and sorted(again.resumed) == sorted(names)


def test_two_over_long_names_sharing_a_prefix_stay_distinct() -> None:
    first = "y" * 400 + "-a.csv"
    second = "y" * 400 + "-b.csv"
    planned = fetch_mod._plan_paths(
        [_entry(first, "https://h/1"), _entry(second, "https://h/2"), _entry("y.csv")]
    )
    shown = [p.as_posix() for p in planned if p is not None]
    assert len(set(shown)) == 3 and all(_components_fit(p) for p in shown)
    assert shown[2] == "y.csv"


# --- a checksum algorithm whose digest has no fixed length --------------------------------


async def test_a_variable_length_digest_is_reported_unverifiable_not_a_crash(
    tmp_path: Path,
) -> None:
    """``shake_128`` / ``shake_256`` are in ``hashlib.algorithms_available``, but their
    ``hexdigest()`` needs a length, so a record declaring one (dataone, dryad and
    dataverse pass the algorithm label through) raised a bare ``TypeError`` after the
    download, and again on every resume."""
    body = b"payload"
    shake = f"shake_128:{hashlib.shake_128(body).hexdigest(16)}"
    sha = f"sha256:{hashlib.sha256(body).hexdigest()}"
    entries = [
        _entry("s.bin", "https://h/s", checksum=shake),
        _entry("v.bin", "https://h/v", checksum=sha),
    ]
    bodies = {"https://h/s": body, "https://h/v": body}
    async with _serving(bodies) as client:
        out = await fetch_mod.fetch_files(client, _record(*entries), dest=str(tmp_path))
        # The resume path read the same hasher: the file is on disk now.
        again = await fetch_mod.fetch_files(client, _record(*entries), dest=str(tmp_path))
    assert out.unverified == ["s.bin"] and len(out.paths) == 2
    assert again.unverified == ["s.bin"]
    # Positive control: the fixed-length digest beside it is still verified and resumed.
    assert again.resumed == ["v.bin"]
    wrong = _entry("w.bin", "https://h/v", checksum="sha256:" + "0" * 64)
    async with _serving(bodies) as client:
        with pytest.raises(UpstreamUnavailableError, match="checksum mismatch for w.bin"):
            await fetch_mod.fetch_files(client, _record(wrong), dest=str(tmp_path))


# --- the provenance sidecar ---------------------------------------------------------------


async def test_a_file_named_like_the_sidecar_is_not_overwritten_by_it(tmp_path: Path) -> None:
    """A manifest entry named ``.dataresource.json`` was downloaded to the very path the
    sidecar is written to after it, so the caller got the sidecar back in ``paths`` as if
    it were the deposit's file, and the file's bytes were gone."""
    entries = [
        _entry(".dataresource.json", "https://h/j"),
        _entry("ok.csv", "https://h/ok"),
    ]
    bodies = {"https://h/j": b'{"deposit": true}', "https://h/ok": b"ok"}
    async with _serving(bodies) as client:
        out = await fetch_mod.fetch_files(client, _record(*entries), dest=str(tmp_path))
    root = tmp_path / "zenodo" / "1"
    contents = sorted(Path(p).read_bytes() for p in out.paths)
    assert contents == [b"ok", b'{"deposit": true}']
    assert str(root / ".dataresource.json") not in out.paths
    assert json.loads((root / ".dataresource.json").read_text("utf-8"))["id"] == "zenodo:1"
    # Positive control: the other file keeps its name.
    assert str(root / "ok.csv") in out.paths


_ASCII_LOCALE_CHILD = textwrap.dedent(
    """
    import asyncio, locale, sys
    import httpx
    from data_aggregator_mcp import fetch
    from data_aggregator_mcp.models import DataResource, FileEntry

    print(locale.getpreferredencoding(False))
    record = DataResource(
        id="zenodo:1", source="zenodo", kind="dataset", title="\\u00c5ngstr\\u00f6m \\u80ba",
        files=[FileEntry(name="a.csv", url="https://h/a")],
    )
    async def main():
        transport = httpx.MockTransport(lambda r: httpx.Response(200, content=b"a"))
        async with httpx.AsyncClient(transport=transport) as client:
            await fetch.fetch_files(client, record, dest=sys.argv[1])
    asyncio.run(main())
    """
)


def test_the_sidecar_is_utf8_whatever_the_locale(tmp_path: Path) -> None:
    """The sidecar was written in the locale's encoding, so under an ASCII locale (or a
    Windows code page) a record whose title held a non-ASCII character failed with
    ``UnicodeEncodeError`` AFTER every file had downloaded. Run in a child process
    because the locale's encoding is fixed when the interpreter starts."""
    env = {
        **os.environ,
        "LC_ALL": "C",
        "LANG": "C",
        "PYTHONUTF8": "0",
        "PYTHONCOERCECLOCALE": "0",
        "DATA_AGGREGATOR_MCP_ALLOW_PRIVATE_EGRESS": "1",
    }
    proc = subprocess.run(
        [sys.executable, "-c", _ASCII_LOCALE_CHILD, str(tmp_path)],
        env=env,
        capture_output=True,
        text=True,
        timeout=60,
        check=False,
    )
    # The child's source is ASCII (its title is escaped): argv under an ASCII locale
    # cannot carry anything else, and the child would die before reaching the fetch.
    assert proc.stdout, proc.stderr
    encoding = proc.stdout.splitlines()[0]
    if encoding.lower().replace("-", "") == "utf8":
        pytest.skip(f"this platform gave the child a UTF-8 locale ({encoding!r}): nothing to test")
    assert proc.returncode == 0, proc.stderr
    root = tmp_path / "zenodo" / "1"
    assert (root / "a.csv").read_bytes() == b"a"
    sidecar = json.loads((root / ".dataresource.json").read_bytes().decode("utf-8"))
    assert sidecar["title"] == "Ångström 肺"


# --- a response the host sent but that cannot be read --------------------------------------


async def test_an_undecodable_body_or_a_redirect_loop_is_the_packages_error(
    tmp_path: Path,
) -> None:
    """``httpx.DecodingError`` (a body that is not the ``Content-Encoding`` it declares) and
    ``httpx.TooManyRedirects`` are ``RequestError``s but not ``TransportError``s, so they
    left the fetch as raw httpx exceptions instead of an ``UpstreamUnavailableError``
    naming the file. The host answered, so neither is ``down``."""

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/garbled":
            return httpx.Response(
                200, headers={"content-encoding": "gzip"}, content=b"not gzip at all"
            )
        if request.url.path == "/loop":
            return httpx.Response(302, headers={"location": "https://h/loop"})
        return httpx.Response(
            200, headers={"content-encoding": "gzip"}, content=gzip.compress(b"fine")
        )

    for path, what in (("garbled", "DecodingError"), ("loop", "TooManyRedirects")):
        transport = httpx.MockTransport(handler)
        async with httpx.AsyncClient(transport=transport, follow_redirects=True) as client:
            with pytest.raises(UpstreamUnavailableError) as caught:
                await fetch_mod.fetch_files(
                    client, _record(_entry(f"{path}.csv", f"https://h/{path}")), dest=str(tmp_path)
                )
        assert f"fetch {path}.csv" in str(caught.value) and what in str(caught.value)
        assert f"https://h/{path}" in str(caught.value)
        assert caught.value.down is False
        assert isinstance(caught.value.__cause__, httpx.RequestError)
        assert _leftovers(tmp_path) == []
    # Positive control: a correctly gzip-encoded body is decoded and lands.
    transport = httpx.MockTransport(handler)
    async with httpx.AsyncClient(transport=transport, follow_redirects=True) as client:
        out = await fetch_mod.fetch_files(
            client, _record(_entry("ok.csv", "https://h/ok")), dest=str(tmp_path)
        )
    assert Path(out.paths[0]).read_bytes() == b"fine"


# --- the HTML-decoy guard ----------------------------------------------------------------

_LOGIN_PAGE = b"<!DOCTYPE html><html><body>Sign in</body></html>"


@pytest.mark.parametrize(
    ("mime", "body"),
    [
        ("Application/PDF", _LOGIN_PAGE),  # a media type is case-insensitive (RFC 2045)
        ("application/pdf; charset=binary", _LOGIN_PAGE),  # parameters follow a ";"
        (" text/xml ", _LOGIN_PAGE),
        ("application/pdf", b"\xef\xbb\xbf" + _LOGIN_PAGE),  # a UTF-8 BOM before the page
        ("application/pdf", b"\xef\xbb\xbf  \n<html><body>Sign in</body></html>"),
    ],
)
async def test_the_html_guard_reads_a_media_type_with_any_case_or_parameters(
    tmp_path: Path, mime: str, body: bytes
) -> None:
    """data.gov passes a distribution's ``mediaType`` through as the publisher wrote it,
    so ``Application/PDF`` or ``application/pdf; charset=binary`` skipped the check that
    refuses a login page served in place of the file; so did a page that began with a
    byte-order mark."""
    decoy = _entry("paper.pdf", "https://h/decoy", mime=mime)
    async with _serving({"https://h/decoy": body}) as client:
        with pytest.raises(UpstreamUnavailableError, match="body is HTML"):
            await fetch_mod.fetch_files(client, _record(decoy), dest=str(tmp_path))
    assert _leftovers(tmp_path) == [] and not (tmp_path / "zenodo" / "1" / "paper.pdf").exists()
    # Positive control: a real PDF under the same media type lands.
    real = _entry("paper.pdf", "https://h/real", mime=mime)
    async with _serving({"https://h/real": b"%PDF-1.7\n..."}) as client:
        out = await fetch_mod.fetch_files(client, _record(real), dest=str(tmp_path))
    assert Path(out.paths[0]).read_bytes() == b"%PDF-1.7\n..."
