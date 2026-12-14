"""Stop the session between tests once ``DATA_AGGREGATOR_MCP_DEADLINE`` seconds have passed.

The nightly live suite outgrew its job's ``timeout-minutes`` (26 min on 2026-11-16, 39 on
2026-12-13, cut at 95% on 2026-12-14). A job timeout kills pytest mid-test: the short
summary, the only place ``-q`` names a failed test, is never printed; the down file
(``tests/_upstream_down.py``) is never written; and the steps after it are skipped. The
run's report then listed no failures at all, under a red job.

With the variable set (seconds from session start), the test running when the deadline
passes finishes, and the session then stops as ``-x`` stops it: pytest prints the failures
so far, the down file is written, and the exit status is 2 (interrupted), never 0. The
stop line names how many tests did not run. Unset, nothing changes.
"""

from __future__ import annotations

import os
import time

import pytest

DEADLINE_ENV = "DATA_AGGREGATOR_MCP_DEADLINE"
_START = pytest.StashKey[float]()
_RAN = pytest.StashKey[int]()


def _deadline() -> float | None:
    raw = os.environ.get(DEADLINE_ENV, "").strip()
    if not raw:
        return None
    try:
        seconds = float(raw)
    except ValueError:
        raise pytest.UsageError(f"{DEADLINE_ENV}={raw!r} is not a number of seconds") from None
    if seconds < 0:
        raise pytest.UsageError(f"{DEADLINE_ENV}={raw!r} is negative")
    return seconds


def pytest_sessionstart(session: pytest.Session) -> None:
    _deadline()  # a malformed value fails before any test runs
    session.config.stash[_START] = time.monotonic()


@pytest.hookimpl(wrapper=True)
def pytest_runtest_protocol(item: pytest.Item, nextitem: pytest.Item | None):
    result = yield
    config = item.config
    ran = config.stash[_RAN] = config.stash.get(_RAN, 0) + 1
    deadline = _deadline()
    if deadline is None or nextitem is None:
        return result
    elapsed = time.monotonic() - config.stash[_START]
    if elapsed >= deadline:
        left = len(item.session.items) - ran
        item.session.shouldstop = (
            f"live deadline: stopped after {elapsed:.0f} s ({DEADLINE_ENV}={deadline:g}), "
            f"{left} of {len(item.session.items)} tests not run"
        )
    return result
