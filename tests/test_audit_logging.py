"""Logging audit: what reaches the log on success and failure, and that no secret or
personal datum (an API key, a contact email) does.

Every test is offline: NCBI, idconv and Unpaywall answers are served by pytest-httpx;
the two tests that need httpx's real transport (the h11 header check, a refused
connect) talk to a socket on 127.0.0.1; and the two that need the process's own
logging configuration run the real CLI in a subprocess (one serves on 127.0.0.1, the
other answers its requests in-process). Each test that records a bug is a strict xfail
whose reason names the leak; its positive control (the legitimate path, run first in
the same test) still has to pass for the test to reach the failing assertion.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import socket
import subprocess
import sys
import threading
from collections.abc import AsyncIterator

import httpx
import pytest
from mcp import types
from pytest_httpx import HTTPXMock

from data_aggregator_mcp import _eutils, _http, datagov, fulltext, idconv, pubmed, server
from data_aggregator_mcp.errors import RateLimitError

# A real NCBI key is 36 hex characters; this one is shaped like it so a redaction keyed
# on length or charset is exercised, and it is unique enough not to appear by accident.
NCBI_KEY = "0123456789abcdef0123456789abcdef0a1b"
EMAIL = "audit.person@example.org"
EUTILS = _eutils.BASE_URL
PKG = "data_aggregator_mcp"  # the package logger; httpx logs its own request lines


def _call(name: str, arguments: dict) -> types.CallToolRequestParams:
    return types.CallToolRequestParams(name=name, arguments=arguments)


def _messages(caplog: pytest.LogCaptureFixture) -> list[str]:
    return [r.getMessage() for r in caplog.records]


def _ncbi_key_invalid(key: str) -> str:
    """NCBI's answer to a request carrying a key it does not accept: HTTP 400 with the
    key echoed back under ``api-key`` (the rate-limit answer echoes it the same way).
    Served as text, byte for byte: a ``json=`` mock is serialized by whichever httpx is
    installed, and httpx < 0.28 puts a space after every colon, 0.28 does not."""
    return f'{{"error":"API key invalid","api-key":"{key}","type":"invalid","status":"unknown"}}'


@pytest.fixture
def no_backoff(monkeypatch: pytest.MonkeyPatch) -> None:
    """Make ``_http``'s retry backoff instant (this file has no live tests)."""

    async def instant(_seconds: float) -> None:
        return None

    monkeypatch.setattr(_http.asyncio, "sleep", instant)


# --- NCBI_API_KEY ---------------------------------------------------------------------


@pytest.mark.xfail(
    strict=True,
    reason="NCBI_API_KEY echoed in an NCBI 400 body is quoted unredacted into the "
    "error text and the server's 'tool ... failed' warning",
)
async def test_an_ncbi_error_echoing_the_api_key_is_logged_without_it(
    httpx_mock: HTTPXMock, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    monkeypatch.setenv("NCBI_API_KEY", NCBI_KEY)
    # Positive control: the key is in play (sent on the request) and a good answer
    # logs nothing.
    httpx_mock.add_response(
        url=f"{EUTILS}/esearch.fcgi?db=pubmed&term=x&retmax=1&retmode=json&api_key={NCBI_KEY}",
        json={"esearchresult": {"count": "1", "idlist": ["7"]}},
    )
    with caplog.at_level(logging.DEBUG, logger=PKG):
        async with httpx.AsyncClient() as client:
            assert await _eutils.esearch(client, "pubmed", "x", retmax=1) == (1, ["7"])
    assert _messages(caplog) == []

    # The failure: NCBI refuses the key and echoes it.
    httpx_mock.add_response(
        url=f"{EUTILS}/esummary.fcgi?db=pubmed&id=7&version=2.0&retmode=json&api_key={NCBI_KEY}",
        status_code=400,
        text=_ncbi_key_invalid(NCBI_KEY),
    )
    with caplog.at_level(logging.WARNING, logger=server.logger.name):
        out = await server._call_tool(None, _call("resolve", {"id": "pubmed:7"}))
    assert out.is_error is True
    (logged,) = _messages(caplog)
    # The failure is logged with its context: tool, error class, service, status.
    prefix = (
        "tool resolve failed: UpstreamUnavailableError: [UpstreamUnavailableError] "
        "NCBI esummary (pubmed) → HTTP 400: "
    )
    assert logged.startswith(prefix), logged
    assert '"error":"API key invalid"' in logged
    # ...and not the key, in the log or in the text the client is sent.
    assert NCBI_KEY not in logged
    assert NCBI_KEY not in out.content[0].text


@pytest.mark.xfail(
    strict=True,
    reason="NCBI_API_KEY echoed in an efetch 400 body reaches pubmed's "
    "'abstract fetch failed' warning and the record's errors unredacted",
)
async def test_a_pubmed_abstract_failure_echoing_the_api_key_is_logged_without_it(
    httpx_mock: HTTPXMock, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    monkeypatch.setenv("NCBI_API_KEY", NCBI_KEY)
    url = f"{EUTILS}/efetch.fcgi?db=pubmed&id=7&retmode=xml&api_key={NCBI_KEY}"
    # Positive control: a good abstract is read, nothing logged.
    httpx_mock.add_response(
        url=url,
        text="<PubmedArticleSet><AbstractText>Rice grows.</AbstractText></PubmedArticleSet>",
    )
    with caplog.at_level(logging.DEBUG, logger=PKG):
        async with httpx.AsyncClient() as client:
            assert await pubmed._abstract_for(client, "7") == ("Rice grows.", None)
    assert _messages(caplog) == []

    httpx_mock.add_response(
        url=url,
        status_code=400,
        text=_ncbi_key_invalid(NCBI_KEY),
    )
    with caplog.at_level(logging.WARNING, logger=pubmed.logger.name):
        async with httpx.AsyncClient() as client:
            abstract, reason = await pubmed._abstract_for(client, "7")
    assert abstract is None
    assert reason is not None
    assert reason.startswith(
        "NCBI efetch (abstract) failed: UpstreamUnavailableError: [UpstreamUnavailableError] "
        "NCBI efetch (pubmed) → HTTP 400: "
    ), reason
    (logged,) = _messages(caplog)
    assert logged.startswith("pubmed abstract fetch failed for '7': UpstreamUnavailableError("), (
        logged
    )
    assert NCBI_KEY not in logged
    assert NCBI_KEY not in reason


async def test_an_ncbi_rate_limit_answer_echoing_the_key_is_not_quoted(
    httpx_mock: HTTPXMock,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    no_backoff: None,
) -> None:
    """NCBI's 429 also echoes ``api-key``. The 429 error names the status and the retry
    count only, so the echoed key stays out of it; this pins that, beside a success."""
    monkeypatch.setenv("NCBI_API_KEY", NCBI_KEY)
    url = f"{EUTILS}/esearch.fcgi?db=pubmed&term=x&retmax=1&retmode=json&api_key={NCBI_KEY}"
    # Positive control: the keyed request answered 200 is a result, nothing logged.
    httpx_mock.add_response(url=url, json={"esearchresult": {"count": "1", "idlist": ["7"]}})
    with caplog.at_level(logging.DEBUG, logger=PKG):
        async with httpx.AsyncClient() as client:
            assert await _eutils.esearch(client, "pubmed", "x", retmax=1) == (1, ["7"])
    assert _messages(caplog) == []

    throttled = {"error": "API rate limit exceeded", "api-key": NCBI_KEY, "count": "11"}
    for _ in range(3):
        httpx_mock.add_response(url=url, status_code=429, json=throttled)
    with caplog.at_level(logging.DEBUG, logger=PKG):
        async with httpx.AsyncClient() as client:
            with pytest.raises(RateLimitError) as exc:
                await _eutils.esearch(client, "pubmed", "x", retmax=1)
    assert str(exc.value) == (
        "[RateLimitError] NCBI esearch (pubmed) exhausted 3 retries (HTTP 429)"
    )
    assert _messages(caplog) == []  # _eutils itself logs nothing; its caller does
    assert len(httpx_mock.get_requests(url=httpx.URL(url))) == 4  # 1 + 3 tries


# --- DATA_GOV_API_KEY -----------------------------------------------------------------


@contextlib.asynccontextmanager
async def _local_http(status: int, body: bytes) -> AsyncIterator[tuple[str, list[bytes]]]:
    """A one-shot HTTP/1.1 server on 127.0.0.1 answering every request with ``status``
    and ``body``; yields its base URL and the raw request heads it received."""
    heads: list[bytes] = []

    async def handle(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        try:
            heads.append(await reader.readuntil(b"\r\n\r\n"))
        except (asyncio.IncompleteReadError, ConnectionError):
            writer.close()
            return
        writer.write(
            b"HTTP/1.1 %d X\r\nContent-Type: application/json\r\nContent-Length: %d\r\n"
            b"Connection: close\r\n\r\n%s" % (status, len(body), body)
        )
        await writer.drain()
        writer.close()

    srv = await asyncio.start_server(handle, "127.0.0.1", 0)
    port = srv.sockets[0].getsockname()[1]
    try:
        yield f"http://127.0.0.1:{port}", heads
    finally:
        srv.close()
        await srv.wait_closed()


@pytest.mark.xfail(
    strict=True,
    reason="a DATA_GOV_API_KEY ending in a newline makes h11 raise a LocalProtocolError "
    "quoting the header value, which _http puts in the error text and the server logs",
)
async def test_a_data_gov_key_with_a_trailing_newline_is_not_logged(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture, no_backoff: None
) -> None:
    key = "dgk-audit-0123456789abcdefghijklmnopqrstuv"
    async with _local_http(404, b'{"results": []}') as (base, heads):
        monkeypatch.setattr(datagov, "GATEWAY", base)
        # Positive control: a clean key reaches the gateway in its header, and the
        # gateway's "no such dataset" is logged by name, without the key.
        monkeypatch.setenv("DATA_GOV_API_KEY", key)
        with caplog.at_level(logging.WARNING, logger=server.logger.name):
            out = await server._call_tool(None, _call("resolve", {"id": "datagov:nope"}))
        assert out.is_error is True
        assert out.content[0].text == "[NotFoundError] data.gov has no dataset 'nope'"
        assert _messages(caplog) == [
            "tool resolve failed: NotFoundError: [NotFoundError] data.gov has no dataset 'nope'"
        ]
        assert len(heads) == 1
        assert f"\r\nx-api-key: {key}\r\n".encode() in heads[0].lower()
        caplog.clear()

        # The failure: the same key as a secrets file often holds it, newline-ended.
        monkeypatch.setenv("DATA_GOV_API_KEY", key + "\n")
        with caplog.at_level(logging.WARNING, logger=server.logger.name):
            out = await server._call_tool(None, _call("resolve", {"id": "datagov:nope"}))
    assert out.is_error is True
    # One failure line for the call, whatever the fix makes of the key (strip it and the
    # gateway's 404 comes back, or refuse it before any request); today it is
    # "... data.gov resolve unreachable after 3 tries: LocalProtocolError(<the key>)".
    (logged,) = _messages(caplog)
    assert logged.startswith("tool resolve failed: "), logged
    assert key not in logged
    assert key not in out.content[0].text


# --- contact email (NCBI_EMAIL / UNPAYWALL_EMAIL) ------------------------------------


def _idconv_request_echo(email: str) -> str:
    # idconv echoes the query it was asked in a top-level ``request`` field.
    return f"ids=10.9/x;format=json;tool={idconv.TOOL};email={email}"


@pytest.mark.xfail(
    strict=True,
    reason="idconv's echoed 'request' (holding NCBI_EMAIL) is quoted unredacted by "
    "_check_records into the 'idconv failed' warning and the returned reason",
)
async def test_an_idconv_failure_quoting_its_request_does_not_log_the_email(
    httpx_mock: HTTPXMock,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    no_backoff: None,
) -> None:
    monkeypatch.setenv("NCBI_EMAIL", EMAIL)
    url = httpx.URL(
        idconv.BASE_URL,
        params={"ids": "10.9/x", "format": "json", "tool": idconv.TOOL, "email": EMAIL},
    )
    # Positive control: a good answer (echoing the request, email included) converts.
    httpx_mock.add_response(
        url=url,
        json={
            "status": "ok",
            "request": _idconv_request_echo(EMAIL),
            "records": [{"doi": "10.9/x", "pmid": 1, "pmcid": "PMC1"}],
        },
    )
    with caplog.at_level(logging.DEBUG, logger=PKG):
        async with httpx.AsyncClient() as client:
            assert await idconv.identifiers_for(client, "10.9/x") == (
                {"doi": "10.9/x", "pmid": "1", "pmcid": "PMC1"},
                None,
            )
    assert _messages(caplog) == []

    # The failure: an answer with no record, quoted by the check, three times.
    bad = {
        "status": "error",
        "request": _idconv_request_echo(EMAIL),
        "message": "internal error",
    }
    for _ in range(3):
        httpx_mock.add_response(url=url, json=bad)
    with caplog.at_level(logging.WARNING, logger=idconv.logger.name):
        async with httpx.AsyncClient() as client:
            ids, reason = await idconv.identifiers_for(client, "10.9/x")
    assert ids == {}
    assert reason is not None
    assert reason.startswith(
        "NCBI idconv lookup failed: UpstreamUnavailableError: [UpstreamUnavailableError] "
        "NCBI idconv returned an unparseable 200 body after 3 tries: "
    ), reason
    (logged,) = _messages(caplog)
    assert logged.startswith("idconv failed for '10.9/x': UpstreamUnavailableError("), logged
    assert EMAIL not in logged
    assert EMAIL not in reason


def _closed_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


@pytest.mark.httpx_mock(should_mock=lambda request: request.url.host != "127.0.0.1")
async def test_an_unreachable_unpaywall_is_logged_without_the_contact_email(
    httpx_mock: HTTPXMock,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    no_backoff: None,
) -> None:
    """The email rides in Unpaywall's query string. A refused connect (httpx's real
    transport, a closed local port) is logged by DOI and error class, not by URL."""
    monkeypatch.setenv("UNPAYWALL_EMAIL", EMAIL)
    # Positive control: an OA answer gives its PDF and logs nothing; the email is sent.
    pdf = "https://pub.example/x.pdf"
    httpx_mock.add_response(
        url=httpx.URL(f"{fulltext.UNPAYWALL_BASE}/10.9/x", params={"email": EMAIL}),
        json={"is_oa": True, "best_oa_location": {"url_for_pdf": pdf, "license": "cc-by"}},
    )
    with caplog.at_level(logging.DEBUG, logger=PKG):
        async with httpx.AsyncClient() as client:
            ft = await fulltext._unpaywall(client, "10.9/x")
    assert ft.file is not None
    assert (ft.file.url, ft.access, ft.license, ft.error) == (pdf, "open", "cc-by", None)
    assert _messages(caplog) == []

    port = _closed_port()
    monkeypatch.setattr(fulltext, "UNPAYWALL_BASE", f"http://127.0.0.1:{port}/v2")
    with caplog.at_level(logging.WARNING, logger=fulltext.logger.name):
        async with httpx.AsyncClient() as client:  # 127.0.0.1 is not mocked (marker)
            ft = await fulltext._unpaywall(client, "10.9/x")
    assert ft.file is None
    assert ft.error is not None
    assert ft.error.startswith(
        "Unpaywall lookup failed: UpstreamUnavailableError: [UpstreamUnavailableError] "
        "Unpaywall unreachable after 3 tries: ConnectError("
    ), ft.error
    (logged,) = _messages(caplog)
    assert logged.startswith(
        "Unpaywall lookup failed for '10.9/x': UpstreamUnavailableError("
        '"Unpaywall unreachable after 3 tries: ConnectError('
    ), logged
    assert EMAIL not in logged
    assert EMAIL not in ft.error


# --- what a real run prints (subprocess: the process's own logging configuration) ----

# Run as ``python -c``: serve a search for "x" in the omics source with every outbound
# request answered in-process by an empty NCBI esearch (no socket is opened), and write
# the URLs requested to argv[1]. The server's own CLI and logging setup are untouched.
_SEARCH_WITH_FAKE_NCBI = """
import json, sys
import httpx

seen = []

async def answer(self, request):
    seen.append(str(request.url))
    return httpx.Response(200, json={"esearchresult": {"count": "0", "idlist": []}})

httpx.AsyncHTTPTransport.handle_async_request = answer
from data_aggregator_mcp import server
try:
    server.main(["search", "x", "--sources", "omics"])
finally:
    with open(sys.argv[1], "w") as out:
        json.dump(seen, out)
"""


def test_a_real_search_prints_package_warnings_but_no_request_url(
    tmp_path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """httpx logs every request's full URL at INFO, and NCBI's key and the contact email
    ride in query strings. A real run leaves logging unconfigured, so a package WARNING
    reaches stderr (positive control) and httpx's INFO request line does not. A change
    that turns logging on at INFO for the startup line must keep httpx below it."""
    monkeypatch.setenv("NCBI_API_KEY", NCBI_KEY)
    monkeypatch.setenv("NCBI_EMAIL", EMAIL)
    monkeypatch.setenv("CACHE_TTL_SECONDS", "bogus")  # a WARNING logged at import
    urls = tmp_path / "urls.json"
    run = subprocess.run(
        [sys.executable, "-c", _SEARCH_WITH_FAKE_NCBI, str(urls)],
        capture_output=True,
        text=True,
        timeout=120,
        cwd=tmp_path,
        check=False,
    )
    assert (run.returncode, run.stdout) == (0, "[]\n"), run.stderr
    sent = json.loads(urls.read_text())
    assert sent  # the search did ask NCBI, with the key on every request
    assert all(u.startswith(f"{EUTILS}/esearch.fcgi?") for u in sent), sent
    assert all(f"api_key={NCBI_KEY}" in u for u in sent), sent
    assert run.stderr.splitlines() == [
        "CACHE_TTL_SECONDS='bogus' is not a number of seconds; using 3600"
    ]
    assert NCBI_KEY not in run.stderr
    assert "HTTP Request:" not in run.stderr


@pytest.mark.xfail(
    strict=True,
    reason="serve_http logs its startup line (bind address, allowed hosts, DNS-rebinding "
    "state) at INFO and nothing configures logging, so a real run never prints it",
)
def test_the_http_startup_line_reaches_stderr_in_a_real_run(tmp_path) -> None:
    port = _closed_port()
    proc = subprocess.Popen(
        [sys.executable, "-m", "data_aggregator_mcp", "--transport", "http", "--port", str(port)],
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.PIPE,
        text=True,
        cwd=tmp_path,
    )
    watchdog = threading.Timer(60, proc.kill)  # bounds a hung start; not a wait
    watchdog.start()
    lines: list[str] = []
    try:
        assert proc.stderr is not None
        for line in proc.stderr:  # ends at EOF if the server dies
            lines.append(line.rstrip("\n"))
            if "Uvicorn running on" in line:
                break
        proc.terminate()
        _, rest = proc.communicate(timeout=30)
        lines.extend(rest.splitlines())
    finally:
        watchdog.cancel()
        proc.kill()
        proc.wait()
    # Positive control: the server started on the port asked, and stderr is captured.
    assert lines[0] == (
        "data-aggregator-mcp: serving over HTTP — note that fetch() writes to this "
        "server's filesystem, not the client's."
    ), lines
    assert any(
        line.endswith(f"Uvicorn running on http://127.0.0.1:{port} (Press CTRL+C to quit)")
        for line in lines
    ), lines
    startup = (
        f"data-aggregator-mcp streamable HTTP on http://127.0.0.1:{port}/mcp "
        f"(dns_rebinding_protection=on, allowed_hosts=['127.0.0.1:{port}', "
        f"'localhost:{port}', '[::1]:{port}'], stateless=False)"
    )
    assert any(line.endswith(startup) for line in lines), lines
