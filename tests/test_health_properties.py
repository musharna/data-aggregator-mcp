"""Property-based tests of the health probe's contract (Hypothesis).

The invariants, from the module docstring and the ``list_sources`` tool description:

- a probe NEVER raises, whatever the upstream answers or the client raises;
- each report is ``{name, status: up|down, latency_ms, detail}``, ``detail`` is None
  exactly when the source is up and is never longer than 200 characters;
- a source is up exactly when the answer is a 2xx whose body its check accepts;
- ``probe_sources`` reports every target once, in order, each by its own answer alone,
  so one broken upstream cannot change another's report.

The oracles do not reuse the probe's own code: the status range, the JSON decode and the
check verdict are each computed here from the generated input. Deterministic
(``derandomize=True``, no example database) and offline (``httpx.MockTransport``).
"""

from __future__ import annotations

import asyncio
import json
from typing import Any

import httpx
from hypothesis import HealthCheck, given, settings
from hypothesis import strategies as st

from data_aggregator_mcp import health

_FAST = settings(
    max_examples=200,
    derandomize=True,
    database=None,
    deadline=None,
    suppress_health_check=[HealthCheck.function_scoped_fixture, HealthCheck.too_slow],
)
_KEYS = {"name", "status", "latency_ms", "detail"}

_json = st.recursive(
    st.none() | st.booleans() | st.integers() | st.floats(allow_nan=False) | st.text(),
    lambda inner: st.lists(inner, max_size=3) | st.dictionaries(st.text(), inner, max_size=3),
    max_leaves=8,
)
# The JSON the check accepts must be reachable often, not by luck.
_accepted = st.dictionaries(st.text(max_size=4), _json, max_size=2).map(lambda d: {**d, "ok": True})
_bodies = st.one_of(
    _accepted.map(lambda v: json.dumps(v).encode()),
    _json.map(lambda v: json.dumps(v).encode()),
    st.binary(max_size=40),
    st.text(max_size=40).map(str.encode),
)


def _accepts(body: Any) -> None:
    """The check under test: a JSON object whose ``ok`` is exactly True."""
    if body.get("ok") is not True:
        raise ValueError("not ok")


def _decoded(raw: bytes) -> tuple[bool, Any]:
    try:
        return True, json.loads(raw)
    except (ValueError, UnicodeDecodeError):
        return False, None


def _client(answer: Any) -> httpx.AsyncClient:
    def handle(request: httpx.Request) -> httpx.Response:
        if isinstance(answer, BaseException):
            raise answer
        return answer

    return httpx.AsyncClient(transport=httpx.MockTransport(handle))


def _probe(answer: Any, target: health._Target, name: str = "zenodo") -> dict:
    async def go() -> dict:
        async with _client(answer) as client:
            return await health._probe_one(client, name, target)

    return asyncio.run(go())


def _assert_shape(report: dict, name: str) -> None:
    assert set(report) == _KEYS
    assert report["name"] == name
    assert report["status"] in ("up", "down")
    assert (report["detail"] is None) == (report["status"] == "up")
    if report["detail"] is not None:
        assert isinstance(report["detail"], str)
        assert 0 < len(report["detail"]) <= 200


@_FAST
@given(status=st.integers(100, 599), raw=_bodies, name=st.sampled_from(list(health._PROBE_TARGETS)))
def test_a_source_is_up_exactly_when_a_2xx_body_passes_its_check(status, raw, name) -> None:
    target = health._Target("https://probe.test/", dict, _accepts)
    report = _probe(
        httpx.Response(status, content=raw, headers={"content-type": "application/json"}),
        target,
        name,
    )
    _assert_shape(report, name)
    parsed, body = _decoded(raw)
    is_2xx = 200 <= status < 300
    accepted = is_2xx and parsed and isinstance(body, dict) and body.get("ok") is True
    assert report["status"] == ("up" if accepted else "down")
    assert isinstance(report["latency_ms"], int)
    assert report["latency_ms"] >= 0
    if not is_2xx:
        assert report["detail"] == f"HTTP {status}"
    elif not accepted:
        assert report["detail"].startswith(f"HTTP {status} with an unusable body: ")


_EXCEPTIONS = st.sampled_from(
    [
        httpx.ConnectError,
        httpx.ReadTimeout,
        httpx.RemoteProtocolError,
        httpx.TooManyRedirects,
        ValueError,
        RuntimeError,
        OSError,
        KeyError,
        TimeoutError,
    ]
)


@_FAST
@given(kind=_EXCEPTIONS, message=st.text(max_size=400))
def test_any_exception_from_the_client_is_down_with_its_repr_cut(kind, message) -> None:
    exc = kind(message)
    report = _probe(exc, health._Target("https://probe.test/", dict, _accepts))
    _assert_shape(report, "zenodo")
    assert report["status"] == "down"
    assert report["latency_ms"] is None
    assert report["detail"] == repr(exc)[:200]


# The smallest answer each real adapter check accepts (as in test_health_observed.py).
_ACCEPTED: dict[str, Any] = {
    "zenodo": {"hits": {"hits": [], "total": 0}},
    "datacite": {"data": [], "meta": {"total": 0}},
    "omics": {"esearchresult": {"count": "7", "idlist": []}},
    "literature": {"esearchresult": {"count": "7", "idlist": []}},
    "huggingface": [],
}
_ANSWERS = ("accepted", "503", "maintenance", "in-band-error", "wrong-type", "raises")


def _answer(kind: str, name: str) -> Any:
    match kind:
        case "accepted":
            return httpx.Response(200, json=_ACCEPTED[name])
        case "503":
            return httpx.Response(503)
        case "maintenance":
            return httpx.Response(200, text="<h1>maintenance</h1>")
        case "in-band-error":
            return httpx.Response(200, json={"error": "backend failed"})
        case "wrong-type":  # a list where an object is expected, and the reverse
            return httpx.Response(200, json={} if name == "huggingface" else [])
        case _:
            return httpx.ConnectError("refused")


@_FAST
@given(
    plan=st.fixed_dictionaries({name: st.sampled_from(_ANSWERS) for name in health._PROBE_TARGETS})
)
def test_each_source_is_reported_once_in_order_by_its_own_answer_alone(plan) -> None:
    by_url = {t.url: _answer(plan[n], n) for n, t in health._PROBE_TARGETS.items()}

    def handle(request: httpx.Request) -> httpx.Response:
        out = by_url[str(request.url)]
        if isinstance(out, BaseException):
            raise out
        return out

    async def go() -> list[dict]:
        async with httpx.AsyncClient(transport=httpx.MockTransport(handle)) as client:
            return await health.probe_sources(client)

    results = asyncio.run(go())
    assert [r["name"] for r in results] == list(health._PROBE_TARGETS)
    for r in results:
        _assert_shape(r, r["name"])
        assert r["status"] == ("up" if plan[r["name"]] == "accepted" else "down"), (r, plan)
