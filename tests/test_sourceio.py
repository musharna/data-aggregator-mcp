"""How ``sourceio`` reads a source: Range edges, sizes, and error mapping.

The redirect refusals themselves are in ``test_operate_redirects.py``; this file pins the
read mechanics that replaced fsspec and httpfs, against real listeners on 127.0.0.1
(conftest permits private egress here, so the guard passes every hop).
"""

from __future__ import annotations

import asyncio
import codecs
import io
import re
from pathlib import Path

import pytest

pytest.importorskip("fsspec")
pytest.importorskip("pyarrow")

from data_aggregator_mcp import egress, sourceio, tabular
from data_aggregator_mcp.errors import (
    NotFoundError,
    OperateNotSupportedError,
    UpstreamUnavailableError,
    ValidationError,
)
from tests._listeners import listener, serve, status

BODY = b"0123456789"


def test_reads_are_ranges_and_end_cleanly_at_eof():
    with listener() as host, sourceio.open_source(host.url("/f")) as f:
        host.routes["/f"] = serve(BODY)
        assert f.read(3) == b"012"
        assert f.seek(2, io.SEEK_CUR) == 5
        assert f.read(2) == b"56"
        assert f.seek(-2, io.SEEK_END) == 8
        assert f.read(5) == b"89"  # clipped at the end
        assert f.read(5) == b""  # past the end: the server's 416 is an empty read
        assert f.read(0) == b""
        with pytest.raises(ValueError, match=r"^invalid whence 7$"):
            f.seek(0, 7)
        with pytest.raises(ValueError, match=r"^negative seek position -1$"):
            f.seek(-11, io.SEEK_END)
        gets = [rng for method, _, rng in host.hits if method == "GET"]
        assert gets == ["bytes=0-2", "bytes=5-6", "bytes=8-12", "bytes=10-14"]


async def test_the_remote_sniff_asks_for_one_byte_past_the_window():
    n = tabular._CSV_SNIFF_BYTES
    with listener() as host:
        host.routes["/big.csv"] = serve(b"id\n" + b"1\n" * (3 * n))
        out = await tabular.preview(host.url("/big.csv"), "big.csv", n=5)
        assert out["rows"] == [{"id": "1"}] * 5
        assert host.hits == [("GET", "/big.csv", f"bytes=0-{n}")]


def test_a_server_that_ignores_range_serves_a_head_but_not_an_offset():
    with listener() as host:
        host.routes["/t.csv"] = serve(b"a\n" + b"1\n" * 100, ranges=False)
        host.routes["/f"] = serve(BODY, ranges=False)
        # From the start, a whole-file answer still yields the head (positive control)...
        out = asyncio.run(tabular.preview(host.url("/t.csv"), "t.csv", n=2))
        assert out["rows"] == [{"a": "1"}, {"a": "1"}]
        # ...but a read at an offset (a Parquet footer) cannot be served without the
        # whole file.
        url = host.url("/f")
        with sourceio.open_source(url) as f:
            assert f.read(2) == b"01"
            f.seek(5)
            with pytest.raises(
                UpstreamUnavailableError,
                match=rf"^\[UpstreamUnavailableError\] operate source: the server ignores "
                rf"range requests, so {re.escape(url)} can only be read whole; use fetch instead$",
            ):
                f.read(2)


def test_size_falls_back_to_get_and_reports_an_undeclared_size_as_none():
    with listener() as host:
        host.routes["/head-refused"] = serve(BODY, head=False)
        host.routes["/no-length"] = serve(BODY, length=False)
        assert sourceio.size(host.url("/head-refused")) == len(BODY)
        assert [m for m, _, _ in host.hits] == ["HEAD", "GET"]
        assert sourceio.size(host.url("/no-length")) is None
        # Sequential reads need no size; a read from the end does.
        url = host.url("/no-length")
        with sourceio.open_source(url) as f:
            assert f.read(4) == b"0123"
            with pytest.raises(
                UpstreamUnavailableError,
                match=rf"^\[UpstreamUnavailableError\] operate source: the server declares no "
                rf"size for {re.escape(url)}, and reading this file from its end needs one; "
                r"use fetch instead$",
            ):
                f.seek(-1, io.SEEK_END)


def test_http_and_transport_failures_are_named_errors():
    with listener() as host:
        host.routes["/boom"] = lambda h: status(h, 500)
        host.routes["/hang-up"] = lambda h: None  # closes the connection, answers nothing
        host.routes["/ok"] = serve(BODY)
        missing, boom, hang_up = host.url("/missing"), host.url("/boom"), host.url("/hang-up")
        with pytest.raises(
            NotFoundError,
            match=rf"^\[NotFoundError\] operate source → HTTP 404 \({re.escape(missing)}\)$",
        ):
            sourceio.size(missing)
        with (
            pytest.raises(
                UpstreamUnavailableError,
                match=rf"^\[UpstreamUnavailableError\] operate source → HTTP 500 "
                rf"\({re.escape(boom)}\)$",
            ),
            sourceio.local_copy(boom, max_bytes=len(BODY)),
        ):
            pass
        with (
            pytest.raises(
                UpstreamUnavailableError,
                match=r"^\[UpstreamUnavailableError\] operate source transport failure: "
                rf"RemoteProtocolError\(.+\) \({re.escape(hang_up)}\)$",
            ),
            sourceio.open_source(hang_up) as f,
        ):
            f.read(1)
        # Positive control: the same calls succeed against a served file.
        assert sourceio.size(host.url("/ok")) == len(BODY)
        with sourceio.local_copy(host.url("/ok"), max_bytes=len(BODY)) as local:
            assert Path(local).read_bytes() == BODY
        assert not Path(local).exists()  # the download is removed on exit


def test_local_sources_are_read_in_place(tmp_path):
    f = tmp_path / "a.csv"
    f.write_bytes(BODY)
    assert sourceio.size(f.as_uri()) == len(BODY)
    with sourceio.open_source(f.as_uri()) as fh:
        assert fh.read() == BODY
    # The path the URL names, not the URL: DuckDB reads it as a path (see
    # test_a_file_url_is_read_as_the_path_it_names).
    with sourceio.local_copy(f.as_uri(), max_bytes=len(BODY)) as local:
        assert local == str(f)
    with sourceio.local_copy(str(f), max_bytes=len(BODY)) as local:
        assert local == str(f)


async def test_the_sync_hook_refuses_rather_than_skips_on_a_running_loop(monkeypatch):
    class _Req:
        url = "http://127.0.0.1:9/x"

    monkeypatch.delenv(egress.ALLOW_PRIVATE_ENV, raising=False)
    egress._clear_cache()
    # In a worker thread, as sourceio calls it: the check runs and refuses.
    with pytest.raises(ValidationError, match=r"^\[ValidationError\] request: '127\.0\.0\.1' "):
        await asyncio.to_thread(egress.enforce_on_request_sync, _Req())
    _Req.url = "http://8.8.8.8/x"
    await asyncio.to_thread(egress.enforce_on_request_sync, _Req())  # positive control
    # On a thread that runs a loop it raises instead of returning unchecked.
    with pytest.raises(
        RuntimeError,
        match=r"^enforce_on_request_sync called on a running event loop; hook an async client$",
    ):
        egress.enforce_on_request_sync(_Req())


def _answer_300(h) -> None:
    # 300 Multiple Choices with no Location: httpx has nowhere to follow, so the client
    # hands this answer back as it is. Its body is a list of choices, not the file.
    h.send_response(300)
    h.send_header("Content-Length", "5")
    h.end_headers()
    if h.command == "GET":
        h.wfile.write(b"hello")


def test_an_answer_that_is_neither_success_nor_error_is_not_read_as_the_file():
    with listener() as host:
        host.routes["/choices"] = _answer_300
        host.routes["/ok"] = serve(BODY)
        url = host.url("/choices")
        refused = rf"^\[UpstreamUnavailableError\] operate source → HTTP 300 \({re.escape(url)}\)$"
        with pytest.raises(UpstreamUnavailableError, match=refused):
            sourceio.size(url)
        with (
            pytest.raises(UpstreamUnavailableError, match=refused),
            sourceio.local_copy(url, max_bytes=len(BODY)),
        ):
            pass
        with (
            pytest.raises(UpstreamUnavailableError, match=refused),
            sourceio.open_source(url) as f,
        ):
            f.read(5)
        # Positive control: a 200 and a 206 are the file.
        ok = host.url("/ok")
        assert sourceio.size(ok) == len(BODY)
        with sourceio.local_copy(ok, max_bytes=len(BODY)) as local:
            assert Path(local).read_bytes() == BODY
        with sourceio.open_source(ok) as f:
            assert f.read(5) == b"01234"


def _loop(h) -> None:
    h.send_response(302)
    h.send_header("Location", h.path)
    h.send_header("Content-Length", "0")
    h.end_headers()


def test_a_host_that_does_not_answer_is_down_and_one_answering_wrongly_is_not():
    """``UpstreamUnavailableError.down`` is what the nightly live suite reads to report an
    outage as a skip and keep a changed answer a failure; ``fetch`` sets it on the same
    failures, so an operate source must too."""

    def raised(url: str) -> UpstreamUnavailableError:
        with (
            pytest.raises(UpstreamUnavailableError) as info,
            sourceio.local_copy(url, max_bytes=len(BODY)),
        ):
            pass
        return info.value

    with listener() as host:
        host.routes["/hang-up"] = lambda h: None
        host.routes["/busy"] = lambda h: status(h, 503)
        host.routes["/slow-down"] = lambda h: status(h, 429)
        host.routes["/gone"] = lambda h: status(h, 410)
        host.routes["/loop"] = _loop
        host.routes["/ok"] = serve(BODY)
        down = {p: raised(host.url(p)).down for p in ("/hang-up", "/busy", "/slow-down")}
        answered = {p: raised(host.url(p)).down for p in ("/gone", "/loop")}
        with sourceio.local_copy(host.url("/ok"), max_bytes=len(BODY)) as local:
            assert Path(local).read_bytes() == BODY  # positive control
    assert down == {"/hang-up": True, "/busy": True, "/slow-down": True}
    assert answered == {"/gone": False, "/loop": False}


@pytest.mark.parametrize(
    "name",
    ["plain.csv", "a b.csv", "é ü.csv", "a::b.csv", "s*.csv", "q[1].csv", "100%.csv", "a#b?.csv"],
)
def test_a_file_url_is_read_as_the_path_it_names(tmp_path, name):
    """A ``file://`` URL is percent-encoded (RFC 8089: ``Path.as_uri`` writes a space as
    ``%20``) and names one path. It was handed to fsspec's URL parser, which kept the
    escapes, globbed a ``*`` and split a ``::`` into a chain of filesystems."""
    f = tmp_path / name
    f.write_bytes(BODY)
    (tmp_path / "s1.csv").write_bytes(b"another file entirely")
    for url in (f.as_uri(), f.as_uri().replace("file://", "file://localhost", 1)):
        assert sourceio.size(url) == len(BODY)
        with sourceio.open_source(url) as fh:
            assert fh.read() == BODY
        with sourceio.local_copy(url, max_bytes=len(BODY)) as local:
            assert Path(local).read_bytes() == BODY


def test_a_missing_local_file_is_not_found_rather_than_another_file(tmp_path):
    (tmp_path / "s1.csv").write_bytes(BODY)
    for name in ("s*.csv", "x*.csv", "nope.csv"):
        url = (tmp_path / name).as_uri()
        # typed as an http 404 is, and naming the path asked for, not a glob's match
        missing = re.escape(f"[NotFoundError] operate source → no such file ({tmp_path / name})")
        with pytest.raises(NotFoundError, match=f"^{missing}\\Z"):
            sourceio.size(url)
        with pytest.raises(NotFoundError, match=f"^{missing}\\Z"), sourceio.open_source(url):
            pass
    assert sourceio.size((tmp_path / "s1.csv").as_uri()) == len(BODY)  # positive control


def test_a_file_url_naming_a_host_is_still_read_relative_to_the_working_directory(
    tmp_path, monkeypatch
):
    """``file://data/a%20b.csv`` read as ``data/a b.csv``, as fsspec and DuckDB both read
    it (``data/a%20b.csv``, escapes kept) before: kept for whoever relies on it, and
    decoded like every other file URL. RFC 8089 would name a machine ``data`` instead."""
    monkeypatch.chdir(tmp_path)
    (tmp_path / "data").mkdir()
    (tmp_path / "data" / "a b.csv").write_bytes(BODY)
    url = "file://data/a%20b.csv"
    assert sourceio.size(url) == len(BODY)
    with sourceio.local_copy(url, max_bytes=len(BODY)) as local:
        assert local == "data/a b.csv"
    with sourceio.open_source(url) as fh:
        assert fh.read() == BODY
    # Positive control: localhost is this machine, and the path after it is absolute.
    absolute = (tmp_path / "data" / "a b.csv").as_uri().replace("file://", "file://localhost", 1)
    with sourceio.open_source(absolute) as fh:
        assert fh.read() == BODY


def test_another_scheme_is_refused_before_any_read():
    with pytest.raises(
        ValidationError,
        match=r"^\[ValidationError\] operate source: scheme 's3' cannot be read \(only "
        r"http/https or a local file\): s3://bucket/key\.csv$",
    ):
        sourceio.size("s3://bucket/key.csv")
    with (
        pytest.raises(ValidationError, match=r"scheme 'hf' cannot be read"),
        sourceio.open_source("hf://datasets/x/y.csv"),
    ):
        pass
    assert sourceio._is_remote("HTTPS://example.org/a.csv") is True  # positive control


def test_a_download_is_refused_one_byte_past_the_ceiling_and_read_at_it():
    with listener() as host:
        host.routes["/f"] = serve(BODY, length=False)
        url = host.url("/f")
        with (
            pytest.raises(
                OperateNotSupportedError,
                match=rf"^\[OperateNotSupportedError\] operate source: {re.escape(url)} holds "
                rf"more than the operate ceiling of {len(BODY) - 1} bytes;",
            ),
            sourceio.local_copy(url, max_bytes=len(BODY) - 1),
        ):
            pass
        with sourceio.local_copy(url, max_bytes=len(BODY)) as local:
            assert Path(local).read_bytes() == BODY
        assert not Path(local).parent.exists()


@pytest.mark.parametrize("encoding", ["utf-16-le", "utf-16-be", "utf-32-le", "utf-32-be"])
def test_a_utf16_or_utf32_text_file_is_copied_as_utf8(tmp_path, encoding):
    """A UTF-32 mark starts with a UTF-16 one (``FF FE 00 00``), so a UTF-32 file was
    read as UTF-16, a NUL after every character, or (big-endian) as UTF-8."""
    text = "naïve,日本\r\n1,2\n"
    bom = {
        "utf-16-le": codecs.BOM_UTF16_LE,
        "utf-16-be": codecs.BOM_UTF16_BE,
        "utf-32-le": codecs.BOM_UTF32_LE,
        "utf-32-be": codecs.BOM_UTF32_BE,
    }[encoding]
    f = tmp_path / "t.csv"
    f.write_bytes(bom + text.encode(encoding))
    head = f.read_bytes()[:16]
    assert head.decode(sourceio.text_encoding(head), "replace").startswith("naï")
    with sourceio.utf8_copy(str(f)) as copy:
        assert copy != str(f)
        assert Path(copy).read_bytes() == text.encode("utf-8")
    assert not Path(copy).exists()
    # Positive control: a UTF-8 file is read where it is, its mark dropped by the reader.
    plain = tmp_path / "p.csv"
    plain.write_bytes(codecs.BOM_UTF8 + text.encode())
    assert sourceio.text_encoding(plain.read_bytes()) == "utf-8-sig"
    with sourceio.utf8_copy(str(plain)) as same:
        assert same == str(plain)


@pytest.mark.parametrize(
    ("raw", "reason"),
    [
        (
            codecs.BOM_UTF16_LE + "a".encode("utf-16-le") + b"\x00\xd8" + "b".encode("utf-16-le"),
            "illegal UTF-16 surrogate",
        ),
        (codecs.BOM_UTF16_LE + b"a\x00b", "truncated data"),
    ],
)
def test_a_file_with_a_utf16_mark_that_is_not_utf16_is_refused_by_name(tmp_path, raw, reason):
    bad = tmp_path / "bad.csv"
    bad.write_bytes(raw)
    with (
        pytest.raises(
            OperateNotSupportedError,
            match=rf"^\[OperateNotSupportedError\] operate source: the file starts with a "
            rf"UTF-16 byte-order mark but is not valid UTF-16 \({reason}\); use fetch instead$",
        ),
        sourceio.utf8_copy(str(bad)),
    ):
        pass
    good = tmp_path / "good.csv"  # positive control: the same file, whole
    good.write_bytes(codecs.BOM_UTF16_LE + "a,b\n".encode("utf-16-le"))
    with sourceio.utf8_copy(str(good)) as copy:
        assert Path(copy).read_bytes() == b"a,b\n"


async def test_head_reads_a_file_url_whose_name_needs_escaping(tmp_path):
    """The real reader at the end of ``local_copy``: DuckDB, handed the URL as given,
    found no file at ``a%20b.csv``."""
    from data_aggregator_mcp import duckquery

    for name in ("a b é.csv", "plain.csv"):  # the second is the positive control
        f = tmp_path / name
        f.write_text("id,v\n1,x\n2,y\n")
        out = await duckquery.run_head(f.as_uri(), name, n=5, columns=None)
        assert out["rows"] == [{"id": 1, "v": "x"}, {"id": 2, "v": "y"}]
