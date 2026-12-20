"""Per-upstream async rate limiting.

Paces outbound requests per upstream so we never trip a documented rate limit.
NCBI allows 3 req/s anonymously, 10 with an API key — a PER-ACCOUNT/IP ceiling
shared across every NCBI host, so all NCBI traffic draws from ONE schedule. The
bucket is chosen by request HOST rather than by service label, because the host
is what the upstream actually throttles. Buckets live at module level and persist
across tool calls within the long-lived stdio process. ``acquire`` is called
inside ``_http._retrying`` so every upstream request — and every retry — spends a
token.

Every other host has its own bucket. They shared one 10 req/s bucket until
2026-10-17, so a search's ~34 requests to some 18 hosts queued behind one another
for up to 2.4 s, while two hosts' documented limits went unenforced: Zenodo's search
(30 a minute per IP) and DataCite (500 per 5 minutes per IP, unidentified; both
checked 2026-10-17). Those two are now paced within them, in this process; a
search's few requests to them still go at once.

The NCBI schedule is shared by every server process on the machine (a lock file
holding the next free slot), because NCBI counts the IP, not the process: three
processes each pacing themselves at 3/s sent 9/s, and every page of three
concurrent five-search runs lost a stream to HTTP 429, one 1,652 hits to 0
(2026-10-07). A user with several Claude sessions is three processes.
"""

from __future__ import annotations

import asyncio
import logging
import math
import os
import time
import weakref
from collections.abc import Awaitable, Callable
from pathlib import Path

import httpx

try:
    import fcntl
except ImportError:  # Windows: no flock, so NCBI is paced per process
    fcntl = None  # type: ignore[assignment]

logger = logging.getLogger(__name__)

_DEFAULT_RATE = 10.0
_EPS = 1e-9
# Where the shared schedules live; tests point it at a temporary directory so they
# never wait on, or delay, a live server on the same machine.
STATE_DIR_ENV = "DATA_AGGREGATOR_MCP_STATE_DIR"
# A next slot further ahead than both of these is a clock that jumped back or a corrupt
# file, not a queue: 30 s is the longest a jump may stall the next request, and 90
# requests is more than all sessions queue. Resetting a real queue re-issues slots it
# already granted (a burst over NCBI's ceiling), so a slot within either is honoured.
# The 30 s alone, set when NCBI was paced at 3/s, held only 60 requests at 2/s: two
# sessions' pages of 35 organisms (70 claims) were reset and the 62nd went out beside
# the 1st (2026-12-19).
_MAX_AHEAD = 30.0
_MAX_QUEUE = 90


# Rate is sampled once at bucket-creation time (first request); a key added
# after the process starts requires a restart to take effect.
#
# Paced at two thirds of NCBI's documented ceiling (3/s, 10/s with a key), because
# arrival jitter bunches evenly spaced requests: one process spacing keyless requests
# exactly 1/3 s apart drew HTTP 429 on 3 to 4 of 18 in each of three trials, at 2.5/s on
# 1 of 54, at 2/s on none of 54 (2026-10-07). The keyed rate is the same fraction,
# unmeasured.
_NCBI_HEADROOM = 2 / 3


def _ncbi_rate() -> float:
    return (10.0 if os.environ.get("NCBI_API_KEY") else 3.0) * _NCBI_HEADROOM


class TokenBucket:
    """Classic token bucket. ``now``/``sleep`` are injectable for deterministic
    tests; a single lock serializes refill+consume so concurrent fan-out callers
    can't double-spend."""

    def __init__(
        self,
        rate: float,
        capacity: float | None = None,
        *,
        now: Callable[[], float] = time.monotonic,
        sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
    ) -> None:
        self.rate = rate
        self.capacity = capacity if capacity is not None else max(rate, 1.0)
        self._tokens = self.capacity
        self._now = now
        self._sleep = sleep
        self._updated = now()
        # The exact form of the state above, see acquire: the time the bucket would have
        # been empty had it never filled, and the tokens spent since. ``_left`` is the
        # (_tokens, _updated) acquire last wrote; any other pair was set from outside.
        self._empty_at = 0.0
        self._spent = 0
        self._left: tuple[float, float] | None = None
        # One lock PER EVENT LOOP. The bucket is module-level and outlives any single
        # loop, but an asyncio.Lock binds to the loop of its first contended use, so a
        # single shared lock made the next ``asyncio.run`` raise RuntimeError. Token
        # state stays shared across loops — pacing is a property of the upstream.
        self._locks: weakref.WeakKeyDictionary[asyncio.AbstractEventLoop, asyncio.Lock] = (
            weakref.WeakKeyDictionary()
        )

    def _lock(self) -> asyncio.Lock:
        loop = asyncio.get_running_loop()
        lock = self._locks.get(loop)
        if lock is None:
            lock = self._locks[loop] = asyncio.Lock()
        return lock

    async def acquire(self) -> None:
        async with self._lock():
            now = self._now()
            # The tokens are kept exactly as (now - empty_at) * rate - spent: each token
            # comes due at empty_at + k / rate, one rounding however long the bucket stays
            # busy and whenever its callers come back. Carried forward as tokens plus the
            # time since the last call, each refill's rounding was added to the next, and
            # Zenodo search's 27th request of a minute (DataCite's 450th of five) came due
            # just past its window once callers returned any later than the instant due.
            if self._left != (self._tokens, self._updated):
                self._empty_at, self._spent = self._updated - self._tokens / self.rate, 0
            if now < self._updated:
                # A clock stepped back (NTP on the wall clock SharedSchedule's fallback
                # runs on) refills nothing; it must not take tokens away either, or the
                # next request waits as long as the step.
                self._empty_at -= self._updated - now
            tokens = (now - self._empty_at) * self.rate - self._spent
            if tokens > self.capacity:  # full: what was spent before no longer counts
                self._empty_at, self._spent = now - self.capacity / self.rate, 0
                tokens = self.capacity
            # Tolerance: a shortfall whose wait the clock cannot show is no shortfall.
            # Refill arithmetic lands on 0.9999999999999998 tokens (~7e-17 s at t~1), and
            # at a wall clock's magnitude empty_at itself is rounded to ~2.4e-7 s, short
            # by up to that times the rate: a few of the clock's ulps, in tokens.
            if tokens >= 1.0 - max(_EPS, 4 * math.ulp(now) * self.rate):
                self._tokens, self._updated = max(0.0, tokens - 1.0), now
            else:
                # Recorded before the sleep: a waiter cancelled in it has taken no token.
                self._tokens, self._updated = max(0.0, tokens), now
                self._left = (self._tokens, self._updated)
                wait = max(0.0, self._empty_at + (self._spent + 1) / self.rate - now)
                await self._sleep(wait)
                # The sleep paid for the missing fraction: spend the token without reading
                # the clock again. At a wall clock's magnitude (~1.8e9 s, resolution
                # ~2.4e-7 s) a re-read finds it short by a rounding error and sleeps for
                # less than the clock can show, again and again. The token was full at
                # ``now + wait``; time slept past that refills the next one.
                self._tokens, self._updated = 0.0, now + wait
            self._spent += 1
            self._left = (self._tokens, self._updated)


def state_dir() -> Path:
    """``$DATA_AGGREGATOR_MCP_STATE_DIR``, else the directory ``fetch`` downloads into."""
    if configured := os.environ.get(STATE_DIR_ENV):
        return Path(configured)
    return Path.home() / ".cache" / "data-aggregator-mcp"


class SharedSchedule:
    """Requests spaced ``1/rate`` apart across every process sharing ``path``, with no
    burst: NCBI's "3 requests per second" is broken by a token bucket's burst of 3
    followed by its refill. Each acquire claims the next free slot under an exclusive
    ``flock`` and sleeps until it.

    Where the file cannot be locked (no ``fcntl``, or an unwritable directory) it paces
    this process alone, without a burst, and logs why once."""

    def __init__(
        self,
        path: Path,
        rate: float,
        *,
        now: Callable[[], float] = time.time,
        sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
    ) -> None:
        self.path = path
        self.rate = rate
        self._now = now  # wall clock: the one clock every process shares
        self._sleep = sleep
        self._local: TokenBucket | None = None if fcntl else self._per_process()

    def _per_process(self) -> TokenBucket:
        return TokenBucket(self.rate, 1.0, now=self._now, sleep=self._sleep)

    async def acquire(self) -> None:
        if self._local is None:
            try:
                wait = await asyncio.to_thread(self._claim)
            except OSError as exc:
                # Every request of a fan-out may have been claiming when the first failed:
                # only the first builds the bucket, so the rest queue in it, not in fresh,
                # full ones of their own, and the warning is logged once.
                if self._local is None:
                    logger.warning(
                        "NCBI requests are paced in this process only: cannot lock %s (%s)",
                        self.path,
                        exc,
                    )
                    self._local = self._per_process()
            else:
                if wait > 0:
                    await self._sleep(wait)
                return
        await self._local.acquire()

    def _claim(self) -> float:
        """Take the next free slot; return how long to wait for it."""
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with open(self.path, "a+b") as f:
            fcntl.flock(f, fcntl.LOCK_EX)
            try:
                f.seek(0)
                now = self._now()
                try:
                    free = float(f.read())
                except ValueError:  # first use, or a file that is not ours
                    free = now
                if free - now > max(_MAX_AHEAD, _MAX_QUEUE / self.rate):
                    free = now
                slot = max(now, free)
                f.seek(0)
                f.truncate()
                f.write(repr(slot + 1.0 / self.rate).encode())
                f.flush()
            finally:
                fcntl.flock(f, fcntl.LOCK_UN)
        return slot - now


# Documented limits per IP, as (requests, window in seconds, burst), checked 2026-10-17.
# Zenodo's applies to its search alone. A bucket of capacity ``burst`` refilling
# ``(requests - burst) / window`` per second grants at most ``requests`` in any window,
# and lets a search's few requests go at once. Each is paced at 90% of the limit, an
# unmeasured margin for requests that reach the host later than they were granted.
_DOCUMENTED: dict[str, tuple[int, float, int]] = {
    "zenodo-search": (27, 60.0, 4),
    "datacite": (450, 300.0, 10),
}
_ZENODO_SEARCH = ("zenodo.org", "/api/records")

_BUCKETS: dict[str, TokenBucket | SharedSchedule] = {}


_NCBI_DOMAIN = "ncbi.nlm.nih.gov"


def _host_path(url: str) -> tuple[str, str]:
    """Lowercase host and path of ``url``, "" for what it lacks. Never raises — pacing
    must not be the thing that breaks a request.

    Read as httpx reads it, so the host is the one the request is sent to: httpx maps an
    ideographic full stop to a dot (``eutils。ncbi。nlm。nih。gov`` is NCBI), and a
    trailing dot names the same host. A URL httpx refuses to send has no host here."""
    try:
        parts = httpx.URL(url)
    except httpx.InvalidURL:
        return "", ""
    return parts.host.rstrip("."), parts.path


def _bucket_for(service: str, url: str) -> str:
    """Pick the token bucket for a request.

    Keyed on the HOST, because that is what the upstream throttles: NCBI's ceiling is per
    account/IP across all of its hosts, and our service label is only a display string for
    error messages. Keying on the label instead let ``GEO suppl listing`` — which fetches
    from ftp.ncbi.nlm.nih.gov — draw from the default bucket at 10 req/s, over three times
    NCBI's keyless ceiling, purely because of what the call was named.

    The label check is kept as a conservative backstop for a URL we cannot parse. It can
    only ever add pacing, never remove it.

    Zenodo's search and DataCite have their documented limits (``_DOCUMENTED``); every
    other host has a bucket of its own, named by the host.
    """
    host, path = _host_path(url)
    if host == _NCBI_DOMAIN or host.endswith("." + _NCBI_DOMAIN):
        return "ncbi"
    if (host, path.removesuffix("/")) == _ZENODO_SEARCH:
        return "zenodo-search"
    if host == "api.datacite.org":
        return "datacite"
    if host:
        return host
    return "ncbi" if service.startswith("NCBI") else "default"


async def acquire(service: str, url: str) -> None:
    name = _bucket_for(service, url)
    bucket = _BUCKETS.get(name)
    if bucket is None:
        if name == "ncbi":
            bucket = SharedSchedule(state_dir() / "ncbi.schedule", _ncbi_rate())
        elif name in _DOCUMENTED:
            requests, window, burst = _DOCUMENTED[name]
            bucket = TokenBucket((requests - burst) / window, burst)
        else:
            bucket = TokenBucket(_DEFAULT_RATE)
        _BUCKETS[name] = bucket
    await bucket.acquire()


def reset() -> None:
    """Clear all buckets (test isolation)."""
    _BUCKETS.clear()
