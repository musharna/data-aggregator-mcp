"""mitmproxy addon: answer every request from routes.py, never from the network.

    mitmdump -s upstream_addon.py --set connection_strategy=lazy --set upstream_cert=false

BENCH_SCENARIO picks the scenario ("normal" or "tampered"); BENCH_REQUEST_LOG is the
JSON-lines file each request is appended to, with the route that answered it or "MISS".
Setting the response in the ``request`` hook means mitmproxy never opens an upstream
connection, and ``connection_strategy=lazy`` stops it connecting on CONNECT.

That is mitmproxy's documented behaviour, not something to rely on alone: bench.py also
loads the network guard (netguard/sitecustomize.py) into this process. Once the proxy
is running, ``running`` checks the guard from inside it and writes the result to
BENCH_PROXY_PROBE. The check is that a connection off loopback is refused and one on
loopback still connects.
"""

from __future__ import annotations

import json
import os
import socket
import sys
import time
from pathlib import Path

from mitmproxy import http

sys.path.insert(0, str(Path(__file__).resolve().parent))
import routes  # noqa: E402

SCENARIO = os.environ.get("BENCH_SCENARIO", "normal")
LOG = Path(os.environ["BENCH_REQUEST_LOG"])


def _try_connect(host: str, port: int) -> str:
    try:
        socket.create_connection((host, port), timeout=5).close()
        return "connected"
    except Exception as exc:  # the probe reports what happened, whatever it was
        return type(exc).__name__


def running() -> None:
    out = os.environ.get("BENCH_PROXY_PROBE")
    if not out:
        return
    with socket.socket() as listener:  # a loopback target of its own, ready before the probe
        listener.bind(("127.0.0.1", 0))
        listener.listen(1)
        loopback = _try_connect("127.0.0.1", listener.getsockname()[1])
    loaded = bool(getattr(sys.modules.get("sitecustomize"), "BENCH_GUARD", False))
    result = {
        "guard_loaded": loaded,
        # Unguarded, this would be a real connection attempt: report instead of trying.
        "example.org": _try_connect("example.org", 443) if loaded else "not probed: no guard",
        "127.0.0.1": loopback,
    }
    Path(out).write_text(json.dumps(result))


def request(flow: http.HTTPFlow) -> None:
    req = flow.request
    try:
        ans = routes.answer(req.method, req.pretty_url, dict(req.headers), SCENARIO)
    except Exception as exc:  # a route bug must show as an answer, not a hung client
        ans = routes.Answer(598, f"route error: {exc!r}".encode(), {}, "ROUTE-ERROR")
    if ans is None:
        ans = routes.Answer(599, b"benchmark: no recorded answer", {}, "MISS")
    resp = http.Response.make(ans.status, ans.body, dict(ans.headers))
    if "content-length" in ans.headers:  # HEAD and ranges state the length themselves
        resp.headers["content-length"] = ans.headers["content-length"]
    flow.response = resp
    with LOG.open("a") as fh:
        fh.write(
            json.dumps(
                {
                    "t": time.time(),
                    "method": req.method,
                    "url": req.pretty_url,
                    "range": req.headers.get("range"),
                    "route": ans.route,
                    "status": ans.status,
                }
            )
            + "\n"
        )
