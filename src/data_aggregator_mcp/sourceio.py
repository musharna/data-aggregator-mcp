# src/data_aggregator_mcp/sourceio.py
"""The one way ``operate`` reads a record's file: through the egress-guarded client.

operate used to hand the record URL to fsspec (an aiohttp session) and to DuckDB's httpfs.
Both follow redirects by themselves, so the egress guard judged the entry URL and nothing
after it: a public URL answering ``302 Location: http://127.0.0.1/...`` had the private
body read and returned as rows. DuckDB's httpfs cannot be told to stop following redirects
(no such setting among ``duckdb_settings()`` in 1.5), so the fix is not to configure those
clients but to stop handing them remote URLs. Every network read of a source happens
here, through an ``httpx.Client`` whose request hook (``egress.enforce_on_request_sync``)
checks every hop, and the parsers downstream get a file object or a local path:

- ``open_source``: a seekable file; a remote read is one HTTP Range request per read,
  so the Parquet footer and the CSV sniff fetch only what the parser asks for.
- ``local_copy``: a local path for DuckDB; a remote file is downloaded first.
- ``utf8_copy``: that path, or a UTF-8 copy of a UTF-16 text file, which DuckDB cannot read.
- ``size``: the size the server declares, for operate's ceiling.

``file://`` URLs (operate allows them only behind ``DATA_AGGREGATOR_MCP_ALLOW_FILE_URLS``)
and bare paths are read locally, as the one path they name: a file URL's path is
percent-decoded (RFC 8089), and no reader re-parses it as a URL, so a ``*`` is not a glob
and a ``::`` is not a chain of filesystems. Every other scheme is refused, so no remote
filesystem fsspec or DuckDB knows (``s3://``, ``hf://``, ...) is reachable from here either.

Synchronous: the callers already run in ``asyncio.to_thread``. The limit in ``egress``
applies unchanged: the name is resolved for the check and again for the connection, so
DNS rebinding between the two is not covered.
"""

from __future__ import annotations

import codecs
import contextlib
import io
import tempfile
from collections.abc import Iterator
from pathlib import Path
from typing import IO
from urllib.request import url2pathname

import httpx

from data_aggregator_mcp import egress
from data_aggregator_mcp._http import USER_AGENT
from data_aggregator_mcp.errors import (
    NotFoundError,
    OperateNotSupportedError,
    UpstreamUnavailableError,
    ValidationError,
)

#: The most bytes of a source operate's head/sql/peek load: they read the whole file into
#: memory. ``operate`` refuses a larger declared size before any download, and
#: ``local_copy`` refuses a download that runs past it.
SOURCE_BYTE_CEILING = 100_000_000
_TIMEOUT_S = 30.0
# The bytes as stored: under gzip transfer coding the declared length and every Range
# offset would count compressed bytes, not the file's.
_HEADERS = {"Accept-Encoding": "identity", "User-Agent": USER_AGENT}
# Named once: httpx upper-cases a method and header names are case-insensitive, so a
# spelling inline would be an equivalent mutant at every use.
_GET = "GET"
_RANGE = "Range"
_CONTENT_LENGTH = "Content-Length"
# A text file's encoding, by its byte-order mark. UTF-16 files (Excel's "Unicode Text"
# export) start with one; read as UTF-8, every character was U+FFFD in schema and
# preview, and DuckDB refuses them ("not utf-8 encoded"). A UTF-8 mark is dropped, as
# DuckDB drops it, so a first column's name is the same in every reader. The UTF-32
# marks are tested first: the little-endian one starts with the UTF-16 one (FF FE 00 00).
_UTF32 = "utf-32"
_UTF16 = "utf-16"
_UTF8 = "utf-8-sig"
_UTF32_MARKS = (codecs.BOM_UTF32_LE, codecs.BOM_UTF32_BE)
_UTF16_MARKS = (codecs.BOM_UTF16_LE, codecs.BOM_UTF16_BE)
_TRANSCODE_CHARS = 1 << 20
# Hosts a file URL may name and still be this machine (RFC 8089 §2).
_LOCAL_HOSTS = ("", "localhost")


def _is_remote(url: str) -> bool:
    scheme = egress.split_url(url, what="operate source").scheme
    if scheme in ("http", "https"):
        return True
    if scheme in ("", "file"):
        return False
    raise ValidationError(
        f"operate source: scheme {scheme!r} cannot be read (only http/https or a local file): {url}"
    )


def _local_path(url: str) -> str:
    """The filesystem path a local source names: a bare path as given, a ``file://``
    URL's path percent-decoded. Read with the OS's own calls, never handed back to a URL
    parser: fsspec's kept ``%20``, globbed ``*`` and split ``::``, and DuckDB's finds no
    file at an escaped path.

    Any other host is kept as the first segment of a path relative to the working
    directory (``file://data/x.csv`` is ``data/x.csv``), which is how fsspec and DuckDB
    both read it before; RFC 8089 would call it another machine."""
    parts = egress.split_url(url, what="operate source")
    if parts.scheme != "file":
        return url
    if (parts.hostname or "") in _LOCAL_HOSTS:
        return url2pathname(parts.path)
    return url2pathname(parts.netloc + parts.path)


def _client() -> httpx.Client:
    return httpx.Client(
        follow_redirects=True,
        timeout=_TIMEOUT_S,
        headers=_HEADERS,
        # Every hop, redirects included: the reason this module exists.
        event_hooks={"request": [egress.enforce_on_request_sync]},
    )


@contextlib.contextmanager
def _transport_errors(url: str) -> Iterator[None]:
    try:
        yield
    except httpx.RequestError as exc:  # transport failures, timeouts, redirect loops
        # ``down`` as fetch sets it: no connection or no answer in time is an outage; a
        # redirect loop or an undecodable body is an answer, and a wrong one.
        raise UpstreamUnavailableError(
            f"operate source transport failure: {exc!r} ({url})",
            down=isinstance(exc, httpx.TransportError),
        ) from exc


def _raise_for_status(resp: httpx.Response, url: str) -> None:
    """Refuse every answer that is not the file: an error, and also a 1xx or a 3xx the
    client could not follow (a 300 with no ``Location``), whose body is not the file."""
    code = resp.status_code
    if code == 404:
        raise NotFoundError(f"operate source → HTTP 404 ({url})")
    if not resp.is_success:
        raise UpstreamUnavailableError(
            f"operate source → HTTP {code} ({url})", down=code == 429 or code >= 500
        )


@contextlib.contextmanager
def _local_errors(path: str) -> Iterator[None]:
    """A local source that is not there is ``NotFoundError``, as a 404 is for a remote
    one: the OS's ``FileNotFoundError`` is no ``DataAggregatorError``, so it left operate
    as none of the server's typed refusals. Wrap only the call that opens or stats the
    path, so a ``FileNotFoundError`` from the caller's own code is not renamed."""
    try:
        yield
    except FileNotFoundError as exc:
        raise NotFoundError(f"operate source → no such file ({path})") from exc


def _declared_length(resp: httpx.Response) -> int | None:
    value = resp.headers.get(_CONTENT_LENGTH)
    return int(value) if value is not None and value.isdigit() else None


def _remote_size(client: httpx.Client, url: str) -> int | None:
    with _transport_errors(url):
        resp = client.head(url)
        if resp.is_success:
            return _declared_length(resp)
        # Some servers refuse HEAD (405, or a URL signed for GET only): ask GET for its
        # headers and leave the body unread, as fsspec did.
        with client.stream(_GET, url) as resp:
            _raise_for_status(resp, url)
            return _declared_length(resp)


def size(url: str) -> int | None:
    """The source's byte size, or None when the server declares none."""
    if not _is_remote(url):
        path = _local_path(url)
        with _local_errors(path):
            return Path(path).stat().st_size
    with _client() as client:
        return _remote_size(client, url)


class _RangeFile(io.RawIOBase):
    """A read-only, seekable remote file: each read is one Range request through the
    guarded client, with no read-ahead."""

    def __init__(self, client: httpx.Client, url: str) -> None:
        super().__init__()
        self._client = client
        self._url = url
        self._pos = 0
        self._size: int | None = None

    def readable(self) -> bool:
        return True

    def seekable(self) -> bool:
        return True

    def tell(self) -> int:
        return self._pos

    def _total(self) -> int:
        if self._size is None:
            self._size = _remote_size(self._client, self._url)
        if self._size is None:
            raise UpstreamUnavailableError(
                f"operate source: the server declares no size for {self._url}, and reading "
                f"this file from its end needs one; use fetch instead"
            )
        return self._size

    def seek(self, offset: int, whence: int = io.SEEK_SET) -> int:
        if whence == io.SEEK_SET:
            pos = offset
        elif whence == io.SEEK_CUR:
            pos = self._pos + offset
        elif whence == io.SEEK_END:
            pos = self._total() + offset
        else:
            raise ValueError(f"invalid whence {whence!r}")
        if pos < 0:
            raise ValueError(f"negative seek position {pos}")
        self._pos = pos
        return pos

    def readinto(self, buffer: memoryview) -> int:  # type: ignore[override]  # Buffer is 3.12+
        data = self._get(self._pos, len(buffer)) if len(buffer) else b""
        buffer[: len(data)] = data
        self._pos += len(data)
        return len(data)

    def _get(self, start: int, want: int) -> bytes:
        headers = {_RANGE: f"bytes={start}-{start + want - 1}"}
        with (
            _transport_errors(self._url),
            self._client.stream(_GET, self._url, headers=headers) as resp,
        ):
            if resp.status_code == 416:
                return b""  # the range starts at or past the end of the file
            _raise_for_status(resp, self._url)
            if resp.status_code != 206 and start > 0:
                raise UpstreamUnavailableError(
                    f"operate source: the server ignores range requests, so {self._url} "
                    f"can only be read whole; use fetch instead"
                )
            # A 200 to a read from the start is the whole file; only its head is taken,
            # so a server that ignores Range cannot make a sniff download everything.
            out = bytearray()
            for chunk in resp.iter_bytes():
                out += chunk
                if len(out) >= want:
                    break
            return bytes(out[:want])


@contextlib.contextmanager
def open_source(url: str) -> Iterator[IO[bytes]]:
    """The source as a seekable binary file (local, or remote through the guard)."""
    if not _is_remote(url):
        path = _local_path(url)
        with _local_errors(path):
            local = Path(path).open("rb")  # noqa: SIM115 - closed by the with below
        with local:
            yield local
        return
    with _client() as client, _RangeFile(client, url) as remote:
        yield remote  # type: ignore[misc]  # file-like, not nominally IO


def text_encoding(head: bytes) -> str:
    """The encoding a text file's first bytes name: UTF-32 or UTF-16 (either byte order)
    by its mark, else UTF-8."""
    if head.startswith(_UTF32_MARKS):
        return _UTF32
    return _UTF16 if head.startswith(_UTF16_MARKS) else _UTF8


@contextlib.contextmanager
def utf8_copy(path: str) -> Iterator[str]:
    """``path``, or for a UTF-16 or UTF-32 text file a UTF-8 copy of it in a temporary
    directory removed on exit. DuckDB reads UTF-8 only: its own ``encoding='utf-16'``
    reads a big-endian file as one garbled column.

    A file whose mark promises UTF-16 or UTF-32 and whose bytes are not (a lone
    surrogate, a cut last character) is refused by name, as DuckDB refuses a file that
    is not UTF-8, rather than raising the codec's ``UnicodeDecodeError``."""
    with open_source(path) as f:
        encoding = text_encoding(f.read(len(codecs.BOM_UTF32_LE)))
    if encoding == _UTF8:
        yield path
        return
    with tempfile.TemporaryDirectory(prefix="dam-operate-", ignore_cleanup_errors=True) as tmp:
        dest = Path(tmp) / "source"
        try:
            with (
                open_source(path) as raw,
                io.TextIOWrapper(raw, encoding=encoding, newline="") as text,
                dest.open("w", encoding="utf-8", newline="") as out,
            ):
                while chunk := text.read(_TRANSCODE_CHARS):
                    out.write(chunk)
        except UnicodeDecodeError as exc:
            name = encoding.upper()
            raise OperateNotSupportedError(
                f"operate source: the file starts with a {name} byte-order mark but is not "
                f"valid {name} ({exc.reason}); use fetch instead"
            ) from exc
        yield str(dest)


@contextlib.contextmanager
def local_copy(url: str, *, max_bytes: int) -> Iterator[str]:
    """A local path holding the source, for a reader that must not see the URL. A local
    source is yielded as the path it names (``_local_path``); a remote one is downloaded
    through the guard into a temporary directory removed on exit.

    A remote download past ``max_bytes`` is refused as it streams. operate checks the
    size the server declares before it gets here, but a server may declare none, or
    answer HEAD with a size its GET does not keep to; unbounded, either one wrote the
    whole body to disk and DuckDB then loaded it into memory."""
    if not _is_remote(url):
        yield _local_path(url)
        return
    with tempfile.TemporaryDirectory(prefix="dam-operate-", ignore_cleanup_errors=True) as tmp:
        dest = Path(tmp) / "source"
        written = 0
        with _client() as client, _transport_errors(url), client.stream(_GET, url) as resp:
            _raise_for_status(resp, url)
            with dest.open("wb") as fh:
                for chunk in resp.iter_bytes():
                    written += len(chunk)
                    if written > max_bytes:
                        raise OperateNotSupportedError(
                            f"operate source: {url} holds more than the operate ceiling of "
                            f"{max_bytes} bytes; head/sql/peek load the whole file into "
                            f"memory — use fetch instead"
                        )
                    fh.write(chunk)
        yield str(dest)
