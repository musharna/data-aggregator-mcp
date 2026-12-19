"""Property-based tests of ``_ratelimit``'s invariants.

- choosing a bucket never raises, and every NCBI host, however written, is in NCBI's;
- the label can only add NCBI pacing, never take it away from an NCBI host;
- a token bucket never grants more than ``capacity + rate * w`` in any window ``w``,
  keeps its tokens within ``[0, capacity]``, and a lone caller never waits more than a
  period, whatever the clock does;
- the shared schedule's slots are spaced at least a period apart, and whatever the file
  holds, a claim waits within the queue horizon and leaves a slot it can read back.

Deterministic (``derandomize=True``, no example database), like
``tests/test_fuzz_properties.py``.
"""

from __future__ import annotations

import asyncio
from pathlib import Path

import pytest
from hypothesis import HealthCheck, example, given, settings
from hypothesis import strategies as st

from data_aggregator_mcp import _ratelimit
from data_aggregator_mcp._ratelimit import SharedSchedule, TokenBucket, _bucket_for

_FAST = settings(
    max_examples=200,
    derandomize=True,
    database=None,
    deadline=None,
    suppress_health_check=[HealthCheck.function_scoped_fixture],
)

_LABEL = st.from_regex(r"[a-z0-9]([a-z0-9-]{0,10}[a-z0-9])?", fullmatch=True)


@pytest.fixture(autouse=True)
def _reset():
    _ratelimit.reset()
    yield
    _ratelimit.reset()


class _Clock:
    def __init__(self, t: float = 0.0) -> None:
        self.t = t
        self.waits: list[float] = []

    def now(self) -> float:
        return self.t

    async def sleep(self, dt: float) -> None:
        assert len(self.waits) < 10_000, "acquire is spinning"
        self.waits.append(dt)
        self.t += dt


# --- choosing a bucket ------------------------------------------------------------------


@_FAST
@given(service=st.text(max_size=20), url=st.text(max_size=80))
@example(service="NCBI x", url="http://[::1")
@example(service="", url="https://Ｅ.ncbi.nlm.nih.gov/")
@example(service="", url="https://a。b/")
def test_choosing_a_bucket_never_raises_and_names_one(service: str, url: str) -> None:
    host, path = _ratelimit._host_path(url)
    assert host == host.lower()
    assert not host.endswith(".")
    name = _bucket_for(service, url)
    assert name  # every request has a bucket
    if not host:
        assert name == ("ncbi" if service.startswith("NCBI") else "default")


@_FAST
@given(
    labels=st.lists(_LABEL, max_size=3),
    upper=st.lists(st.booleans(), min_size=40, max_size=40),
    dot=st.sampled_from([".", "。", "．", "｡"]),
    trailing=st.booleans(),
    port=st.sampled_from(["", ":443", ":8080"]),
    service=st.text(max_size=12),
    path=st.from_regex(r"(/[a-z0-9._-]{0,8}){0,3}", fullmatch=True),
)
def test_every_ncbi_host_however_written_is_paced_as_ncbi(
    labels, upper, dot, trailing, port, service, path
) -> None:
    host = dot.join([*labels, "ncbi", "nlm", "nih", "gov"]) + ("." if trailing else "")
    host = "".join(c.upper() if u else c for c, u in zip(host, upper * 4, strict=False))
    assert _bucket_for(service, f"https://{host}{port}{path}") == "ncbi"


@_FAST
@given(
    labels=st.lists(_LABEL, min_size=1, max_size=4),
    trailing=st.booleans(),
    service=st.sampled_from(["NCBI esearch (gds)", "GEO suppl listing", "x", ""]),
)
def test_a_host_outside_ncbi_is_its_own_bucket_whatever_the_label(
    labels, trailing, service
) -> None:
    host = ".".join(labels)
    if host == "ncbi.nlm.nih.gov" or host.endswith(".ncbi.nlm.nih.gov"):
        return
    url = f"https://{host}{'.' if trailing else ''}/x"
    # The label is a backstop for a URL with no host; it never moves a host's bucket.
    assert _bucket_for(service, url) == host
    assert _bucket_for(service, url.upper()) == host  # the host is case-insensitive


# --- the token bucket -------------------------------------------------------------------

_STEPS = st.lists(
    st.one_of(
        st.floats(min_value=0.0, max_value=5.0),  # time passes
        st.floats(min_value=-3600.0, max_value=0.0),  # the clock steps back
    ),
    min_size=1,
    max_size=40,
)


@_FAST
@given(
    rate=st.floats(min_value=0.05, max_value=50.0),
    capacity=st.floats(min_value=1.0, max_value=12.0),
    gaps=st.lists(st.floats(min_value=0.0, max_value=3.0), min_size=1, max_size=60),
)
def test_no_window_is_granted_more_than_capacity_plus_rate_times_its_length(
    rate, capacity, gaps
) -> None:
    clk = _Clock()
    bucket = TokenBucket(rate, capacity, now=clk.now, sleep=clk.sleep)
    granted: list[float] = []

    async def run() -> None:
        for gap in gaps:
            clk.t += gap
            await bucket.acquire()
            granted.append(clk.t)
            assert 0.0 <= bucket._tokens <= bucket.capacity

    asyncio.run(run())
    assert len(granted) == len(gaps)
    tol = 1e-6 * max(1.0, granted[-1]) * rate + 1e-6
    for i, start in enumerate(granted):
        for j in range(i, len(granted)):
            # grants i..j inclusive fall in a window of length granted[j] - start
            assert j - i + 1 <= capacity + rate * (granted[j] - start) + tol + _ratelimit._EPS


@_FAST
@given(
    rate=st.floats(min_value=0.05, max_value=50.0),
    capacity=st.floats(min_value=1.0, max_value=12.0),
    steps=_STEPS,
)
@example(rate=2.0, capacity=1.0, steps=[0.0, -3600.0])
def test_a_lone_caller_never_waits_more_than_a_period_whatever_the_clock_does(
    rate, capacity, steps
) -> None:
    clk = _Clock(1_800_000_000.0)
    bucket = TokenBucket(rate, capacity, now=clk.now, sleep=clk.sleep)

    async def run() -> None:
        for step in steps:
            clk.t += step
            before = clk.t
            await bucket.acquire()
            assert clk.t - before <= 1.0 / rate * (1 + 1e-9) + 1e-6
            assert 0.0 <= bucket._tokens <= bucket.capacity

    asyncio.run(run())


# --- the shared schedule ----------------------------------------------------------------


@_FAST
@given(
    rate=st.floats(min_value=0.5, max_value=100.0),
    gaps=st.lists(st.floats(min_value=0.0, max_value=2.0), min_size=1, max_size=30),
)
def test_shared_slots_are_at_least_a_period_apart(tmp_path_factory, rate, gaps) -> None:
    path = tmp_path_factory.mktemp("s") / "ncbi.schedule"
    clk = _Clock(1_800_000_000.0)
    schedule = SharedSchedule(path, rate, now=clk.now, sleep=clk.sleep)
    slots: list[float] = []
    for gap in gaps:
        clk.t += gap
        wait = schedule._claim()
        horizon = max(_ratelimit._MAX_AHEAD, _ratelimit._MAX_QUEUE / rate)
        assert 0.0 <= wait <= horizon + 1.0 / rate
        slots.append(clk.t + wait)
    for a, b in zip(slots, slots[1:], strict=False):
        assert b - a >= 1.0 / rate - 1e-6


@_FAST
@given(content=st.binary(max_size=40) | st.text(max_size=30).map(str.encode))
@example(content=b"inf")
@example(content=b"-inf")
@example(content=b"1e400")
@example(content=b" 1800000005.5\n")
@example(content=b"\xff\xfe")
def test_whatever_the_schedule_file_holds_a_claim_waits_within_the_horizon(
    tmp_path_factory, content: bytes
) -> None:
    path = Path(tmp_path_factory.mktemp("s")) / "ncbi.schedule"
    path.write_bytes(content)
    now = 1_800_000_000.0
    schedule = SharedSchedule(path, 4.0, now=lambda: now)
    wait = schedule._claim()
    assert 0.0 <= wait <= _ratelimit._MAX_AHEAD
    assert float(path.read_bytes()) == pytest.approx(now + wait + 0.25)
