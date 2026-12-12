"""Fail, do not hang: a wall-clock bound for a test whose code under test can loop.

mutmut runs a mutant's tests fastest first and stops at the first failure. A mutant that
turns a loop into one that never ends hangs the first test that reaches it, and mutmut
can only record a timeout once its CPU limit runs out; bounded, that test fails at once
and the mutant is recorded killed. SIGALRM interrupts the main thread between bytecodes,
so the bound also ends a loop running inside a coroutine on the event loop.
"""

from __future__ import annotations

import signal
from collections.abc import Iterator
from contextlib import contextmanager


@contextmanager
def within(seconds: int, what: str) -> Iterator[None]:
    """Raise ``TimeoutError`` naming ``what`` if the block has not finished in time."""

    def expire(*_):
        raise TimeoutError(f"{what} did not return within {seconds} s")

    previous = signal.signal(signal.SIGALRM, expire)
    signal.alarm(seconds)
    try:
        yield
    finally:
        signal.alarm(0)
        signal.signal(signal.SIGALRM, previous)
