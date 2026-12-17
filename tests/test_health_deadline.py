"""The probe's time limit is one deadline for the whole answer, not per phase.

The module docstring promises that "a down endpoint reports fast". httpx's ``timeout=``
bounds each phase on its own (connect, each read, each write, a pool wait), so an
endpoint that sends its body a few bytes at a time never trips it, and a request hook
(the server's egress guard resolves the host there) runs outside it altogether: either
one held a probe, and so ``list_sources(check_health=true)``, for as long as the
upstream or the resolver liked, and then reported the source "up".

The trickle case drives a real socket server on 127.0.0.1, so httpx's own timeouts are
the ones in play, not a mock's. The resolver case drives the server's real egress hook
with the loop's resolver stubbed slow; no request leaves the process in either.
"""

from __future__ import annotations

import asyncio
import socket
from collections.abc import AsyncIterator

import httpx
import pytest

from data_aggregator_mcp import egress, health

# Short enough that the tests are quick, and far below the time each slow answer takes
# (SLOW_S), so the old code is seen to wait the whole time and report "up".
_BUDGET_S = 0.5
_SLOW_S = 3.0
_BODY = b'{"hits": 1}' + b" " * 19  # valid JSON with trailing whitespace: 30 bytes


def _target(url: str) -> health._Target:
    return health._Target(url, dict, lambda body: None)


@pytest.fixture
def budget(monkeypatch):
    monkeypatch.setattr(health, "_TIMEOUT", _BUDGET_S)


async def _serve(byte_gap_s: float) -> AsyncIterator[str]:
    """A real HTTP/1.1 server answering 200 with ``_BODY``, one byte every ``byte_gap_s``."""

    async def handle(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        try:
            await reader.readuntil(b"\r\n\r\n")
            writer.write(
                b"HTTP/1.1 200 OK\r\nContent-Type: application/json\r\n"
                b"Content-Length: %d\r\nConnection: close\r\n\r\n" % len(_BODY)
            )
            await writer.drain()
            for i in range(len(_BODY)):
                if byte_gap_s:
                    await asyncio.sleep(byte_gap_s)
                writer.write(_BODY[i : i + 1])
                await writer.drain()
        except (ConnectionError, asyncio.IncompleteReadError):
            pass  # the client gave up and closed: what the fixed probe does
        finally:
            writer.close()

    server = await asyncio.start_server(handle, "127.0.0.1", 0)
    port = server.sockets[0].getsockname()[1]
    try:
        yield f"http://127.0.0.1:{port}/api"
    finally:
        server.close()
        await server.wait_closed()


@pytest.fixture
async def trickling() -> AsyncIterator[str]:
    """Each gap (0.1 s) is well inside the per-read timeout; the whole body is not."""
    async for url in _serve(_SLOW_S / len(_BODY)):
        yield url


@pytest.fixture
async def prompt() -> AsyncIterator[str]:
    async for url in _serve(0.0):
        yield url


async def test_a_body_sent_slowly_is_down_at_the_deadline(budget, trickling, prompt) -> None:
    async with httpx.AsyncClient() as client:
        r = await health._probe_one(client, "zenodo", _target(trickling))
        assert r == {
            "name": "zenodo",
            "status": "down",
            "latency_ms": None,
            "detail": f"no answer within {_BUDGET_S:g} s",
        }
        # Positive control: the same answer sent at once is up, through the same client.
        ok = await health._probe_one(client, "zenodo", _target(prompt))
    assert ok["status"] == "up"
    assert ok["detail"] is None


async def test_a_slow_resolver_in_the_egress_hook_is_down_at_the_deadline(
    budget, monkeypatch
) -> None:
    """The server's client resolves each host in a request hook, before httpx's timeouts
    start; a resolver that takes longer than the budget must not hold the probe."""
    monkeypatch.delenv(egress.ALLOW_PRIVATE_ENV)
    egress._clear_cache()
    loop = asyncio.get_running_loop()
    public = [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("93.184.215.14", 0))]
    delays = {"slow.test": _SLOW_S, "fast.test": 0.0}

    async def getaddrinfo(host, port, **kwargs):
        await asyncio.sleep(delays[host])
        return public

    monkeypatch.setattr(loop, "getaddrinfo", getaddrinfo)
    transport = httpx.MockTransport(lambda request: httpx.Response(200, json={}))
    async with httpx.AsyncClient(
        transport=transport, event_hooks={"request": [egress.enforce_on_request]}
    ) as client:
        r = await health._probe_one(client, "datacite", _target("https://slow.test/dois"))
        assert r == {
            "name": "datacite",
            "status": "down",
            "latency_ms": None,
            "detail": f"no answer within {_BUDGET_S:g} s",
        }
        ok = await health._probe_one(client, "datacite", _target("https://fast.test/dois"))
    assert ok["status"] == "up"


async def test_an_exception_before_the_deadline_keeps_its_own_detail(budget) -> None:
    """Only the deadline is reported as the deadline: a transport error raised in time
    keeps its repr, even when it is itself a timeout."""
    for exc in (httpx.ReadTimeout("slow"), TimeoutError("raised by the client")):

        def raise_(request: httpx.Request, exc: Exception = exc) -> httpx.Response:
            raise exc

        async with httpx.AsyncClient(transport=httpx.MockTransport(raise_)) as client:
            r = await health._probe_one(client, "omics", _target("https://x.test/"))
        assert r["status"] == "down"
        assert r["detail"] == repr(exc)
