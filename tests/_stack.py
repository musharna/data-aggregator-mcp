"""Run code on a thread whose C stack size the test sets, not the host.

How deep Python's JSON parser reads depends on the interpreter: a fixed depth up to
3.13, the thread's C stack from 3.14. CI's runners have no stack limit, so on 3.14 a
body nested 200,000 deep is read whole there and refused under an 8 MB stack. A test
that needs a body past the parser runs the parse here, on an 8 MB stack, with a body
deeper than every supported Python reads on one (``PAST_THE_PARSER``).
"""

from __future__ import annotations

import threading
from collections.abc import Callable
from typing import Any

PARSER_STACK = 8 * 1024 * 1024
PAST_THE_PARSER = 1_000_000


def on_a_thread_with_stack(stack_bytes: int, fn: Callable[[], Any]) -> Any:
    """``fn()`` run on a new thread whose C stack is exactly ``stack_bytes``; its value,
    or the exception it raised, re-raised here."""
    box: dict[str, Any] = {}

    def run() -> None:
        try:
            box["value"] = fn()
        except BaseException as exc:  # handed back to the test thread as it was
            box["error"] = exc

    previous = threading.stack_size(stack_bytes)
    try:
        thread = threading.Thread(target=run)
        thread.start()
        thread.join()
    finally:
        threading.stack_size(previous)
    if "error" in box:
        raise box["error"]
    return box["value"]
