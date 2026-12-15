"""State-machine audit: every stateful lifecycle in the server, driven through its
transitions, its illegal transitions and its repeated events.

The lifecycles covered, and where each lives:

* a cache entry: absent -> live -> expired (removed) -> live again (``_cache.TTLCache``);
* a rate-limit bucket: full -> drained -> refilled, never past capacity
  (``_ratelimit.TokenBucket``), and the NCBI schedule's one-way move from the shared
  lock file to per-process pacing (``_ratelimit.SharedSchedule``);
* one upstream request: attempt -> retry -> success, or -> a typed terminal error
  (``_http._retrying``);
* one fetched file: downloaded -> resumed -> forced again, skipped, or failed with its
  partial removed (``fetch.fetch_files``);
* a shared in-flight request: pending -> answered -> forgotten (``massive._once``);
* a search stream across pages: offset + ahead -> advanced, failed (state kept) or
  exhausted (no cursor) (``router._fetch_page``), and a cursor replayed twice;
* a DuckDB query: running -> done, or cancelled -> interrupted until its thread ends
  (``duckquery._interruptible``);
* a record's version: unknown / latest -> superseded (``models.derive_version_status``).

No test touches the network: every HTTP exchange goes through ``httpx.MockTransport``.
Each test that records a bug is a strict xfail whose reason names it; its positive
control (the legitimate path) runs first in the same test, so the xfail can only be
satisfied by the bug's own assertion.
"""

from __future__ import annotations

import asyncio
import gzip
import hashlib
import threading
import types
from pathlib import Path

import httpx
import pytest

from data_aggregator_mcp import _http, _ratelimit, duckquery, egress, fetch, massive, router
from data_aggregator_mcp._cache import MISS, TTLCache
from data_aggregator_mcp._ratelimit import SharedSchedule, TokenBucket
from data_aggregator_mcp._relevance import MatchTiers
from data_aggregator_mcp.errors import (
    DataAggregatorError,
    NotFoundError,
    RateLimitError,
    UpstreamUnavailableError,
)
from data_aggregator_mcp.models import DataResource, FileEntry, Link, derive_version_status

# Captured at import: several tests replace ``asyncio.sleep`` (the module attribute every
# ``asyncio.sleep`` call reads) to record backoff, and a tick must still yield the loop.
_yield_loop = asyncio.sleep


async def _ticks(n: int = 5) -> None:
    for _ in range(n):
        await _yield_loop(0)


class _Clock:
    """Virtual time: ``sleep`` records the wait and advances the clock by it."""

    def __init__(self, t: float = 1000.0) -> None:
        self.t = t
        self.waits: list[float] = []

    def now(self) -> float:
        return self.t

    async def sleep(self, dt: float) -> None:
        assert len(self.waits) < 50, f"pacing is spinning: {self.waits[-5:]}"
        self.waits.append(round(dt, 6))
        self.t += dt


# --- cache entry: absent -> live -> expired -> live again ---------------------------------


def test_a_cache_entry_lives_until_exactly_its_deadline_then_is_removed_and_can_live_again():
    clock = [100.0]
    cache = TTLCache(maxsize=4, ttl=10.0, now=lambda: clock[0])
    assert cache.get("k") is MISS  # absent
    cache.set("k", "v1")
    clock[0] = 109.999
    assert cache.get("k") == "v1"  # live one tick before the deadline
    clock[0] = 110.0
    assert cache.get("k") is MISS  # dead AT the deadline (>=), not one tick after
    assert list(cache._data) == []  # and the dead entry is gone, not left to occupy a slot
    cache.set("k", "v2")  # a new life with a new deadline: 120
    clock[0] = 119.999
    assert cache.get("k") == "v2"
    clock[0] = 120.0
    assert cache.get("k") is MISS


def test_setting_a_live_key_again_moves_its_deadline_and_does_not_add_a_slot():
    clock = [0.0]
    cache = TTLCache(maxsize=2, ttl=10.0, now=lambda: clock[0])
    cache.set("k", 1)
    clock[0] = 5.0
    cache.set("k", 2)  # repeated event: the deadline moves to 15
    assert len(cache._data) == 1
    clock[0] = 12.0
    assert cache.get("k") == 2  # past the first deadline (10), before the second (15)
    clock[0] = 15.0
    assert cache.get("k") is MISS


def test_a_hit_refreshes_recency_but_never_the_deadline():
    clock = [0.0]
    cache = TTLCache(maxsize=2, ttl=10.0, now=lambda: clock[0])
    cache.set("a", "A")
    clock[0] = 1.0
    cache.set("b", "B")
    clock[0] = 2.0
    assert cache.get("a") == "A"  # "a" is now the most recently used
    cache.set("c", "C")  # over maxsize: the least recently used ("b") goes
    assert (cache.get("b"), cache.get("a"), cache.get("c")) == (MISS, "A", "C")
    clock[0] = 10.0  # "a" was set at 0: the hit at 2 did not extend it
    assert cache.get("a") is MISS
    assert cache.get("c") == "C"  # positive control: "c", set at 2, lives to 12


def test_a_disabled_cache_never_holds_an_entry_however_often_it_is_set():
    disabled = TTLCache(maxsize=4, ttl=0.0, now=lambda: 0.0)
    for v in range(3):
        disabled.set("k", v)
    # Nothing stored at all, not stored-and-expired-on-read: checked before any get.
    assert list(disabled._data) == []
    assert disabled.get("k") is MISS
    enabled = TTLCache(maxsize=4, ttl=1.0, now=lambda: 0.0)  # positive control
    enabled.set("k", None)
    assert enabled.get("k") is None  # a stored None is a hit, distinct from MISS


# --- rate-limit bucket: full -> drained -> refilled, never past capacity ------------------


async def test_a_bucket_drains_waits_for_each_token_and_banks_no_more_than_capacity():
    clock = _Clock(0.0)
    bucket = TokenBucket(2.0, 2.0, now=clock.now, sleep=clock.sleep)
    for _ in range(3):
        await bucket.acquire()
    assert clock.waits == [0.5]  # two tokens at once, the third half a second later
    clock.t += 3600.0  # idle an hour: refill stops at capacity, it does not bank 7200
    clock.waits.clear()
    for _ in range(3):
        await bucket.acquire()
    assert clock.waits == [0.5]


async def test_the_ncbi_schedules_move_to_per_process_pacing_is_one_way(tmp_path, monkeypatch):
    clock = _Clock()
    claims: list[int] = []
    working = SharedSchedule(tmp_path / "ok" / "ncbi.schedule", 4.0, now=clock.now)
    real_claim = working._claim

    def counted() -> float:
        claims.append(1)
        return real_claim()

    monkeypatch.setattr(working, "_claim", counted)
    working._sleep = clock.sleep
    for _ in range(3):
        await working.acquire()
    assert (len(claims), working._local) == (3, None)  # positive control: claims each time

    broken = SharedSchedule(tmp_path / "x" / "ncbi.schedule", 4.0, now=clock.now)
    broken._sleep = clock.sleep
    refused: list[int] = []

    def refuse() -> float:
        refused.append(1)
        raise OSError("read-only file system")

    monkeypatch.setattr(broken, "_claim", refuse)
    for _ in range(3):
        await broken.acquire()
    # One refusal moves it to the per-process bucket, and it stays there: the lock is
    # not tried again (and the warning is not repeated) on every request.
    assert len(refused) == 1
    assert isinstance(broken._local, TokenBucket)
    assert (broken._local.rate, broken._local.capacity) == (4.0, 1.0)


@pytest.mark.xfail(
    strict=True,
    reason=(
        "SharedSchedule's per-process fallback paces on the wall clock with no "
        "_MAX_AHEAD guard: a clock stepped back N seconds stalls the next NCBI request ~N s"
    ),
)
async def test_a_wall_clock_step_back_does_not_stall_the_per_process_ncbi_fallback(tmp_path):
    # Positive control: the shared schedule treats a slot far ahead of a clock that
    # jumped back as a broken clock, not a queue, and grants the request at once.
    clock = _Clock(1000.0)
    shared = SharedSchedule(tmp_path / "s", 2.0, now=clock.now, sleep=clock.sleep)
    await shared.acquire()
    clock.t = 400.0  # NTP steps the clock back ten minutes
    await shared.acquire()
    assert clock.waits == []

    # The fallback (an unlockable state directory) is the same schedule, so the same
    # step back must not cost more than the queue horizon either.
    blocker = tmp_path / "a-file"
    blocker.write_text("")
    clock = _Clock(1000.0)
    fallback = SharedSchedule(blocker / "ncbi.schedule", 2.0, now=clock.now, sleep=clock.sleep)
    await fallback.acquire()
    assert fallback._local is not None  # it did fall back
    assert clock.waits == []
    clock.t = 400.0
    await fallback.acquire()
    # Observed: [600.5] -- the bucket reads the step as -600 s of refill.
    assert sum(clock.waits) <= _ratelimit._MAX_AHEAD, clock.waits


# --- one upstream request: attempt -> retry -> success or typed terminal error ------------


class _Script:
    """A MockTransport handler answering from a script, one entry per request: an int
    status, a ``(status, headers)`` pair, a ``(status, headers, body)`` triple, or an
    exception to raise. Records each request's URL."""

    def __init__(self, *answers: object) -> None:
        self.answers = list(answers)
        self.calls: list[str] = []

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.calls.append(str(request.url))
        answer = self.answers.pop(0) if len(self.answers) > 1 else self.answers[0]
        if isinstance(answer, BaseException):
            raise answer
        if isinstance(answer, int):
            return httpx.Response(answer, text=f"status {answer}")
        status, headers, *body = answer  # type: ignore[misc]
        return httpx.Response(status, headers=headers, content=body[0] if body else b"{}")


@pytest.fixture
def backoff(monkeypatch) -> list[float]:
    """The backoff waits ``_retrying`` asks for, recorded instead of slept."""
    waits: list[float] = []

    async def record(dt: float) -> None:
        waits.append(dt)

    monkeypatch.setattr(_http.asyncio, "sleep", record)
    return waits


_URL = "https://upstream.test/api"


async def _get(script: _Script, **kwargs):
    async with httpx.AsyncClient(transport=httpx.MockTransport(script)) as client:
        return await _http.request_with_retry(client, "GET", _URL, service="Up", **kwargs)


async def test_retryable_statuses_retry_with_doubling_backoff_until_a_success(backoff):
    script = _Script(503, 502, 200)
    resp = await _get(script)
    assert resp.status_code == 200
    assert len(script.calls) == 3
    assert backoff == [1.0, 2.0]


async def test_five_xx_on_every_attempt_ends_down_with_no_sleep_after_the_last(backoff):
    script = _Script(503)
    with pytest.raises(UpstreamUnavailableError) as raised:
        await _get(script)
    assert str(raised.value) == (
        "[UpstreamUnavailableError] Up exhausted 3 retries (last HTTP 503)"
    )
    assert raised.value.down is True
    assert (len(script.calls), backoff) == (3, [1.0, 2.0])
    ok = _Script(200)  # positive control: the same call answered succeeds at once
    assert (await _get(ok)).status_code == 200
    assert len(ok.calls) == 1


async def test_429_on_every_attempt_ends_as_a_rate_limit_not_an_outage(backoff):
    script = _Script(429)
    with pytest.raises(RateLimitError) as raised:
        await _get(script)
    assert str(raised.value) == "[RateLimitError] Up exhausted 3 retries (HTTP 429)"
    assert not isinstance(raised.value, UpstreamUnavailableError)
    assert len(script.calls) == 3
    recovered = _Script(429, 200)  # positive control: one 429 then an answer
    assert (await _get(recovered)).status_code == 200


async def test_retry_after_replaces_the_backoff_and_is_capped_at_a_minute(backoff):
    script = _Script((429, {"Retry-After": "5"}), (503, {"Retry-After": "120"}), 200)
    resp = await _get(script)
    assert resp.status_code == 200
    assert backoff == [5.0, 60.0]


@pytest.mark.parametrize(
    ("status", "error", "message", "down"),
    [
        (404, NotFoundError, "[NotFoundError] Up → HTTP 404: status 404", None),
        (
            400,
            UpstreamUnavailableError,
            "[UpstreamUnavailableError] Up → HTTP 400: status 400",
            False,
        ),
        (
            403,
            UpstreamUnavailableError,
            "[UpstreamUnavailableError] Up → HTTP 403: status 403",
            False,
        ),
    ],
)
async def test_a_terminal_status_is_not_retried(backoff, status, error, message, down):
    script = _Script(status, 200)
    with pytest.raises(error) as raised:
        await _get(script)
    assert str(raised.value) == message
    if down is not None:
        assert raised.value.down is down
    assert (len(script.calls), backoff) == (1, [])
    # Positive control: the same request answered 200 succeeds, in one call.
    ok = _Script(200)
    assert (await _get(ok)).status_code == 200
    assert len(ok.calls) == 1
    # And the 404 sentinel path returns the sentinel after the same one call.
    sentinel = object()
    if status == 404:
        found = _Script(404)
        assert await _get(found, not_found_returns=sentinel) is sentinel
        assert len(found.calls) == 1


async def test_transport_failures_retry_then_end_down_naming_the_tries(backoff):
    flaky = _Script(httpx.ConnectError("boom"), httpx.ReadTimeout("slow"), 200)
    assert (await _get(flaky)).status_code == 200
    assert (len(flaky.calls), backoff) == (3, [1.0, 2.0])
    backoff.clear()
    dead = _Script(httpx.ConnectError("boom"))
    with pytest.raises(UpstreamUnavailableError) as raised:
        await _get(dead)
    assert str(raised.value) == (
        "[UpstreamUnavailableError] Up unreachable after 3 tries: ConnectError('boom')"
    )
    assert raised.value.down is True
    assert (len(dead.calls), backoff) == (3, [1.0, 2.0])


async def test_a_malformed_body_is_retried_then_ends_as_an_answer_not_an_outage(backoff):
    async def run(script: _Script):
        async with httpx.AsyncClient(transport=httpx.MockTransport(script)) as client:
            return await _http.request_json(client, "GET", _URL, service="Up", expect=dict)

    good = _Script((200, {}, b"not json"), (200, {}, b'{"ok": 1}'))
    assert await run(good) == {"ok": 1}
    assert len(good.calls) == 2
    bad = _Script((200, {}, b"[]"))  # a list where a dict was promised, every time
    with pytest.raises(UpstreamUnavailableError) as raised:
        await run(bad)
    assert str(raised.value).startswith(
        "[UpstreamUnavailableError] Up returned an unparseable 200 body after 3 tries: "
        "UnexpectedShapeError('expected dict JSON, got list: []')"
    )
    assert raised.value.down is False  # the host answered: an API change, not an outage
    assert len(bad.calls) == 3


async def test_a_retry_budget_below_one_is_refused_before_any_request(backoff):
    none = _Script(200)
    with pytest.raises(ValueError, match="^max_retries must be at least 1, got 0$"):
        await _get(none, max_retries=0)
    assert none.calls == []
    once = _Script(503)  # positive control: a budget of one is one attempt, no backoff
    with pytest.raises(UpstreamUnavailableError, match="exhausted 1 retries"):
        await _get(once, max_retries=1)
    assert (len(once.calls), backoff) == (1, [])


def _redirects(request: httpx.Request) -> httpx.Response:
    """``/loop`` redirects to itself forever; ``/once`` redirects to ``/ok`` once."""
    if request.url.path == "/loop":
        return httpx.Response(302, headers={"Location": "https://upstream.test/loop"})
    if request.url.path == "/once":
        return httpx.Response(302, headers={"Location": "https://upstream.test/ok"})
    return httpx.Response(200, json={"ok": 1})


def _gzipped(request: httpx.Request) -> httpx.Response:
    """``/good`` is a valid gzip body; ``/bad`` declares gzip and is not."""
    body = gzip.compress(b'{"ok": 1}') if request.url.path == "/good" else b"not gzip at all"
    return httpx.Response(200, headers={"Content-Encoding": "gzip"}, content=body)


@pytest.mark.xfail(
    strict=True,
    reason=(
        "_http._retrying catches only TimeoutException/TransportError: httpx.TooManyRedirects "
        "and httpx.DecodingError (RequestError siblings) escape untyped, not UpstreamUnavailableError"
    ),
)
@pytest.mark.parametrize(
    ("handler", "good", "bad"),
    [(_redirects, "/once", "/loop"), (_gzipped, "/good", "/bad")],
    ids=["redirect-loop", "corrupt-gzip"],
)
async def test_every_request_failure_ends_as_a_typed_error(backoff, handler, good, bad):
    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        # Positive control: the same transport answers the legitimate request.
        ok = await _http.request_json(
            client, "GET", f"https://upstream.test{good}", service="Up", expect=dict
        )
        assert ok == {"ok": 1}
        # Every failure of the request leaves as the package's own error, so the
        # fail-soft callers (``except DataAggregatorError``) can degrade on it.
        with pytest.raises(DataAggregatorError) as raised:
            await _http.request_json(
                client, "GET", f"https://upstream.test{bad}", service="Up", expect=dict
            )
    assert isinstance(raised.value, UpstreamUnavailableError)


@pytest.mark.xfail(
    strict=True,
    reason=(
        "semantic re-rank is fail-soft only for DataAggregatorError: an embedding endpoint "
        "that redirect-loops raises httpx.TooManyRedirects through rerank and the search"
    ),
)
async def test_a_redirect_looping_embedding_endpoint_degrades_the_rerank(backoff, monkeypatch):
    from data_aggregator_mcp import embeddings

    records = [
        DataResource(id=f"z:{i}", source="z", kind="dataset", title=f"t{i}") for i in range(2)
    ]

    def failing(request: httpx.Request) -> httpx.Response:
        if request.url.host == "down.test":
            return httpx.Response(503)
        return httpx.Response(302, headers={"Location": str(request.url)})

    async with httpx.AsyncClient(transport=httpx.MockTransport(failing)) as client:
        # Positive control: an endpoint that answers 503 degrades with a reason.
        monkeypatch.setenv("EMBEDDING_API_BASE", "https://down.test/v1")
        out, reason = await embeddings.rerank(client, "q", records)
        assert out == records
        assert reason == (
            "semantic re-rank unavailable (no embedding endpoint configured or embed failed)"
        )
        # The same degradation for an endpoint that redirects to itself.
        monkeypatch.setenv("EMBEDDING_API_BASE", "https://loop.test/v1")
        out, reason = await embeddings.rerank(client, "q", records)
    assert out == records
    assert reason is not None


# --- one fetched file: downloaded -> resumed -> forced; skipped; failed ------------------


_BODY = b"a,b\n1,2\n"
_MD5 = "md5:" + hashlib.md5(_BODY, usedforsecurity=False).hexdigest()


@pytest.fixture
def public(monkeypatch):
    """Every URL counts as public: the guard resolves DNS, and these hosts are mocks."""

    async def allowed(url: str, *, what: str) -> None:
        return None

    monkeypatch.setattr(egress, "assert_public_url", allowed)


def _record(*files: FileEntry) -> DataResource:
    return DataResource(
        id="zenodo:1", source="zenodo", kind="dataset", title="t", files=list(files)
    )


def _serving(calls: list[str], body: bytes = _BODY):
    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(request.url.path)
        return httpx.Response(200, content=body)

    return handler


async def test_a_file_is_downloaded_then_resumed_then_forced_again(tmp_path, public):
    calls: list[str] = []
    rec = _record(FileEntry(name="t.csv", url="https://files.test/t.csv", checksum=_MD5))
    async with httpx.AsyncClient(transport=httpx.MockTransport(_serving(calls))) as client:
        first = await fetch.fetch_files(client, rec, dest=str(tmp_path))
        second = await fetch.fetch_files(client, rec, dest=str(tmp_path))  # repeated event
        forced = await fetch.fetch_files(client, rec, dest=str(tmp_path), force=True)
    out = str(tmp_path / "zenodo" / "1" / "t.csv")
    assert (first.paths, first.bytes, first.resumed, first.skipped) == ([out], 8, [], [])
    assert (second.paths, second.bytes, second.resumed) == ([out], 0, ["t.csv"])
    assert (forced.paths, forced.bytes, forced.resumed) == ([out], 8, [])
    assert calls == ["/t.csv", "/t.csv"]  # the resume made no request; force did
    assert Path(out).read_bytes() == _BODY


async def test_a_corrupt_copy_on_disk_is_not_resumed_but_downloaded_over(tmp_path, public):
    out = tmp_path / "zenodo" / "1" / "t.csv"
    out.parent.mkdir(parents=True)
    out.write_bytes(b"x" * len(_BODY))  # the right size, the wrong bytes
    calls: list[str] = []
    rec = _record(FileEntry(name="t.csv", url="https://files.test/t.csv", checksum=_MD5))
    async with httpx.AsyncClient(transport=httpx.MockTransport(_serving(calls))) as client:
        result = await fetch.fetch_files(client, rec, dest=str(tmp_path))
    assert (result.resumed, result.bytes, calls) == ([], 8, ["/t.csv"])
    assert out.read_bytes() == _BODY


async def test_entries_that_cannot_be_fetched_are_skipped_and_all_skipped_is_not_found(
    tmp_path, public
):
    calls: list[str] = []
    good = FileEntry(name="t.csv", url="https://files.test/t.csv", size=8)
    no_url = FileEntry(name="gone.csv", url=None)
    no_name = FileEntry(name="../..", url="https://files.test/x")
    async with httpx.AsyncClient(transport=httpx.MockTransport(_serving(calls))) as client:
        mixed = await fetch.fetch_files(client, _record(no_url, good, no_name), dest=str(tmp_path))
        assert mixed.skipped == ["../..", "gone.csv"]
        assert mixed.paths == [str(tmp_path / "zenodo" / "1" / "t.csv")]
        with pytest.raises(NotFoundError) as raised:
            await fetch.fetch_files(client, _record(no_url, no_name), dest=str(tmp_path))
    assert str(raised.value) == (
        "[NotFoundError] zenodo:1: none of the 2 selected file(s) could be fetched "
        "(no download URL or no usable file name): ../.., gone.csv"
    )
    assert calls == ["/t.csv"]


async def test_a_failed_refetch_keeps_the_good_copy_and_leaves_no_partial(tmp_path, public):
    out = tmp_path / "zenodo" / "1" / "t.csv"
    rec = _record(FileEntry(name="t.csv", url="https://files.test/t.csv", checksum=_MD5))
    calls: list[str] = []
    async with httpx.AsyncClient(transport=httpx.MockTransport(_serving(calls))) as client:
        await fetch.fetch_files(client, rec, dest=str(tmp_path))  # positive control
    assert out.read_bytes() == _BODY

    def wrong(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, content=b"tampered")

    async with httpx.AsyncClient(transport=httpx.MockTransport(wrong)) as client:
        with pytest.raises(
            UpstreamUnavailableError, match=r"^\[\w+\] checksum mismatch for t\.csv$"
        ):
            await fetch.fetch_files(client, rec, dest=str(tmp_path), force=True)
    assert out.read_bytes() == _BODY
    # No ``.fetch-*.part`` left behind; the sidecar is the first fetch's.
    assert sorted(p.name for p in out.parent.iterdir()) == [".dataresource.json", "t.csv"]


@pytest.mark.xfail(
    strict=True,
    reason=(
        "fetch._download_one catches only TimeoutException/TransportError: a download URL "
        "that redirect-loops raises a bare httpx.TooManyRedirects out of fetch_files"
    ),
)
async def test_a_redirect_looping_download_fails_as_a_typed_error(tmp_path, public):
    async with httpx.AsyncClient(
        transport=httpx.MockTransport(_redirects), follow_redirects=True
    ) as client:
        once = _record(FileEntry(name="ok.json", url="https://upstream.test/once"))
        result = await fetch.fetch_files(client, once, dest=str(tmp_path))  # positive control
        assert result.bytes == len(b'{"ok":1}')
        loop = _record(FileEntry(name="loop.json", url="https://upstream.test/loop"))
        with pytest.raises(DataAggregatorError) as raised:
            await fetch.fetch_files(client, loop, dest=str(tmp_path / "second"))
    assert isinstance(raised.value, UpstreamUnavailableError)


# --- a shared in-flight request: pending -> answered -> forgotten -------------------------


def _count_answer(n: int) -> httpx.Response:
    return httpx.Response(200, json={"total_rows": str(n), "row_data": []})


async def test_concurrent_counts_share_one_request_and_a_failure_is_not_kept(backoff):
    calls: list[str] = []
    gate = asyncio.Event()

    async def held(request: httpx.Request) -> httpx.Response:
        calls.append(request.url.params["query"])
        await gate.wait()
        return _count_answer(7)

    async with httpx.AsyncClient(transport=httpx.MockTransport(held)) as client:
        both = [asyncio.ensure_future(massive._count(client, "coral")) for _ in range(2)]
        await _ticks()
        assert len(massive._PENDING) == 1  # pending: one task for both callers
        gate.set()
        assert await asyncio.gather(*both) == [7, 7]
        await _ticks()
        assert massive._PENDING == {}  # answered, then forgotten
        assert await massive._count(client, "coral") == 7  # kept: no new request
    assert len(calls) == 1

    failing = _Script(500)
    async with httpx.AsyncClient(transport=httpx.MockTransport(failing)) as client:
        with pytest.raises(UpstreamUnavailableError):
            await massive._count(client, "reef")
        await _ticks()
        assert massive._PENDING == {}
        assert massive._COUNTS.get("reef") is MISS  # a failure is not kept as a count
    assert len(failing.calls) == 3


@pytest.mark.xfail(
    strict=True,
    reason=(
        "massive._once runs the shared request on the FIRST caller's client: once that "
        "caller is cut off and its client closed, the other caller's retry raises "
        "RuntimeError('client has been closed')"
    ),
)
async def test_a_shared_count_survives_the_first_callers_client_closing(backoff):
    async def run(word: str, *, close_first: bool) -> int:
        gate = asyncio.Event()
        seen: list[int] = []

        async def handler(request: httpx.Request) -> httpx.Response:
            seen.append(1)
            if len(seen) == 1:  # the first attempt is held, then answered 503
                await gate.wait()
                return httpx.Response(503)
            return _count_answer(7)

        first_client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as second_client:
            first = asyncio.ensure_future(massive._count(first_client, word))
            await _ticks()
            second = asyncio.ensure_future(massive._count(second_client, word))
            await _ticks()
            first.cancel()  # the router's stream deadline cuts the first search off
            if close_first:
                await first_client.aclose()  # and that search's tool call ends
            gate.set()
            try:
                return await second
            finally:
                await first_client.aclose()

    # Positive control: the first caller cut off, its client still open.
    assert await run("coral", close_first=False) == 7
    assert await run("reef", close_first=True) == 7


# --- a search stream across pages ----------------------------------------------------------


def _rec(src: str, i: int) -> DataResource:
    return DataResource(id=f"{src}:{i}", source=src, kind="dataset", title=f"{src} {i}")


def _stream(name: str, held: list[DataResource] | None, *, total: int | None = None):
    """A stream over ``held``; None makes it fail. ``total`` overrides the count."""

    async def call(*, size: int, offset: int):
        if held is None:
            raise UpstreamUnavailableError(f"{name} down", down=True)
        return (len(held) if total is None else total), held[offset : offset + size]

    return router._Stream(key=name, label=name, call=call, source=name, post_filtered=False)


async def _page(streams, offsets, ahead, *, size: int = 2):
    errors: dict[str, str] = {}
    page = await router._fetch_page(
        None,  # type: ignore[arg-type]  # read only to re-rank; rank_query is None
        streams,
        size=size,
        offsets=offsets,
        ahead=ahead,
        filters={},
        rank_query=None,
        errors=errors,
        tiers=MatchTiers("q", ()),
    )
    return page, errors


async def test_a_failed_stream_keeps_its_offset_and_ahead_while_the_other_advances():
    a = [_rec("a", i) for i in range(4)]
    page, errors = await _page([_stream("a", a), _stream("b", None)], {"a": 0, "b": 1}, {"b": [2]})
    assert [r.id for r in page.emitted] == ["a:0", "a:1"]
    assert errors == {"b": "UpstreamUnavailableError: [UpstreamUnavailableError] b down"}
    assert page.offsets == {"a": 2, "b": 1}  # b's place is kept for the next page
    assert page.ahead == {"b": [2]}  # and so is what it already returned past it
    assert (page.total, page.more) == (4, True)
    # Positive control: b answering at the kept state resumes exactly where it was,
    # skipping the position it had already returned.
    b = [_rec("b", i) for i in range(6)]
    page, errors = await _page([_stream("a", a), _stream("b", b)], page.offsets, page.ahead)
    assert errors == {}
    assert [r.id for r in page.emitted] == ["a:2", "b:1"]
    assert page.offsets == {"a": 3, "b": 2}
    assert page.ahead == {"b": [1]}


async def test_a_stream_that_reports_hits_but_returns_none_ends_the_walk():
    page, errors = await _page([_stream("s", [], total=5)], {"s": 0}, {})
    assert (page.emitted, page.offsets, page.ahead, page.more) == ([], {"s": 0}, {}, False)
    assert (page.total, errors) == (5, {})
    # Positive control: the same stream holding records has more after a page.
    held = [_rec("s", i) for i in range(5)]
    page, _ = await _page([_stream("s", held)], {"s": 0}, {})
    assert (page.offsets, page.more) == ({"s": 2}, True)
    # And the walk also ends when the last records are handled: offset == total.
    page, _ = await _page([_stream("s", held)], {"s": 4}, {})
    assert ([r.id for r in page.emitted], page.offsets, page.more) == (["s:4"], {"s": 5}, False)


async def test_a_cursor_replayed_twice_returns_the_same_page_and_the_walk_terminates(
    monkeypatch,
):
    held = {name: [_rec(name, i) for i in range(3)] for name in ("zenodo", "dataone")}

    def adapter(recs: list[DataResource]):
        async def search(client, q, *, size=10, offset=0):
            return len(recs), recs[offset : offset + size]

        return types.SimpleNamespace(search=search, PREFIXES=frozenset())

    monkeypatch.setattr(router, "_ADAPTERS", {n: adapter(v) for n, v in held.items()})
    async with httpx.AsyncClient() as client:
        first = await router.search_page(client, query="q", size=2)
        assert first.next_cursor is not None
        again = await router.search_page(client, cursor=first.next_cursor)
        twice = await router.search_page(client, cursor=first.next_cursor)  # repeated event
        assert [r.id for r in again.results] == [r.id for r in twice.results]
        assert again.next_cursor == twice.next_cursor
        ids = [r.id for r in first.results] + [r.id for r in again.results]
        page = again
        for _ in range(5):
            if page.next_cursor is None:
                break
            page = await router.search_page(client, cursor=page.next_cursor)
            ids += [r.id for r in page.results]
    assert page.next_cursor is None  # terminal: no cursor past the last record
    assert sorted(ids) == sorted(r.id for v in held.values() for r in v)
    assert len(ids) == 6


# --- a DuckDB query: running -> done, or cancelled -> interrupted until its thread ends ---


class _Connection:
    """Stands in for a DuckDB connection: counts interrupts, and the first ``refusals``
    of them raise ConnectionException as a connection closed between two would."""

    def __init__(self, interrupted: threading.Event, refusals: int = 0) -> None:
        self.interrupts = 0
        self.refusals = refusals
        self.interrupted = interrupted

    def interrupt(self) -> None:
        import duckdb

        self.interrupts += 1
        if self.interrupts <= self.refusals:
            raise duckdb.ConnectionException("Connection already closed!")
        self.interrupted.set()


async def test_a_finished_query_returns_its_answer_and_is_never_interrupted():
    con = _Connection(threading.Event())

    def work(arg: int, opened) -> dict:
        opened(con)
        return {"rows": [arg]}

    assert await duckquery._interruptible(work, 3) == {"rows": [3]}
    assert con.interrupts == 0
    assert not duckquery._STOPPING


@pytest.mark.parametrize("refusals", [0, 2], ids=["open", "closed-between-interrupts"])
async def test_a_cancelled_query_is_interrupted_until_its_thread_ends(refusals):
    started, interrupted, ended = threading.Event(), threading.Event(), threading.Event()
    con = _Connection(interrupted, refusals)

    def work(opened) -> dict:
        opened(con)
        started.set()
        try:
            # The query runs on until it is interrupted, as DuckDB's does.
            if not interrupted.wait(5):
                return {"rows": ["ran to the end"]}
            raise RuntimeError("INTERRUPT Error: Interrupted!")
        finally:
            ended.set()

    query = asyncio.ensure_future(duckquery._interruptible(work))
    assert await asyncio.to_thread(started.wait, 5)
    query.cancel()  # operate's wall-clock limit
    with pytest.raises(asyncio.CancelledError):
        await query
    stopping = set(duckquery._STOPPING)
    assert len(stopping) == 1  # the interrupter outlives the cancelled await
    done, _ = await asyncio.wait(stopping, timeout=5)
    assert done == stopping
    assert [t.exception() for t in done] == [None]  # a ConnectionException is not an error
    assert ended.is_set()
    assert con.interrupts == refusals + 1  # interrupted again until one landed
    await _ticks()
    assert not duckquery._STOPPING


# --- a record's version: unknown / latest -> superseded ------------------------------------


def test_only_a_newer_version_link_moves_a_record_to_superseded():
    older = [
        Link(rel="is_new_version_of", target_id="10.1/v1"),
        Link(rel="is_version_of", target_id="10.1/c"),
    ]
    assert derive_version_status(older) == (None, None)  # links cannot prove "latest"
    newer = [*older, Link(rel="is_previous_version_of", target_id="10.1/v3")]
    assert derive_version_status(newer) == (False, "10.1/v3")
    obsolete = [Link(rel="is_obsoleted_by", target_id="10.1/v9")]
    assert derive_version_status(obsolete) == (False, "10.1/v9")


def test_a_superseding_link_overrides_the_adapters_latest_flag_and_nothing_else_does():
    latest = DataResource(
        id="zenodo:2", source="zenodo", kind="dataset", title="t", is_latest=True,
        links=[Link(rel="is_new_version_of", target_id="10.1/v1")],
    )  # fmt: skip
    assert router._with_version_status(latest) is latest  # positive control: unchanged
    stale = latest.model_copy(
        update={"links": [*latest.links, Link(rel="is_previous_version_of", target_id="10.1/v3")]}
    )
    marked = router._with_version_status(stale)
    assert (marked.is_latest, marked.superseded_by) == (False, "10.1/v3")
    assert (stale.is_latest, stale.superseded_by) == (True, None)  # a copy, not a mutation
    assert router._with_version_status(marked) == marked  # repeated: a fixed point
