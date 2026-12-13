"""Streamable HTTP transport — security-settings unit tests + a real-execution check.

The unit tests below pin the fail-loud allowlist policy. They are NOT sufficient on
their own: a synthetic Starlette app can pass every one of them while the packaged
entry point fails to serve. ``test_entrypoint_serves_over_streamable_http`` closes
that gap by launching the real console script on a real port and driving a real MCP
initialize + list_tools handshake, mirroring the stdio check in
``test_entrypoint_smoke.py``. Between the two, the in-process tests drive the app
``build_app`` returns, which is the only place a mutant of it can be seen.
"""

from __future__ import annotations

import contextlib
import json
import logging
import socket
import subprocess
import sys
import time
from collections.abc import AsyncIterator, Generator
from typing import Any

import httpx
import pytest
from mcp import ClientSession
from mcp.client.streamable_http import streamable_http_client
from mcp.server.streamable_http_manager import StreamableHTTPSessionManager
from mcp.server.transport_security import TransportSecuritySettings
from starlette.applications import Starlette

from data_aggregator_mcp import __version__, http_transport
from data_aggregator_mcp.errors import ValidationError

EXPECTED_TOOLS = {"search", "resolve", "fetch", "list_sources", "operate", "relate"}


def _free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1])


# --------------------------------------------------------------------------
# Security policy
# --------------------------------------------------------------------------


def test_loopback_derives_allowlist_without_configuration() -> None:
    settings = http_transport.build_security_settings("127.0.0.1", 8000)
    assert settings.enable_dns_rebinding_protection is True
    assert settings.allowed_hosts == ["127.0.0.1:8000", "localhost:8000", "[::1]:8000"]
    # Origins are derived for browser clients over both schemes.
    assert "http://127.0.0.1:8000" in settings.allowed_origins
    assert "https://localhost:8000" in settings.allowed_origins


@pytest.mark.parametrize("host", ["localhost", "::1", "127.0.0.53"])
def test_loopback_forms_all_auto_derive(host: str) -> None:
    assert http_transport.build_security_settings(host, 1234).allowed_hosts


@pytest.mark.parametrize("host", ["0.0.0.0", "192.168.1.10", "10.0.0.5", "mcp.example.com"])
def test_non_loopback_without_allowlist_fails_loud(host: str) -> None:
    # The whole point of the transport: refuse to guess a Host allowlist off
    # loopback rather than silently serving a rebinding-vulnerable endpoint.
    with pytest.raises(ValidationError) as exc:
        http_transport.build_security_settings(host, 8000)
    assert "--allow-host" in str(exc.value)


def test_non_loopback_with_explicit_allowlist_is_accepted() -> None:
    settings = http_transport.build_security_settings(
        "0.0.0.0", 8000, allow_hosts=["mcp.example.com:8000"]
    )
    assert settings.allowed_hosts == ["mcp.example.com:8000"]
    assert settings.enable_dns_rebinding_protection is True


def test_unparseable_hostname_is_treated_as_non_loopback() -> None:
    # Fail-safe direction: anything we cannot prove is local demands an allowlist.
    assert http_transport._is_loopback("not-an-ip") is False


@pytest.mark.parametrize(
    ("host", "loopback"),
    [
        # A bracketed IPv6 literal, as a URL writes it, is the address inside.
        ("[::1]", True),
        ("[127.0.0.1]", True),
        ("127.0.0.1", True),
        ("::1", True),
        # Only the brackets are taken off: padding or letters around a loopback
        # address make a string that is not an address, so it is not loopback (#88).
        (" 127.0.0.1", False),
        ("127.0.0.1 ", False),
        ("X127.0.0.1", False),
        ("::1X", False),
        ("[::2]", False),
    ],
)
def test_is_loopback_strips_only_the_brackets(host: str, loopback: bool) -> None:
    assert http_transport._is_loopback(host) is loopback


def test_explicit_origins_are_not_overridden() -> None:
    settings = http_transport.build_security_settings(
        "127.0.0.1", 8000, allow_origins=["https://app.example.com"]
    )
    assert settings.allowed_origins == ["https://app.example.com"]


def test_dns_rebinding_protection_is_never_disabled() -> None:
    # Regression guard for GHSA-vj7q-gjh5-988w / GHSA-jpw9-pfvf-9f58: the SDK
    # middleware silently disables protection when handed None, so every path
    # out of build_security_settings must return it enabled.
    for kwargs in ({}, {"allow_hosts": ["h:1"]}, {"allow_origins": ["https://o"]}):
        settings = http_transport.build_security_settings("127.0.0.1", 1, **kwargs)  # type: ignore[arg-type]
        assert settings.enable_dns_rebinding_protection is True


def test_protection_is_switched_on_by_us_not_by_the_sdk_default(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The SDK defaults ``enable_dns_rebinding_protection`` to True today, so a settings
    object built without naming it reads as protected too: dropping the argument survived
    the nightly (#88). Against a settings class whose default is off, every path must still
    come back on, with the whole allowlists it derives."""

    class OffByDefault(TransportSecuritySettings):
        enable_dns_rebinding_protection: bool = False

    assert OffByDefault().enable_dns_rebinding_protection is False  # the probe is real
    monkeypatch.setattr(http_transport, "TransportSecuritySettings", OffByDefault)
    assert http_transport.build_security_settings("127.0.0.1", 8000) == OffByDefault(
        enable_dns_rebinding_protection=True,
        allowed_hosts=["127.0.0.1:8000", "localhost:8000", "[::1]:8000"],
        allowed_origins=[
            "http://127.0.0.1:8000",
            "http://localhost:8000",
            "http://[::1]:8000",
            "https://127.0.0.1:8000",
            "https://localhost:8000",
            "https://[::1]:8000",
        ],
    )
    assert http_transport.build_security_settings(
        "0.0.0.0", 8000, ["mcp.example.com:8000"], ["https://app.example.com"]
    ) == OffByDefault(
        enable_dns_rebinding_protection=True,
        allowed_hosts=["mcp.example.com:8000"],
        allowed_origins=["https://app.example.com"],
    )


async def test_lifespan_installs_the_shared_http_client() -> None:
    """E4: HTTP requests go through the same _dispatch as stdio calls, so the app's
    lifespan must scope the shared client the same way `_serve` does — otherwise the
    HTTP deployment silently keeps paying a new TLS handshake per request."""
    from data_aggregator_mcp import server as server_mod

    settings = http_transport.build_security_settings("127.0.0.1", 8000)
    app = http_transport.build_app(settings)
    assert server_mod._SHARED_CLIENT is None
    async with app.router.lifespan_context(app):
        client = server_mod._SHARED_CLIENT
        assert client is not None and not client.is_closed
    assert server_mod._SHARED_CLIENT is None
    assert client.is_closed  # shut down with the app, not leaked


# --------------------------------------------------------------------------
# build_app in process: its wiring, as a client sees it
# --------------------------------------------------------------------------
# The live tests below start the packaged entry point in a subprocess, which imports
# the installed package. mutmut's mutants live in its own copy of src/, so nothing a
# subprocess observes can kill one: the nightly mutation job (#88) listed 20 of
# build_app's mutants as survivors. These drive the same Starlette app in this
# process, through httpx's ASGI transport, with the app's own lifespan running and
# the real SDK behind it.

_LOOPBACK = "http://127.0.0.1:8000"  # its Host is on the allowlist derived for 127.0.0.1:8000
_INITIALIZE = {
    "jsonrpc": "2.0",
    "id": 1,
    "method": "initialize",
    "params": {
        "protocolVersion": "2025-06-18",
        "capabilities": {},
        "clientInfo": {"name": "probe", "version": "1"},
    },
}
_POST = {"Content-Type": "application/json", "Accept": "application/json, text/event-stream"}


@contextlib.asynccontextmanager
async def _in_process(
    app: Starlette, base_url: str = _LOOPBACK
) -> AsyncIterator[httpx.AsyncClient]:
    """A client for ``app`` with the app's lifespan running, as uvicorn runs it."""
    async with (
        app.router.lifespan_context(app),
        httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url=base_url) as client,
    ):
        yield client


def _reply(resp: httpx.Response) -> dict[str, Any]:
    """The one JSON-RPC message a POST was answered with: a JSON body, or one SSE event."""
    if resp.headers["content-type"] == "application/json":
        return resp.json()
    (data,) = [
        ln.removeprefix("data: ") for ln in resp.text.splitlines() if ln.startswith("data: ")
    ]
    return json.loads(data)


@pytest.mark.parametrize(
    ("kwargs", "stateful", "media_type"),
    [
        ({}, True, "text/event-stream"),  # the defaults, which `--transport http` serves
        ({"stateless": True}, False, "text/event-stream"),
        ({"json_response": True}, True, "application/json"),
        ({"stateless": True, "json_response": True}, False, "application/json"),
    ],
)
async def test_app_answers_initialize_with_the_session_and_media_type_it_was_built_for(
    kwargs: dict[str, bool], stateful: bool, media_type: str
) -> None:
    app = http_transport.build_app(
        http_transport.build_security_settings("127.0.0.1", 8000), **kwargs
    )
    async with _in_process(app) as client:
        resp = await client.post(f"{http_transport.MCP_PATH}/", json=_INITIALIZE, headers=_POST)
    assert resp.status_code == 200, resp.text
    assert resp.headers["content-type"] == media_type
    # A stateful app issues a session id (the next test uses one); a stateless app issues none.
    assert ("mcp-session-id" in resp.headers) is stateful
    reply = _reply(resp)
    assert reply["id"] == 1
    info = reply["result"]["serverInfo"]
    assert (info["name"], info["version"]) == ("data-aggregator-mcp", __version__)


async def test_default_app_serves_the_session_it_issued_and_no_other() -> None:
    app = http_transport.build_app(http_transport.build_security_settings("127.0.0.1", 8000))
    url = f"{http_transport.MCP_PATH}/"
    async with _in_process(app) as client:
        opened = await client.post(url, json=_INITIALIZE, headers=_POST)
        mine = {
            **_POST,
            "mcp-session-id": opened.headers["mcp-session-id"],
            "mcp-protocol-version": "2025-06-18",
        }
        ready = await client.post(
            url, json={"jsonrpc": "2.0", "method": "notifications/initialized"}, headers=mine
        )
        tools = await client.post(
            url, json={"jsonrpc": "2.0", "id": 2, "method": "tools/list"}, headers=mine
        )
        # All zeros is never a uuid4 hex (its version digit is 4), so it names no session.
        other = await client.post(
            url,
            json={"jsonrpc": "2.0", "id": 3, "method": "tools/list"},
            headers={**mine, "mcp-session-id": "0" * 32},
        )
    assert ready.status_code == 202, ready.text
    assert tools.status_code == 200, tools.text
    assert {t["name"] for t in _reply(tools)["result"]["tools"]} == EXPECTED_TOOLS
    assert other.status_code == 404
    assert other.json() == {
        "jsonrpc": "2.0",
        "id": None,
        "error": {"code": -32600, "message": "Session not found"},
    }


async def test_app_enforces_the_host_and_origin_allowlist_it_was_built_with() -> None:
    """DNS-rebinding protection, in process. The live test below proves it on the wire,
    but through a subprocess, and the SDK turns it off without a word when handed None.

    The allowlist names a host other than loopback, so a loopback Host (which the
    derived default would admit) is refused too: the app enforces the settings given.
    """
    settings = http_transport.build_security_settings(
        "0.0.0.0", 8000, allow_hosts=["mcp.example.com:8000"]
    )
    app = http_transport.build_app(settings)
    url = f"{http_transport.MCP_PATH}/"
    async with _in_process(app, "http://mcp.example.com:8000") as client:
        ok = await client.post(
            url, json=_INITIALIZE, headers={**_POST, "Origin": "http://mcp.example.com:8000"}
        )
        evil_host = await client.post(
            url, json=_INITIALIZE, headers={**_POST, "Host": "evil.example"}
        )
        loopback = await client.post(
            url, json=_INITIALIZE, headers={**_POST, "Host": "127.0.0.1:8000"}
        )
        evil_origin = await client.post(
            url, json=_INITIALIZE, headers={**_POST, "Origin": "https://evil.example"}
        )
    assert ok.status_code == 200, ok.text
    assert (evil_host.status_code, evil_host.text) == (421, "Invalid Host header")
    assert (loopback.status_code, loopback.text) == (421, "Invalid Host header")
    assert (evil_origin.status_code, evil_origin.text) == (403, "Invalid Origin header")


@pytest.fixture
def managers(monkeypatch: pytest.MonkeyPatch) -> list[StreamableHTTPSessionManager]:
    """Every session manager build_app makes: the SDK's own class, each instance kept."""
    made: list[StreamableHTTPSessionManager] = []

    class Kept(StreamableHTTPSessionManager):
        def __init__(self, *args: Any, **kwargs: Any) -> None:
            super().__init__(*args, **kwargs)
            made.append(self)

    monkeypatch.setattr(http_transport, "StreamableHTTPSessionManager", Kept)
    return made


@pytest.mark.parametrize("stateless", [False, True])
def test_the_sdk_is_handed_our_idle_timeout_when_stateful_and_none_when_stateless(
    managers: list[StreamableHTTPSessionManager], monkeypatch: pytest.MonkeyPatch, stateless: bool
) -> None:
    """Asserted on the manager, because no short exchange on the locked SDK can see it.

    Both halves matter somewhere in ``mcp>=2,<3``. mcp 2.0 and 2.1 default the timeout
    to None (a session is never reaped) and raise RuntimeError for any timeout in
    stateless mode; 2.2 and later default it to 1800 and ignore it in stateless mode.
    The constant is moved off 1800 so that passing nothing cannot read as passing it.
    """
    monkeypatch.setattr(http_transport, "SESSION_IDLE_TIMEOUT", 1234.5)
    http_transport.build_app(
        http_transport.build_security_settings("127.0.0.1", 8000), stateless=stateless
    )
    (manager,) = managers
    assert manager.session_idle_timeout == (None if stateless else 1234.5)


async def test_serve_http_runs_the_app_it_built_from_the_arguments_it_was_given(
    managers: list[StreamableHTTPSessionManager],
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """``serve_http`` is what ``--transport http`` calls, and the live tests reach it only
    through a subprocess, which runs the installed package and not mutmut's copy: all 45
    of its mutants had no test (#88). Here uvicorn is stubbed, so the call returns, and
    each argument is followed to where it lands: uvicorn's own arguments, the session
    manager, the allowlist the app enforces and the line logged. Called once with every
    default and once with none, so a default and a forwarded argument are each read."""
    runs: list[tuple[tuple[Any, ...], dict[str, Any]]] = []
    monkeypatch.setattr(http_transport.uvicorn, "run", lambda *a, **kw: runs.append((a, kw)))
    with caplog.at_level(logging.INFO, logger=http_transport.__name__):
        http_transport.serve_http()
        http_transport.serve_http(
            "0.0.0.0",
            9001,
            allow_hosts=["mcp.example.com:9001"],
            allow_origins=["https://app.example.com"],
            stateless=True,
            json_response=True,
            log_level="warning",
        )
        # A non-loopback bind with no allowlist is refused before anything is built or run.
        with pytest.raises(ValidationError) as refused:
            http_transport.serve_http("0.0.0.0", 9002)
    assert str(refused.value) == (
        "[ValidationError] refusing to serve on non-loopback host '0.0.0.0' without an "
        "explicit host allowlist: pass --allow-host <host:port> (repeatable) naming every "
        "Host header clients will send. Binding a wildcard/LAN interface with an "
        "auto-guessed allowlist is the DNS-rebinding hole this transport exists to avoid. "
        "To serve only this machine, drop --host (defaults to 127.0.0.1)."
    )
    default_run, explicit_run = runs
    default_mgr, explicit_mgr = managers
    assert default_run[1] == {"host": "127.0.0.1", "port": 8000, "log_level": "info"}
    assert explicit_run[1] == {"host": "0.0.0.0", "port": 9001, "log_level": "warning"}
    from data_aggregator_mcp.server import server

    assert (default_mgr.app, default_mgr.stateless, default_mgr.json_response) == (
        server,
        False,
        False,
    )
    assert default_mgr.security_settings == http_transport.build_security_settings(
        "127.0.0.1", 8000
    )
    assert (explicit_mgr.app, explicit_mgr.stateless, explicit_mgr.json_response) == (
        server,
        True,
        True,
    )
    assert explicit_mgr.security_settings == TransportSecuritySettings(
        enable_dns_rebinding_protection=True,
        allowed_hosts=["mcp.example.com:9001"],
        allowed_origins=["https://app.example.com"],
    )
    assert [(r.levelno, r.getMessage()) for r in caplog.records] == [
        (
            logging.INFO,
            "data-aggregator-mcp streamable HTTP on http://127.0.0.1:8000/mcp "
            "(dns_rebinding_protection=on, allowed_hosts=['127.0.0.1:8000', 'localhost:8000', "
            "'[::1]:8000'], stateless=False)",
        ),
        (
            logging.INFO,
            "data-aggregator-mcp streamable HTTP on http://0.0.0.0:9001/mcp "
            "(dns_rebinding_protection=on, allowed_hosts=['mcp.example.com:9001'], "
            "stateless=True)",
        ),
    ]
    # The app handed to uvicorn is the one built: each answers as its manager was set up.
    (default_app,), (explicit_app,) = default_run[0], explicit_run[0]
    url = f"{http_transport.MCP_PATH}/"
    async with _in_process(default_app, "http://127.0.0.1:8000") as client:
        default_resp = await client.post(url, json=_INITIALIZE, headers=_POST)
    async with _in_process(explicit_app, "http://mcp.example.com:9001") as client:
        explicit_resp = await client.post(
            url, json=_INITIALIZE, headers={**_POST, "Origin": "https://app.example.com"}
        )
    assert (default_resp.status_code, default_resp.headers["content-type"]) == (
        200,
        "text/event-stream",
    )
    assert "mcp-session-id" in default_resp.headers
    assert (explicit_resp.status_code, explicit_resp.headers["content-type"]) == (
        200,
        "application/json",
    )
    assert "mcp-session-id" not in explicit_resp.headers
    assert _reply(default_resp)["id"] == _reply(explicit_resp)["id"] == 1


# --------------------------------------------------------------------------
# Real execution — packaged entry point, real port, real handshake
# --------------------------------------------------------------------------


@contextlib.contextmanager
def _live_server(*extra: str) -> Generator[int]:
    """Launch the packaged entry point over HTTP on a free port; yield the port."""
    port = _free_port()
    proc = subprocess.Popen(
        [sys.executable, "-m", "data_aggregator_mcp", "--transport", "http", "--port", str(port)]
        + list(extra),
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
    )
    try:
        deadline = time.monotonic() + 30
        while True:
            if proc.poll() is not None:
                _, err = proc.communicate()
                pytest.fail(f"server exited early: {err.decode(errors='replace')}")
            try:
                with socket.create_connection(("127.0.0.1", port), timeout=0.5):
                    break
            except OSError:
                if time.monotonic() > deadline:  # pragma: no cover
                    pytest.fail("server did not accept connections within 30s")
                time.sleep(0.1)
        yield port
    finally:
        proc.terminate()
        try:
            proc.wait(timeout=10)
        except subprocess.TimeoutExpired:  # pragma: no cover
            proc.kill()
            proc.wait(timeout=10)


async def test_entrypoint_serves_over_streamable_http() -> None:
    with _live_server() as port:
        url = f"http://127.0.0.1:{port}{http_transport.MCP_PATH}"
        async with (
            streamable_http_client(url) as (read, write),
            ClientSession(read, write) as session,
        ):
            init = await session.initialize()
            tools = await session.list_tools()
            # Refusal text must survive the HTTP wire as an error RESULT. mcp 2.x
            # maps an exception that leaves the handler to a JSON-RPC error whose
            # message is a generic "Internal server error" on modern-era
            # connections (mcp/server/runner.py::modern_error_data), so this is the
            # transport most likely to lose it. Positive control in the same
            # session: a legitimate call succeeds with structured content.
            refused = await session.call_tool("fetch", {"id": "bioproject:PRJNA111"})
            ok = await session.call_tool("list_sources", {})
    assert init.server_info.name == "data-aggregator-mcp"
    # Regression guard: the SDK reports its OWN version when Server(version=)
    # is omitted, which told clients the server was "1.28.1".
    assert init.server_info.version == __version__
    assert {t.name for t in tools.tools} == EXPECTED_TOOLS
    assert refused.is_error is True
    assert "bioproject:PRJNA111" in refused.content[0].text
    assert "has no wired fetch backend" in refused.content[0].text
    assert ok.is_error is False
    assert "sources" in ok.structured_content


def test_live_server_rejects_spoofed_host_and_origin() -> None:
    """DNS-rebinding protection must be live on the wire, not just in settings.

    Asserting on ``TransportSecuritySettings`` alone would pass even if the
    middleware were never wired up, so this drives real HTTP requests. Note the
    trailing slash: Starlette's Mount 307-redirects the bare path, and a request
    that only gets redirected never reaches the security middleware at all.
    """
    with _live_server() as port:
        url = f"http://127.0.0.1:{port}{http_transport.MCP_PATH}/"
        body = {
            "jsonrpc": "2.0",
            "id": 1,
            "method": "initialize",
            "params": {
                "protocolVersion": "2025-06-18",
                "capabilities": {},
                "clientInfo": {"name": "probe", "version": "1"},
            },
        }
        headers = {
            "Content-Type": "application/json",
            "Accept": "application/json, text/event-stream",
        }
        with httpx.Client(timeout=15) as client:
            ok = client.post(url, json=body, headers=headers)
            bad_host = client.post(url, json=body, headers={**headers, "Host": "evil.example"})
            bad_origin = client.post(
                url, json=body, headers={**headers, "Origin": "https://evil.example"}
            )

    assert ok.status_code == 200, ok.text
    assert bad_host.status_code == 421, bad_host.text
    assert bad_origin.status_code == 403, bad_origin.text


def test_entrypoint_refuses_non_loopback_bind_without_allow_host() -> None:
    # Real-execution counterpart to the unit test: the CLI must exit non-zero
    # with an actionable message, not start a wide-open listener.
    proc = subprocess.run(
        [
            sys.executable,
            "-m",
            "data_aggregator_mcp",
            "--transport",
            "http",
            "--host",
            "0.0.0.0",
            "--port",
            str(_free_port()),
        ],
        capture_output=True,
        timeout=60,
    )
    assert proc.returncode == 2
    assert "--allow-host" in proc.stderr.decode(errors="replace")


def test_bare_invocation_still_defaults_to_stdio() -> None:
    # Guard the compatibility contract: no args = stdio, exactly as before.
    from data_aggregator_mcp import server as server_mod

    called: dict[str, bool] = {}

    async def fake_serve() -> None:
        called["stdio"] = True

    original = server_mod._serve
    server_mod._serve = fake_serve  # type: ignore[assignment]
    try:
        server_mod.main([])
    finally:
        server_mod._serve = original  # type: ignore[assignment]
    assert called == {"stdio": True}
