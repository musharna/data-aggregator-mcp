"""Streamable HTTP transport — serve the same six tools over HTTP instead of stdio.

The MCP `Server` object and every handler are shared verbatim with the stdio path
(`server.py`); this module only supplies a different pair of streams. Adding it
costs no new dependencies — starlette and uvicorn already ship transitively with
the `mcp` SDK.

SECURITY POSTURE
================
DNS-rebinding protection is **always on** here. The SDK's
``TransportSecurityMiddleware`` disables it when ``security_settings`` is None
(backwards compatibility), so passing None would silently serve a browser-reachable
endpoint that any web page could drive. We never pass None.

Two rules follow from that:

* **Loopback bind (the default)** auto-derives ``allowed_hosts`` / ``allowed_origins``
  from the bound host and port. Nothing to configure.
* **Non-loopback bind** (``--host 0.0.0.0``, a LAN address, a container interface)
  REQUIRES at least one explicit ``--allow-host``. We refuse to start otherwise
  rather than guessing a host allowlist — a wrong guess here is exactly the
  GHSA-vj7q-gjh5-988w / GHSA-jpw9-pfvf-9f58 failure mode. Fail loud, not open.

FETCH SEMANTICS DIFFER OVER HTTP
================================
`fetch(dest=...)` writes to the filesystem of the **server** process. Over stdio
the server is a local child of the client, so that is the user's own disk. Over
HTTP the server may be on another machine, and the caller receives paths it cannot
read. This is inherent to running a filesystem-writing tool remotely; callers that
need bytes locally should use stdio, or treat the HTTP deployment's `dest` as a
server-side staging area. `search` / `resolve` / `operate` / `relate` /
`list_sources` are unaffected — they return data, not paths.
"""

from __future__ import annotations

import contextlib
import ipaddress
import logging
from collections.abc import AsyncGenerator

import uvicorn
from mcp.server.streamable_http_manager import StreamableHTTPSessionManager
from mcp.server.transport_security import TransportSecuritySettings
from starlette.applications import Starlette
from starlette.routing import Mount
from starlette.types import Receive, Scope, Send

from data_aggregator_mcp.errors import ValidationError
from data_aggregator_mcp.server import server, shared_http_client

logger = logging.getLogger(__name__)

#: Path the streamable-HTTP endpoint is mounted at.
MCP_PATH = "/mcp"

#: Sessions with no HTTP traffic for this long are reaped. The SDK recommends
#: 1800s; our tool calls are network-bound but none run for half an hour.
SESSION_IDLE_TIMEOUT = 1800.0

DEFAULT_HOST = "127.0.0.1"
DEFAULT_PORT = 8000


#: The names every loopback bind admits, before its own address and port are added.
_LOOPBACK_NAMES = ("127.0.0.1", "localhost", "[::1]")

#: Port 80 is HTTP's default, so a client leaves it out of ``Host`` and ``Origin``.
_HTTP_DEFAULT_PORT = 80


def _unbracket(host: str) -> str:
    """The address inside one pair of brackets, as a URL writes an IPv6 literal."""
    if host.startswith("[") and host.endswith("]"):
        return host[1:-1]
    return host


def _is_loopback(host: str) -> bool:
    """True when ``host`` names only the local machine.

    A hostname we cannot parse as an IP is treated as NON-loopback: the safe
    direction is to demand an explicit allowlist, not to assume locality.
    """
    if host in {"localhost", "::1"}:
        return True
    try:
        return ipaddress.ip_address(_unbracket(host)).is_loopback
    except ValueError:
        return False


def _loopback_hosts(host: str, port: int) -> list[str]:
    """The ``Host`` values a client of a loopback bind on ``host:port`` can send.

    The bound address itself is one of them: all of 127/8 is loopback, and a server on
    127.0.0.2 is reachable only as 127.0.0.2. On port 0 the system picks the port, so any
    port is admitted; on port 80 a client omits it. Every value names a loopback address
    or ``localhost``, never a DNS name an attacker controls, which is what rebinding needs.
    """
    address = _unbracket(host)
    names = list(dict.fromkeys([*_LOOPBACK_NAMES, f"[{address}]" if ":" in address else address]))
    if port == 0:
        return [f"{name}:*" for name in names]
    hosts = [f"{name}:{port}" for name in names]
    return hosts + names if port == _HTTP_DEFAULT_PORT else hosts


def build_security_settings(
    host: str,
    port: int,
    allow_hosts: list[str] | None = None,
    allow_origins: list[str] | None = None,
) -> TransportSecuritySettings:
    """Assemble DNS-rebinding settings, or fail loud if they cannot be derived.

    Raises ``ValidationError`` when binding a non-loopback interface without an
    explicit ``allow_hosts`` — see the module docstring — or when ``port`` is one no
    socket can bind.
    """
    if not 0 <= port <= 65535:
        raise ValidationError(
            f"port {port} is out of range: a TCP port is 0 to 65535 "
            f"(0 has the system pick a free one)"
        )
    allow_hosts = list(allow_hosts or [])
    allow_origins = list(allow_origins or [])

    if not allow_hosts:
        if not _is_loopback(host):
            raise ValidationError(
                f"refusing to serve on non-loopback host {host!r} without an explicit "
                f"host allowlist: pass --allow-host <host:port> (repeatable) naming every "
                f"Host header clients will send. Binding a wildcard/LAN interface with an "
                f"auto-guessed allowlist is the DNS-rebinding hole this transport exists to "
                f"avoid. To serve only this machine, drop --host (defaults to {DEFAULT_HOST})."
            )
        allow_hosts = _loopback_hosts(host, port)

    if not allow_origins:
        # Only meaningful for browser clients; a request with no Origin header
        # (every CLI/SDK client) is allowed by the SDK regardless.
        allow_origins = [f"http://{h}" for h in allow_hosts] + [f"https://{h}" for h in allow_hosts]

    return TransportSecuritySettings(
        enable_dns_rebinding_protection=True,
        allowed_hosts=allow_hosts,
        allowed_origins=allow_origins,
    )


def build_app(
    security_settings: TransportSecuritySettings,
    *,
    stateless: bool = False,
    json_response: bool = False,
) -> Starlette:
    """Build the Starlette app exposing the MCP server at :data:`MCP_PATH`."""
    manager = StreamableHTTPSessionManager(
        app=server,
        stateless=stateless,
        json_response=json_response,
        security_settings=security_settings,
        # Passed both ways: mcp 2.0/2.1 default it to None (never reaped) and reject
        # it in stateless mode; 2.2+ default it to 1800 and ignore it there.
        session_idle_timeout=None if stateless else SESSION_IDLE_TIMEOUT,
    )

    async def handle(scope: Scope, receive: Receive, send: Send) -> None:
        await manager.handle_request(scope, receive, send)

    @contextlib.asynccontextmanager
    async def lifespan(_: Starlette) -> AsyncGenerator[None]:
        # The manager's task group lives for the process; it cannot be restarted.
        # The shared HTTP client is scoped the same way, so outbound connections are
        # pooled across requests exactly as they are across stdio calls.
        async with shared_http_client(), manager.run():
            yield

    return Starlette(routes=[Mount(MCP_PATH, app=handle)], lifespan=lifespan)


def serve_http(
    host: str = DEFAULT_HOST,
    port: int = DEFAULT_PORT,
    *,
    allow_hosts: list[str] | None = None,
    allow_origins: list[str] | None = None,
    stateless: bool = False,
    json_response: bool = False,
    log_level: str = "info",
) -> None:
    """Run the MCP server over streamable HTTP (blocking)."""
    settings = build_security_settings(host, port, allow_hosts, allow_origins)
    app = build_app(settings, stateless=stateless, json_response=json_response)
    logger.info(
        "data-aggregator-mcp streamable HTTP on http://%s:%s%s "
        "(dns_rebinding_protection=on, allowed_hosts=%s, stateless=%s)",
        host,
        port,
        MCP_PATH,
        settings.allowed_hosts,
        stateless,
    )
    # The security check read a bracketed literal as the address inside; bind that
    # address too, since brackets name no interface to uvicorn.
    uvicorn.run(app, host=_unbracket(host), port=port, log_level=log_level)
