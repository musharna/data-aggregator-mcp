"""Retry and idempotency audit: the same operation twice, a resume after a crash
mid-way, and retry/backoff paths that end in exhaustion.

No test here reaches the network: an upstream is an ``httpx.MockTransport`` or, where
httpx's own handling of the bytes on the wire is the point, a real server on
127.0.0.1; every backoff wait is recorded, not slept. Each test that pins a bug is a strict
``xfail`` whose ``raises=`` names the exact failure the bug produces, so it can only
"pass as expected" for the stated reason; every test also checks the valid path
first (the positive control).
"""

from __future__ import annotations

import asyncio
import gzip
import hashlib
import http.server
import io
import threading
import zipfile
from collections.abc import AsyncIterator, Callable, Iterator
from pathlib import Path

import httpx
import pytest

from data_aggregator_mcp import _http, scholix
from data_aggregator_mcp import fetch as fetch_mod
from data_aggregator_mcp.errors import FetchTooLargeError, UpstreamUnavailableError
from data_aggregator_mcp.models import DataResource, FileEntry

_URL = "https://x.test/r"

# --- shared helpers -------------------------------------------------------------------


@pytest.fixture
def waits(monkeypatch: pytest.MonkeyPatch) -> list[float]:
    """Every delay ``_http`` backs off for, in order; nothing really sleeps."""
    seen: list[float] = []

    async def _record(d: float, *_a: object) -> None:
        seen.append(d)

    monkeypatch.setattr(_http.asyncio, "sleep", _record)
    return seen


Reply = httpx.Response | Exception | Callable[[httpx.Request], httpx.Response]


class _Server:
    """Answers with ``replies`` in turn (the last repeats) and records each request.
    A callable reply builds a fresh response per request (a response whose body must
    be decoded cannot be handed out twice)."""

    def __init__(self, *replies: Reply) -> None:
        self.replies = list(replies)
        self.requests: list[httpx.Request] = []

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        reply = self.replies[min(len(self.requests), len(self.replies)) - 1]
        if isinstance(reply, Exception):
            raise reply
        if callable(reply) and not isinstance(reply, httpx.Response):
            return reply(request)
        return reply

    def client(self) -> httpx.AsyncClient:
        return httpx.AsyncClient(transport=httpx.MockTransport(self))


_GZIP_JSON = {"Content-Encoding": "gzip", "Content-Type": "application/json"}


def _not_gzip(body: bytes) -> Callable[[httpx.Request], httpx.Response]:
    """A 200 labelled gzip whose bytes are not gzip (a proxy that rewrote the body but
    kept the header, or a body cut inside the compressed stream). Handed over as an
    unread stream: ``content=`` would decode it here, in the fake, not in the client."""
    return lambda _req: httpx.Response(200, headers=_GZIP_JSON, stream=httpx.ByteStream(body))


class _Real:
    """A real HTTP/1.1 server on 127.0.0.1 (a thread, real sockets): ``routes`` maps a
    path to ``(status, headers, body)``; ``hits`` records each path asked for. Drives
    httpx's own body decoding over a real connection, not a fake's."""

    def __init__(self) -> None:
        self.routes: dict[str, tuple[int, dict[str, str], bytes]] = {}
        self.hits: list[str] = []
        outer = self

        class Handler(http.server.BaseHTTPRequestHandler):
            def do_GET(self) -> None:  # noqa: N802 - the stdlib's hook name
                outer.hits.append(self.path)
                status, headers, body = outer.routes[self.path]
                self.send_response(status)
                for k, v in {**headers, "Content-Length": str(len(body))}.items():
                    self.send_header(k, v)
                self.end_headers()
                self.wfile.write(body)

            def log_message(self, *_a: object) -> None:
                pass

        self._srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.base = f"http://127.0.0.1:{self._srv.server_port}"
        self._thread = threading.Thread(target=self._srv.serve_forever, daemon=True)

    def client(self) -> httpx.AsyncClient:
        # trust_env=False: a proxy configured in the environment must not carry a
        # request meant for this loopback server.
        return httpx.AsyncClient(trust_env=False)


@pytest.fixture
def real() -> Iterator[_Real]:
    srv = _Real()
    srv._thread.start()
    try:
        yield srv
    finally:
        srv._srv.shutdown()
        srv._srv.server_close()


def _md5(data: bytes) -> str:
    return "md5:" + hashlib.md5(data, usedforsecurity=False).hexdigest()


def _record(*files: FileEntry) -> DataResource:
    return DataResource(
        id="zenodo:1", source="zenodo", kind="dataset", title="t", files=list(files)
    )


def _serving(bodies: dict[str, bytes], seen: list[str]) -> httpx.AsyncClient:
    """A client serving ``bodies`` by URL (404 otherwise), recording each URL asked for."""

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(str(request.url))
        body = bodies.get(str(request.url))
        return httpx.Response(404) if body is None else httpx.Response(200, content=body)

    return httpx.AsyncClient(transport=httpx.MockTransport(handler))


def _parts(root: Path) -> list[Path]:
    """Temp files a download streams into before its verified replace."""
    return sorted(root.rglob(".fetch-*.part"))


# --- _http: one retry budget, ending in exhaustion ------------------------------------


async def test_one_budget_and_one_backoff_cover_every_kind_of_retried_failure(
    waits: list[float],
) -> None:
    """A transport error, a 5xx and an unparseable 200 are three kinds of retried
    failure, and they spend ONE budget of ``max_retries`` tries and ONE doubling
    backoff between them: the third failure ends the call, after waits of 1 and 2 s,
    with the error of the try that ended it (an answered-but-garbled body: not down)."""
    head = (httpx.ConnectError("refused"), httpx.Response(503))

    # Positive control: the same two failures, then a good body, is a success.
    ok = _Server(*head, httpx.Response(200, json={"ok": 1}))
    async with ok.client() as c:
        body = await _http.request_json(c, "GET", _URL, service="svc", expect=dict, max_retries=3)
    assert body == {"ok": 1}
    assert len(ok.requests) == 3
    assert waits == [1.0, 2.0]

    waits.clear()
    bad = _Server(*head, httpx.Response(200, text="{not json"))
    async with bad.client() as c:
        with pytest.raises(UpstreamUnavailableError) as exc:
            await _http.request_json(c, "GET", _URL, service="svc", expect=dict, max_retries=3)
    assert len(bad.requests) == 3
    assert waits == [1.0, 2.0]  # no wait after the last try
    assert str(exc.value) == (
        "[UpstreamUnavailableError] svc returned an unparseable 200 body after 3 tries: "
        "JSONDecodeError('Expecting property name enclosed in double quotes: "
        "line 1 column 2 (char 1)')"
    )
    assert exc.value.down is False


async def test_retry_after_is_capped_and_the_backoff_keeps_doubling_beneath_it(
    waits: list[float],
) -> None:
    """A ``Retry-After`` of an hour waits the 60 s cap, not an hour; the backoff it
    stood in for still doubled, so the next header-less 503 waits 2 s, and a short
    ``Retry-After`` is honoured as asked (2 s, not the 4 s backoff). Four 503s then
    exhaust the budget as an outage."""
    head = (
        httpx.Response(503, headers={"Retry-After": "3600"}),
        httpx.Response(503),
        httpx.Response(503, headers={"Retry-After": "2"}),
    )

    # Positive control: the fourth try answers, so the call succeeds after the same waits.
    ok = _Server(*head, httpx.Response(200, text="fine"))
    async with ok.client() as c:
        resp = await _http.request_with_retry(c, "GET", _URL, service="svc", max_retries=4)
    assert (resp.status_code, resp.text) == (200, "fine")
    assert waits == [60.0, 2.0, 2.0]

    waits.clear()
    down = _Server(*head, httpx.Response(503))
    async with down.client() as c:
        with pytest.raises(UpstreamUnavailableError) as exc:
            await _http.request_with_retry(c, "GET", _URL, service="svc", max_retries=4)
    assert len(down.requests) == 4
    assert waits == [60.0, 2.0, 2.0]
    assert str(exc.value) == "[UpstreamUnavailableError] svc exhausted 4 retries (last HTTP 503)"
    assert exc.value.down is True


@pytest.mark.xfail(
    strict=True,
    raises=httpx.DecodingError,
    reason="_http._retrying catches only TimeoutException/TransportError: a 2xx body that "
    "fails Content-Encoding decoding escapes as raw httpx.DecodingError, never retried "
    "and not a DataAggregatorError",
)
async def test_a_body_that_cannot_be_decoded_is_retried_then_raised_typed(
    waits: list[float], real: _Real
) -> None:
    """``_retrying`` promises a malformed 2xx body is retried, then raised as
    ``UpstreamUnavailableError``. A body whose gzip encoding is corrupt is the most
    malformed body there is, and it is decoded inside ``client.request``, before
    ``parse`` sees it."""
    body = b'{"ok": 1}'
    real.routes["/ok"] = (200, _GZIP_JSON, gzip.compress(body))
    real.routes["/bad"] = (200, _GZIP_JSON, body)  # labelled gzip, sent plain
    async with real.client() as c:
        # Positive control: a well-formed gzip body decodes and parses.
        got = await _http.request_json(c, "GET", real.base + "/ok", service="svc", expect=dict)
        assert got == {"ok": 1}
        with pytest.raises(UpstreamUnavailableError, match=r"^\[UpstreamUnavailableError\] svc "):
            await _http.request_json(
                c, "GET", real.base + "/bad", service="svc", expect=dict, max_retries=2
            )
    assert real.hits == ["/ok", "/bad", "/bad"]  # retried like any malformed body
    assert waits == [1.0]


@pytest.mark.xfail(
    strict=True,
    raises=httpx.TooManyRedirects,
    reason="_http._retrying does not classify httpx.TooManyRedirects: a redirect loop "
    "escapes as a raw httpx error instead of UpstreamUnavailableError",
)
async def test_a_redirect_loop_ends_in_a_typed_error(waits: list[float]) -> None:
    """A redirect loop is the upstream's fault and ends the call like any other
    unusable answer: as a ``DataAggregatorError`` naming the service, which every
    caller's ``except DataAggregatorError`` degrades on."""

    def hop(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/moved":
            return httpx.Response(302, headers={"Location": "/r"})
        if request.url.path == "/loop":
            return httpx.Response(302, headers={"Location": "/loop"})
        return httpx.Response(200, json={"ok": 1})

    async with httpx.AsyncClient(transport=httpx.MockTransport(hop)) as c:
        # Positive control: a single redirect is followed to the answer.
        moved = "https://x.test/moved"
        assert await _http.request_json(c, "GET", moved, service="svc", expect=dict) == {"ok": 1}
        with pytest.raises(UpstreamUnavailableError, match=r"^\[UpstreamUnavailableError\] svc "):
            await _http.request_json(c, "GET", "https://x.test/loop", service="svc", expect=dict)


@pytest.mark.xfail(
    strict=True,
    raises=httpx.DecodingError,
    reason="scholix.links_for degrades only on DataAggregatorError, and _http lets "
    "httpx.DecodingError through, so a garbled ScholeXplorer answer sinks the resolve "
    "the links only enrich",
)
async def test_scholix_links_degrade_on_a_garbled_answer_as_on_an_outage(
    waits: list[float],
) -> None:
    """What the leak above does to a caller: Scholix links are enrichment, so an
    exhausted ScholeXplorer degrades to no links plus the reason (positive control),
    and a garbled answer must degrade the same way rather than raise out of
    ``openaire.resolve``."""
    down = _Server(httpx.Response(503))
    async with down.client() as c:
        links, why = await scholix.links_for(c, "10.1/x")
    assert links == []
    assert why == (
        "ScholeXplorer lookup failed (UpstreamUnavailableError: [UpstreamUnavailableError] "
        "ScholeXplorer exhausted 3 retries (last HTTP 503)); data links unknown"
    )
    assert len(down.requests) == 3

    garbled = _Server(_not_gzip(b'{"result": []}'))
    async with garbled.client() as c:
        links, why = await scholix.links_for(c, "10.1/x")
    assert links == []
    assert why is not None and why.startswith(
        "ScholeXplorer lookup failed (UpstreamUnavailableError: "
    )


# --- fetch: the same fetch twice ------------------------------------------------------


async def test_the_same_fetch_twice_downloads_once_and_answers_the_same_paths(
    tmp_path: Path,
) -> None:
    """The second run of an identical fetch asks the network for nothing, reports
    every file resumed with zero bytes written, returns the same paths, leaves the
    bytes and the provenance sidecar as the first run wrote them, and leaves no temp
    file behind. One file is verified by checksum, one by size (both resume signals)."""
    a, b = b"alpha,beta\n1,2\n", b"\x00\x01binary\x02"
    r = _record(
        FileEntry(name="a.csv", url="https://h/a.csv", checksum=_md5(a)),
        FileEntry(name="sub/b.bin", url="https://h/b.bin", size=len(b)),
    )
    seen: list[str] = []
    async with _serving({"https://h/a.csv": a, "https://h/b.bin": b}, seen) as client:
        first = await fetch_mod.fetch_files(client, r, dest=str(tmp_path))
        target = tmp_path / "zenodo" / "1"
        sidecar = (target / ".dataresource.json").read_text()
        second = await fetch_mod.fetch_files(client, r, dest=str(tmp_path))

    # Positive control: the first run really downloaded both.
    assert (first.bytes, first.resumed) == (len(a) + len(b), [])
    assert sorted(seen) == ["https://h/a.csv", "https://h/b.bin"]
    assert first.paths == [str(target / "a.csv"), str(target / "sub" / "b.bin")]

    assert (second.bytes, second.resumed) == (0, ["a.csv", "sub/b.bin"])
    assert second.paths == first.paths
    assert len(seen) == 2  # the second run requested nothing
    assert (target / "a.csv").read_bytes() == a
    assert (target / "sub" / "b.bin").read_bytes() == b
    assert (target / ".dataresource.json").read_text() == sidecar
    assert _parts(tmp_path) == []


# --- fetch: resume after a crash mid-way ----------------------------------------------


class _DiesMidBody(httpx.AsyncByteStream):
    """Sends ``first``, waits (bounded) until ``until`` exists on disk, then drops the
    connection mid-body: the sibling download has finished before this one fails, so
    which file survives the crash is deterministic."""

    def __init__(self, first: bytes, until: Path) -> None:
        self.first = first
        self.until = until

    async def __aiter__(self) -> AsyncIterator[bytes]:
        yield self.first
        for _ in range(10_000):
            if self.until.exists():
                break
            await asyncio.sleep(0)  # yield to the sibling task; no wall-clock wait
        raise httpx.RemoteProtocolError("peer closed connection without sending complete body")


async def test_a_fetch_that_died_mid_way_resumes_with_only_the_unfinished_file(
    tmp_path: Path,
) -> None:
    """Run 1: one file completes, the other's connection drops mid-body. The fetch
    fails loud as an outage, the finished file stays, the broken one leaves neither a
    file nor a temp part. Run 2 against a healthy upstream asks only for the file
    that did not finish, and resumes the one that did."""
    good, big = b"done,1\n", b"B" * 4096
    good_url, big_url = "https://h/good.csv", "https://h/big.bin"
    r = _record(
        FileEntry(name="good.csv", url=good_url, checksum=_md5(good)),
        FileEntry(name="big.bin", url=big_url, size=len(big)),
    )
    target = tmp_path / "zenodo" / "1"

    def crashing(request: httpx.Request) -> httpx.Response:
        if str(request.url) == good_url:
            return httpx.Response(200, content=good)
        return httpx.Response(200, stream=_DiesMidBody(big[:100], target / "good.csv"))

    async with httpx.AsyncClient(transport=httpx.MockTransport(crashing)) as client:
        with pytest.raises(UpstreamUnavailableError) as exc:
            await fetch_mod.fetch_files(client, r, dest=str(tmp_path))
    assert str(exc.value) == (
        "[UpstreamUnavailableError] fetch big.bin transport failure: "
        "RemoteProtocolError('peer closed connection without sending complete body')"
    )
    assert exc.value.down is True
    assert (target / "good.csv").read_bytes() == good
    assert not (target / "big.bin").exists()
    assert _parts(tmp_path) == []

    seen: list[str] = []
    async with _serving({good_url: good, big_url: big}, seen) as client:
        out = await fetch_mod.fetch_files(client, r, dest=str(tmp_path))
    assert seen == [big_url]
    assert (out.resumed, out.bytes) == (["good.csv"], len(big))
    assert out.paths == [str(target / "big.bin"), str(target / "good.csv")]
    assert (target / "big.bin").read_bytes() == big
    assert _parts(tmp_path) == []


@pytest.mark.xfail(
    strict=True,
    raises=FetchTooLargeError,
    reason="fetch_files' declared-size pre-check counts files already verified on disk, "
    "so resuming an over-max_bytes fetch is refused although only the missing file "
    "would be downloaded (and force=true re-downloads everything)",
)
async def test_resuming_charges_max_bytes_only_for_the_files_still_to_download(
    tmp_path: Path,
) -> None:
    """The byte budget a fetch enforces while streaming (``_Budget``) charges only what
    it downloads: a resumed file costs nothing. The early refusal on declared sizes
    must refuse no fetch that budget would allow. Here one of two 64-byte files is
    already verified on disk, and ``max_bytes`` covers the one still missing."""
    a, b = b"a" * 64, b"b" * 64
    a_url, b_url = "https://h/a.bin", "https://h/b.bin"
    r = _record(
        FileEntry(name="a.bin", url=a_url, size=len(a), checksum=_md5(a)),
        FileEntry(name="b.bin", url=b_url, size=len(b), checksum=_md5(b)),
    )

    def crashed_after_a(dest: Path) -> None:
        (dest / "zenodo" / "1").mkdir(parents=True)
        (dest / "zenodo" / "1" / "a.bin").write_bytes(a)

    # Positive control: with max_bytes covering both, the resume downloads only b.
    roomy = tmp_path / "roomy"
    crashed_after_a(roomy)
    seen: list[str] = []
    async with _serving({a_url: a, b_url: b}, seen) as client:
        out = await fetch_mod.fetch_files(client, r, dest=str(roomy), max_bytes=128)
    assert (seen, out.resumed, out.bytes) == ([b_url], ["a.bin"], 64)

    tight = tmp_path / "tight"
    crashed_after_a(tight)
    seen.clear()
    async with _serving({a_url: a, b_url: b}, seen) as client:
        out = await fetch_mod.fetch_files(client, r, dest=str(tight), max_bytes=64)
    assert (seen, out.resumed, out.bytes) == ([b_url], ["a.bin"], 64)
    assert (tight / "zenodo" / "1" / "b.bin").read_bytes() == b


def _zip(members: dict[str, bytes]) -> bytes:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        for name, data in members.items():
            zf.writestr(name, data)
    return buf.getvalue()


@pytest.mark.xfail(
    strict=True,
    raises=AssertionError,
    reason="archive.extract_archive unlinks every member it opened when it fails, "
    "including members a previous fetch extracted, so a refused re-extraction on "
    "resume deletes files the earlier run produced",
)
async def test_a_refused_re_extraction_leaves_the_earlier_runs_files(tmp_path: Path) -> None:
    """Run 1 fetches and extracts an archive. A re-run resumes the verified archive and
    re-extracts it (positive control: the members come back byte-identical, nothing is
    downloaded). A re-run whose ``max_bytes`` is too small for the extraction is
    refused, rightly; but the files run 1 extracted must still be there, as a failed
    re-download already leaves the earlier download (``fetch._download_one``)."""
    a, b = b"x" * 1000, b"y" * 1000
    bundle = _zip({"a.csv": a, "b.csv": b})
    url = "https://h/bundle.zip"
    r = _record(FileEntry(name="bundle.zip", url=url, size=len(bundle), checksum=_md5(bundle)))
    target = tmp_path / "zenodo" / "1"
    seen: list[str] = []
    async with _serving({url: bundle}, seen) as client:
        first = await fetch_mod.fetch_files(
            client, r, dest=str(tmp_path), extract=True, max_bytes=10_000
        )
        again = await fetch_mod.fetch_files(
            client, r, dest=str(tmp_path), extract=True, max_bytes=10_000
        )
        assert seen == [url]  # the re-run resumed the archive
        assert (
            first.paths
            == again.paths
            == sorted(str(target / n) for n in ("a.csv", "b.csv", "bundle.zip"))
        )
        assert again.resumed == ["bundle.zip"]
        assert ((target / "a.csv").read_bytes(), (target / "b.csv").read_bytes()) == (a, b)

        # The archive (declared size well under 1,500) passes the pre-check; its
        # 2,000 extracted bytes do not.
        with pytest.raises(FetchTooLargeError) as exc:
            await fetch_mod.fetch_files(client, r, dest=str(tmp_path), extract=True, max_bytes=1500)
    assert str(exc.value) == (
        "[FetchTooLargeError] extracted size exceeds max_bytes=1500 for bundle.zip"
    )
    assert (target / "bundle.zip").read_bytes() == bundle
    assert (target / "a.csv").exists(), "run 1's extracted a.csv was deleted by the refusal"
    assert ((target / "a.csv").read_bytes(), (target / "b.csv").read_bytes()) == (a, b)


@pytest.mark.xfail(
    strict=True,
    raises=httpx.DecodingError,
    reason="fetch._download_one maps only TimeoutException/TransportError, so a download "
    "whose Content-Encoding body cannot be decoded escapes as raw httpx.DecodingError, "
    "not UpstreamUnavailableError",
)
async def test_a_download_that_cannot_be_decoded_fails_typed_and_leaves_no_part(
    tmp_path: Path, real: _Real
) -> None:
    """Every fetch failure is a ``DataAggregatorError`` (``errors.py``: "callers keep
    one except catch-all"), with ``down`` telling an unreachable host from an unusable
    answer. A gzip-labelled body that is not gzip is an unusable answer. Served over a
    real socket, so the decoding that fails is httpx's own."""
    data = b"col\n1\n"
    real.routes["/ok.csv"] = (200, {"Content-Encoding": "gzip"}, gzip.compress(data))
    real.routes["/bad.csv"] = (200, {"Content-Encoding": "gzip"}, data)

    def one(path: str) -> DataResource:
        return _record(FileEntry(name="d.csv", url=real.base + path, checksum=_md5(data)))

    async with real.client() as client:
        # Positive control: a well-formed gzip body is decoded and verified against
        # the checksum of the decoded bytes.
        out = await fetch_mod.fetch_files(client, one("/ok.csv"), dest=str(tmp_path / "ok"))
        assert (tmp_path / "ok" / "zenodo" / "1" / "d.csv").read_bytes() == data
        assert out.bytes == len(data)

        bad_dir = tmp_path / "bad"
        try:
            with pytest.raises(UpstreamUnavailableError, match=r"^\[UpstreamUnavailableError\] "):
                await fetch_mod.fetch_files(client, one("/bad.csv"), dest=str(bad_dir))
        finally:
            # Holds on the old code too: the partial is cleaned whatever escapes.
            assert _parts(tmp_path) == []
            assert not (bad_dir / "zenodo" / "1" / "d.csv").exists()
    assert real.hits == ["/ok.csv", "/bad.csv"]
