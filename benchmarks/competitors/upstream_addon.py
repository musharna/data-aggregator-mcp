"""mitmproxy addon: answer every request from routes.py, never from the network.

    mitmdump -s upstream_addon.py --set connection_strategy=lazy --set upstream_cert=false

BENCH_SCENARIO picks the scenario ("normal" or "tampered"); BENCH_REQUEST_LOG is the
JSON-lines file each request is appended to, with the route that answered it or "MISS".
Setting the response in the ``request`` hook means mitmproxy never opens an upstream
connection, and ``connection_strategy=lazy`` stops it connecting on CONNECT.
"""

from __future__ import annotations

import json
import os
import sys
import time
from pathlib import Path

from mitmproxy import http

sys.path.insert(0, str(Path(__file__).resolve().parent))
import routes  # noqa: E402

SCENARIO = os.environ.get("BENCH_SCENARIO", "normal")
LOG = Path(os.environ["BENCH_REQUEST_LOG"])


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
