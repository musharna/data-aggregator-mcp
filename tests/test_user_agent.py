"""The name this server gives the sources it asks (``_http.USER_AGENT``)."""

import ast
import asyncio
import os
from pathlib import Path

import httpx
import pytest

from data_aggregator_mcp import __version__, _http, server, sourceio, zenodo
from tests._listeners import listener, redirect, serve

_NAME = f"data-aggregator-mcp/{__version__} (+https://github.com/musharna/data-aggregator-mcp)"


@pytest.fixture(autouse=True)
def _live_clients_send_the_servers_name() -> None:
    """Off here (conftest's names every client in a live run): these tests are about the
    name each client sends unaided."""


async def test_every_client_asks_by_this_servers_name() -> None:
    """The server sent httpx's own name, and Zenodo refuses ``python-httpx/0.28.1``: search,
    resolve, fetch and operate all failed there on that httpx. Each client is driven over a
    real socket, through a redirect, where the name must go along."""
    seen: list[list[str]] = []
    body = serve(b"a,b\n1,2\n")

    def record(h) -> None:
        seen.append(h.headers.get_all("User-Agent"))
        body(h)

    with listener() as host:
        host.routes["/f.csv"] = record
        host.routes["/moved.csv"] = redirect(host.url("/f.csv"))
        async with server._http_client() as one_call:
            assert (await one_call.get(host.url("/moved.csv"))).status_code == 200
        async with server.shared_http_client(), server._http_client() as session:
            assert (await session.get(host.url("/moved.csv"))).status_code == 200

        def operate_reads() -> int:
            with sourceio._client() as client:
                return client.get(host.url("/moved.csv")).status_code

        assert await asyncio.to_thread(operate_reads) == 200
        assert seen == [[_NAME]] * 3
        # The control: a client that is not given the name is seen to send httpx's.
        async with httpx.AsyncClient() as plain:
            await plain.get(host.url("/f.csv"))
        assert seen[3] == [f"python-httpx/{httpx.__version__}"]


def test_no_other_module_opens_a_client() -> None:
    """A client opened anywhere else would send httpx's name again, and skip the egress
    check these two install. Files, not functions: mutmut's copy renames functions."""
    opens = {"AsyncClient", "Client", "get", "post", "request", "stream", "head"}
    found = {
        (path.name, node.func.attr)
        for path in Path(server.__file__).parent.rglob("*.py")
        for node in ast.walk(ast.parse(path.read_text(encoding="utf-8")))
        if isinstance(node, ast.Call)
        and isinstance(node.func, ast.Attribute)
        and isinstance(node.func.value, ast.Name)
        and node.func.value.id == "httpx"
        and node.func.attr in opens
    }
    assert found == {("server.py", "AsyncClient"), ("sourceio.py", "Client")}


@pytest.mark.skipif(
    os.environ.get("DATA_AGGREGATOR_MCP_LIVE") != "1", reason="set DATA_AGGREGATOR_MCP_LIVE=1"
)
async def test_live_zenodo_answers_the_servers_own_client() -> None:
    async with server._http_client() as client:
        assert client.headers["User-Agent"] == _http.USER_AGENT == _NAME
        total, records = await zenodo.search(client, "snow leopard", size=2)
    assert total > 0 and len(records) == 2
