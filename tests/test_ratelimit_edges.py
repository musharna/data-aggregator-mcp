"""Edge inputs of ``_ratelimit``: hosts written another way, clocks that step back, and
a schedule that cannot be locked when many requests arrive at once.

Each test was seen to fail on the code before its fix (2026-12-15):

- a host written with a trailing dot or an ideographic full stop reaches the same server
  (httpx connects to ``eutils.ncbi.nlm.nih.gov``) but was paced in a bucket of its own,
  at the default 10/s, five times NCBI's keyless pace;
- a wall clock stepped back an hour made the per-process NCBI fallback (always used on
  Windows) wait an hour for its next token;
- a fan-out reaching an unlockable schedule at once logged the warning once per request
  and gave each request a fresh, full bucket, so they all went at once.
"""

from __future__ import annotations

import asyncio
import importlib.util
import logging
import sys
import threading

import httpx
import pytest

from data_aggregator_mcp import _ratelimit
from data_aggregator_mcp._ratelimit import SharedSchedule, TokenBucket, _bucket_for
from tests.test_ratelimit import FakeClock, InjectedSleepOnly


@pytest.fixture(autouse=True)
def _reset():
    _ratelimit.reset()
    yield
    _ratelimit.reset()


class YieldingClock(FakeClock):
    """sleep() advances virtual time AND yields, so concurrent acquirers interleave."""

    async def sleep(self, dt: float) -> None:
        await super().sleep(dt)
        await asyncio.sleep(0)


# --- the bucket follows the host httpx connects to -------------------------------------

_SAME_SERVER = [
    # (as written, the bucket of the host as usually written)
    ("https://eutils.ncbi.nlm.nih.gov./entrez/eutils/esearch.fcgi", "ncbi"),
    ("https://EUTILS.NCBI.NLM.NIH.GOV.:443/entrez/eutils/esearch.fcgi", "ncbi"),
    ("https://eutils。ncbi。nlm。nih。gov/entrez/eutils/esearch.fcgi", "ncbi"),
    ("https://eutils．ncbi．nlm．nih．gov/entrez/eutils/esearch.fcgi", "ncbi"),
    ("https://ftp.ncbi.nlm.nih.gov./geo/series/GSE1nnn/GSE1/suppl/", "ncbi"),
    ("https://zenodo.org./api/records", "zenodo-search"),
    ("https://zenodo。org/api/records/", "zenodo-search"),
    ("https://api.datacite.org./dois", "datacite"),
    ("https://api.gbif.org./v1/dataset/search", "api.gbif.org"),
]


@pytest.mark.parametrize(("url", "bucket"), _SAME_SERVER)
def test_a_host_written_another_way_shares_its_hosts_bucket(url: str, bucket: str) -> None:
    assert _bucket_for("x", url) == bucket
    # Positive control: the host as usually written is in that bucket too.
    usual = str(httpx.URL(url).copy_with(host=httpx.URL(url).host.rstrip(".")))
    assert _bucket_for("x", usual) == bucket


async def test_the_bucket_is_the_one_of_the_host_the_request_reached() -> None:
    """Drive real httpx (a mock transport, no network) and compare the bucket of the URL
    as written with the bucket of the URL the request was actually sent to."""
    reached: list[httpx.URL] = []

    def answer(request: httpx.Request) -> httpx.Response:
        reached.append(request.url)
        return httpx.Response(200)

    async with httpx.AsyncClient(transport=httpx.MockTransport(answer)) as client:
        for url, _ in _SAME_SERVER:
            await client.get(url)
    for (url, bucket), sent in zip(_SAME_SERVER, reached, strict=True):
        dotless = str(sent.copy_with(host=sent.host.rstrip(".")))
        assert _bucket_for("x", url) == _bucket_for("x", dotless) == bucket, (url, sent)


def test_lookalike_hosts_still_get_buckets_of_their_own() -> None:
    """The control for the normalization: it must not pull a different host into NCBI's
    bucket, nor push NCBI out of it."""
    assert _bucket_for("x", "https://ncbi.nlm.nih.gov.example.com./a") == (
        "ncbi.nlm.nih.gov.example.com"
    )
    assert _bucket_for("x", "https://notncbi.nlm.nih.gov./a") == "notncbi.nlm.nih.gov"
    assert _bucket_for("x", "https://zenodo.org./api/records/1") == "zenodo.org"
    assert _bucket_for("x", "https://eutils.ncbi.nlm.nih.gov/a") == "ncbi"


@pytest.mark.parametrize(
    "url",
    [
        "",
        "not a url",
        "http://[::1",  # urlsplit raises ValueError
        "https://ＥＵＴＩＬＳ.ncbi.nlm.nih.gov/x",  # httpx refuses
        "https://./x",  # a host of only a dot
        "\x00",
    ],
)
def test_a_url_httpx_cannot_parse_is_paced_by_its_label(url: str) -> None:
    """Pacing never raises: what httpx refuses to send is paced by the label."""
    assert _bucket_for("NCBI esearch (geo)", url) == "ncbi"
    assert _bucket_for("Zenodo search", url) == "default"


def test_host_path_reads_host_and_path_as_httpx_does() -> None:
    assert _ratelimit._host_path("https://Zenodo.ORG./x") == ("zenodo.org", "/x")
    assert _ratelimit._host_path("https://user:pw@api.gbif.org:8443/v1?q=1#f") == (
        "api.gbif.org",
        "/v1",
    )
    assert _ratelimit._host_path("/relative/path") == ("", "/relative/path")
    assert _ratelimit._host_path("http://[::1") == ("", "")


# --- a clock that steps back -----------------------------------------------------------


async def test_a_clock_stepped_back_does_not_take_tokens_away() -> None:
    clk = FakeClock()
    clk.t = 10_000.0
    b = TokenBucket(rate=2.0, capacity=1.0, now=clk.now, sleep=clk.sleep)
    await b.acquire()
    clk.t -= 3600.0  # NTP steps the wall clock back an hour
    stepped = clk.t
    await b.acquire()
    assert clk.t - stepped == pytest.approx(0.5)  # one period, not an hour and a half
    # Positive control: forward time still refills, capped at capacity.
    clk.t += 60.0
    before = clk.t
    await b.acquire()
    assert clk.t == before
    await b.acquire()
    assert clk.t - before == pytest.approx(0.5)


async def test_the_per_process_ncbi_schedule_survives_a_wall_clock_step_back(
    tmp_path, monkeypatch
) -> None:
    """Without ``fcntl`` (Windows) NCBI is paced by a TokenBucket on the WALL clock, the
    one clock NTP steps; the step back waited as long as the step."""
    monkeypatch.setattr(_ratelimit, "fcntl", None)
    monkeypatch.setattr(_ratelimit, "TokenBucket", InjectedSleepOnly)
    clk = FakeClock()
    clk.t = 1_800_000_000.0
    schedule = SharedSchedule(tmp_path / "ncbi.schedule", 2.0, now=clk.now, sleep=clk.sleep)
    await schedule.acquire()
    await schedule.acquire()
    assert clk.t == pytest.approx(1_800_000_000.5)  # positive control: paced, no burst
    clk.t -= 3600.0
    stepped = clk.t
    await schedule.acquire()
    assert clk.t - stepped == pytest.approx(0.5)
    assert not (tmp_path / "ncbi.schedule").exists()


async def test_without_fcntl_the_module_imports_and_paces_ncbi_per_process(
    tmp_path, monkeypatch
) -> None:
    """Windows has no ``fcntl``. A fresh copy of the module is loaded with it blocked (not
    a reload, which would swap the classes other tests hold) and must still import, build
    the NCBI schedule as a per-process bucket on the clock it is given, and touch no file."""
    monkeypatch.setitem(sys.modules, "fcntl", None)  # import fcntl -> ImportError
    spec = importlib.util.spec_from_file_location("_ratelimit_without_fcntl", _ratelimit.__file__)
    assert spec is not None and spec.loader is not None
    windows = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(windows)
    assert windows.fcntl is None
    assert _ratelimit.fcntl is not None  # positive control: this platform has it
    clk = FakeClock()
    clk.t = 1_800_000_000.0
    schedule = windows.SharedSchedule(tmp_path / "ncbi.schedule", 2.0, now=clk.now, sleep=clk.sleep)
    assert isinstance(schedule._local, windows.TokenBucket)
    for _ in range(3):
        await schedule.acquire()
    assert clk.t == pytest.approx(1_800_000_001.0)  # one at once, then half a second each
    assert not (tmp_path / "ncbi.schedule").exists()


@pytest.mark.parametrize("rate", [3.0, 2.0, 20 / 3, 10.0])
async def test_a_bucket_on_the_wall_clock_spends_the_token_its_sleep_paid_for(rate) -> None:
    """At today's epoch a float second has a resolution of ~2.4e-7 s. A bucket that slept
    exactly its shortfall and then re-measured the clock found the token still short by a
    rounding error (3/s: 8e-7 tokens, far above the epsilon), slept for 8e-8 s, which the
    clock cannot represent, and never returned on a clock that moves only by its sleeps.
    The per-process NCBI fallback runs on this clock."""
    clk = FakeClock()
    clk.t = 1_800_000_000.0
    b = TokenBucket(rate=rate, capacity=1.0, now=clk.now, sleep=clk.sleep)
    for _ in range(5):
        await b.acquire()
    assert clk.t - 1_800_000_000.0 == pytest.approx(4 / rate, abs=1e-6)
    assert clk.naps == 4  # one sleep per paced token, not a spin
    # Positive control: an idle second refills it, so the next goes at once.
    clk.t += 1.0
    before = clk.t
    await b.acquire()
    assert clk.t == before


# --- an unlockable schedule met by a fan-out --------------------------------------------


async def test_a_fan_out_meeting_an_unlockable_schedule_shares_one_bucket_and_one_warning(
    tmp_path, caplog, monkeypatch
) -> None:
    monkeypatch.setattr(_ratelimit, "TokenBucket", InjectedSleepOnly)
    blocker = tmp_path / "a-file"
    blocker.write_text("")
    clk = YieldingClock()
    schedule = SharedSchedule(blocker / "ncbi.schedule", 2.0, now=clk.now, sleep=clk.sleep)
    # A claim that fails fast can finish before the next request starts its own, so the
    # overlap is held open: every claim thread waits for all four, then makes the real
    # claim, which fails on the file standing where the directory should be.
    together = threading.Barrier(4, timeout=5)
    claim = schedule._claim

    def overlapping_claim() -> float:
        together.wait()
        return claim()

    monkeypatch.setattr(schedule, "_claim", overlapping_claim)
    granted: list[float] = []

    async def one() -> None:
        await schedule.acquire()
        granted.append(clk.t)

    with caplog.at_level(logging.WARNING, logger="data_aggregator_mcp._ratelimit"):
        await asyncio.gather(*(one() for _ in range(4)))
    warnings = [r.getMessage() for r in caplog.records]
    assert len(warnings) == 1, warnings
    # Positive control: the first goes at once; the rest are spaced half a second apart.
    assert granted == pytest.approx([0.0, 0.5, 1.0, 1.5])
    local = schedule._local
    await schedule.acquire()  # later requests keep that same bucket
    assert schedule._local is local
    assert clk.t == pytest.approx(2.0)


async def test_a_lockable_schedule_met_by_a_fan_out_spaces_every_request(tmp_path) -> None:
    """The same fan-out with a lockable file: spaced through the file, no fallback."""
    clk = FakeClock()
    clk.t = 1000.0
    waits: list[float] = []

    async def sleep(dt: float) -> None:
        waits.append(dt)

    schedule = SharedSchedule(tmp_path / "s", 4.0, now=clk.now, sleep=sleep)
    await asyncio.gather(*(schedule.acquire() for _ in range(4)))
    assert sorted(waits) == pytest.approx([0.25, 0.5, 0.75])
    assert schedule._local is None
