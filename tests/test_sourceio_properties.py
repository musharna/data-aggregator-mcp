"""Property-based tests of ``sourceio``'s invariants (Hypothesis).

What a parser downstream relies on, driven with generated input against a real listener
on 127.0.0.1 (conftest permits private egress here) and real files:

- a remote source read through ``open_source`` is the served bytes, under any sequence
  of seeks and reads, as the same bytes in a local file would answer;
- ``local_copy`` yields exactly the body when it fits the ceiling and refuses it by name
  when it does not, whatever length the server declares;
- every HTTP status is either the file (2xx) or a named refusal whose ``down`` says
  whether the host is out (429, 5xx) or answered wrongly;
- a file URL reaches the file it names, whatever characters the name holds;
- a text file's mark names an encoding that reads it back, and ``utf8_copy`` is its
  UTF-8 text.

Deterministic (``derandomize=True``, no example database) and bounded, so it is part of
the ordinary suite.
"""

from __future__ import annotations

import codecs
import io
import os
import tempfile
from collections.abc import Iterator
from pathlib import Path

import pytest
from hypothesis import HealthCheck, example, given, settings
from hypothesis import strategies as st

pytest.importorskip("fsspec")

from data_aggregator_mcp import sourceio
from data_aggregator_mcp.errors import (
    NotFoundError,
    OperateNotSupportedError,
    UpstreamUnavailableError,
)
from tests._listeners import Listener, listener, serve

# The conftest env fixture is function-scoped and autouse; it sets the same variables for
# every example, so sharing it across a test's examples is what is wanted.
_PROPS = settings(
    max_examples=60,
    derandomize=True,
    database=None,
    deadline=None,
    suppress_health_check=[HealthCheck.function_scoped_fixture, HealthCheck.too_slow],
)


@pytest.fixture(scope="module")
def host() -> Iterator[Listener]:
    with listener() as h:
        yield h


_bodies = st.binary(max_size=600)
_seek = st.tuples(
    st.just("seek"),
    st.integers(-700, 700),
    st.sampled_from([io.SEEK_SET, io.SEEK_CUR, io.SEEK_END]),
)
_read = st.tuples(st.just("read"), st.integers(0, 700), st.just(0))
_ops = st.lists(st.one_of(_seek, _read), max_size=12)


def _apply(f, op: tuple[str, int, int]) -> object:
    kind, n, whence = op
    try:
        return f.seek(n, whence) if kind == "seek" else f.read(n)
    # A position before the start: a file refuses it (OSError EINVAL), the remote file
    # with ValueError, and both stay where they were. (``io.BytesIO`` is no model here:
    # it moves to 0 on a negative relative seek.)
    except (ValueError, OSError):
        return "refused"


@_PROPS
@given(body=_bodies, ops=_ops)
@example(body=b"", ops=[("read", 1, 0), ("seek", 0, io.SEEK_END), ("read", 5, 0)])
@example(body=b"0123456789", ops=[("seek", -1, io.SEEK_END), ("read", 9, 0), ("read", 1, 0)])
@example(body=b"0123456789", ops=[("seek", -1, io.SEEK_SET), ("seek", -11, io.SEEK_END)])
def test_a_remote_file_reads_as_its_bytes_under_any_seeks_and_reads(host, body, ops):
    host.routes["/rand"] = serve(body)
    with tempfile.TemporaryDirectory() as tmp:
        local = Path(tmp) / "model"
        local.write_bytes(body)
        with (
            local.open("rb", buffering=0) as model,
            sourceio.open_source(host.url("/rand")) as f,
        ):
            for op in ops:
                assert _apply(f, op) == _apply(model, op), op
                assert f.tell() == model.tell()


@_PROPS
@given(body=_bodies, n=st.integers(0, 700), declared=st.booleans())
@example(body=b"0123456789", n=3, declared=True)
def test_a_server_ignoring_range_still_serves_exactly_the_head_asked_for(host, body, n, declared):
    """A 200 to a read from the start is the whole file: only its first ``n`` bytes are
    the answer, and the position moves by what was returned."""
    host.routes["/whole"] = serve(body, ranges=False, length=declared)
    with sourceio.open_source(host.url("/whole")) as f:
        assert f.read(n) == body[:n]
        assert f.tell() == min(n, len(body))


@_PROPS
@given(body=_bodies, ceiling=st.integers(0, 700), declared=st.booleans())
@example(body=b"0123456789", ceiling=10, declared=False)
@example(body=b"0123456789", ceiling=9, declared=False)
def test_a_download_is_its_body_within_the_ceiling_and_refused_past_it(
    host, body, ceiling, declared
):
    host.routes["/dl"] = serve(body, length=declared)
    url = host.url("/dl")
    if len(body) <= ceiling:
        with sourceio.local_copy(url, max_bytes=ceiling) as local:
            assert Path(local).read_bytes() == body
        assert not Path(local).exists()
    else:
        with (
            pytest.raises(OperateNotSupportedError, match="over|more than"),
            sourceio.local_copy(url, max_bytes=ceiling),
        ):
            pass
    assert sourceio.size(url) == (len(body) if declared else None)


# 1xx is not an answer a server ends with; 3xx without Location is covered by the
# 300 case (httpx follows the redirect codes only when a Location is given).
_codes = st.sampled_from(
    [200, 201, 203, 204, 300, 304, 400, 401, 403, 404, 405, 410, 416, 418, 429, 500, 502, 503]
)


def _answer(code: int, body: bytes):
    def route(h) -> None:
        h.send_response(code)
        data = b"" if code in (204, 304) else body
        h.send_header("Content-Length", str(len(data)))
        h.end_headers()
        if h.command == "GET":
            h.wfile.write(data)

    return route


@_PROPS
@given(code=_codes, body=st.binary(min_size=1, max_size=40))
def test_every_status_is_the_file_or_a_named_refusal(host, code, body):
    host.routes["/status"] = _answer(code, body)
    url = host.url("/status")

    def copy() -> bytes:
        with sourceio.local_copy(url, max_bytes=1000) as local:
            return Path(local).read_bytes()

    if 200 <= code < 300:
        assert copy() == (b"" if code == 204 else body)
        return
    expected = NotFoundError if code == 404 else UpstreamUnavailableError
    with pytest.raises(expected, match=rf"operate source → HTTP {code} \(") as info:
        copy()
    if expected is UpstreamUnavailableError:
        assert info.value.down is (code == 429 or code >= 500)


# Any character a Linux file name may hold, but "/" and NUL; surrogates cannot be encoded.
_names = st.text(
    st.characters(blacklist_categories=("Cs",), blacklist_characters="/\x00"),
    min_size=1,
    max_size=20,
).filter(lambda n: n not in (".", ".."))


@_PROPS
@given(name=_names, body=st.binary(max_size=50))
@example(name="a b%20c::d*[e]?#f.csv", body=b"x")
def test_a_file_url_reaches_the_file_it_names(name, body):
    with tempfile.TemporaryDirectory() as tmp:
        f = Path(tmp) / name
        try:
            f.write_bytes(body)
        except OSError:  # a name too long for the filesystem in bytes
            return
        (Path(tmp) / "decoy").write_bytes(b"not this one")
        url = f.as_uri()
        assert sourceio.size(url) == len(body)
        with sourceio.open_source(url) as fh:
            assert fh.read() == body
        with sourceio.local_copy(url, max_bytes=len(body)) as local:
            assert os.path.samefile(local, f)


_ENCODINGS = {
    "utf-8": b"",
    "utf-8-sig": b"",  # the codec writes the mark itself
    "utf-16-le": codecs.BOM_UTF16_LE,
    "utf-16-be": codecs.BOM_UTF16_BE,
    "utf-32-le": codecs.BOM_UTF32_LE,
    "utf-32-be": codecs.BOM_UTF32_BE,
}
# Text that does not itself begin with a NUL: a UTF-16-LE file whose first character is
# U+0000 starts FF FE 00 00, the UTF-32-LE mark, and no reader can tell the two apart.
_texts = st.text(st.characters(blacklist_categories=("Cs",)), max_size=80).filter(
    lambda t: not t.startswith("\x00")
)


@_PROPS
@given(text=_texts, encoding=st.sampled_from(sorted(_ENCODINGS)))
@example(text="naïve,日本\r\n1,2", encoding="utf-32-le")
@example(text="", encoding="utf-16-be")
def test_a_marked_text_file_reads_back_as_its_text(text, encoding):
    raw = _ENCODINGS[encoding] + text.encode(encoding)
    if encoding == "utf-8" and text.startswith("﻿"):
        text = text[1:]  # a leading U+FEFF in UTF-8 is the UTF-8 mark; it is dropped
    assert raw.decode(sourceio.text_encoding(raw)) == text
    with tempfile.TemporaryDirectory() as tmp:
        f = Path(tmp) / "t.csv"
        f.write_bytes(raw)
        with sourceio.utf8_copy(str(f)) as copy:
            got = Path(copy).read_bytes()
        if copy == str(f):  # read in place: UTF-8 already, the reader drops a mark
            assert got.decode("utf-8-sig") == text
        else:
            assert got == text.encode("utf-8")
            assert not Path(copy).exists()
