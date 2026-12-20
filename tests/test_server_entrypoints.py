"""The console entry points as a shell sees them: exit status and stderr of a real process.

``test_audit_cancellation`` pins that the stdio server stops on SIGINT and that the search
CLI survives a closed pipe; these pin how each one ends, and that the stdin reader the stdio
server now owns keeps the SDK's claim on fd 0.
"""

from __future__ import annotations

import contextlib
import json
import os
import signal
import subprocess
import sys
from collections.abc import Iterator
from pathlib import Path

import pytest

_INIT = {
    "jsonrpc": "2.0",
    "id": 1,
    "method": "initialize",
    "params": {
        "protocolVersion": "2025-06-18",
        "capabilities": {},
        "clientInfo": {"name": "entrypoints", "version": "0"},
    },
}


@contextlib.contextmanager
def _serving() -> Iterator[subprocess.Popen[bytes]]:
    """A stdio server that has answered ``initialize``; killed and its pipes closed on exit."""
    with subprocess.Popen(
        [sys.executable, "-m", "data_aggregator_mcp"],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
    ) as proc:
        try:
            assert proc.stdin is not None and proc.stdout is not None
            proc.stdin.write((json.dumps(_INIT) + "\n").encode())
            proc.stdin.flush()
            answer = json.loads(proc.stdout.readline())
            assert answer["result"]["serverInfo"]["name"] == "data-aggregator-mcp"
            yield proc
        finally:
            proc.kill()


def _wait(proc: subprocess.Popen[bytes], within: float) -> int | None:
    try:
        return proc.wait(within)
    except subprocess.TimeoutExpired:
        return None


def test_sigint_ends_an_idle_stdio_server_quietly_with_the_interrupt_status() -> None:
    # Positive control: EOF, the spec's stdio shutdown, still exits 0 with nothing said.
    with _serving() as proc:
        assert proc.stdin is not None and proc.stderr is not None
        proc.stdin.close()
        assert _wait(proc, 30) == 0
        assert proc.stderr.read() == b""

    with _serving() as proc:
        assert proc.stderr is not None
        proc.send_signal(signal.SIGINT)
        # The budget only bounds a process that never exits; a clean stop takes ~0.2 s.
        assert _wait(proc, 15) == 128 + signal.SIGINT
        assert proc.stderr.read() == b""  # no KeyboardInterrupt traceback


@pytest.mark.skipif(not Path("/proc/self/fd").is_dir(), reason="reads /proc/<pid>/fd")
def test_the_serving_stdio_server_reads_its_wire_off_fd_0_and_answers_a_second_request() -> None:
    """While serving, fd 0 is the null device (a handler or child reads EOF, not protocol
    lines), and the wire, read from a private descriptor, still carries every request."""
    with _serving() as proc:
        assert proc.stdin is not None and proc.stdout is not None
        assert os.readlink(f"/proc/{proc.pid}/fd/0") == os.devnull
        for message in (
            {"jsonrpc": "2.0", "method": "notifications/initialized"},
            {"jsonrpc": "2.0", "id": 2, "method": "tools/list"},
        ):
            proc.stdin.write((json.dumps(message) + "\n").encode())
        proc.stdin.flush()
        answer = json.loads(proc.stdout.readline())
        assert answer["id"] == 2
        assert "search" in {t["name"] for t in answer["result"]["tools"]}


_SEARCH_CLI = """
from data_aggregator_mcp import server

async def answer(name, args, ctx=None):
    return {"results": [{"id": "zenodo:1", "title": "t"}], "errors": {}}

server._dispatch = answer
server.main(["search", "rna"])
"""


def test_the_search_cli_into_a_closed_pipe_exits_1_and_says_nothing() -> None:
    cmd = [sys.executable, "-c", _SEARCH_CLI]
    # Positive control: an open pipe gets the JSON and exit 0.
    ok = subprocess.run(cmd, capture_output=True, timeout=120, check=False)
    assert (ok.returncode, ok.stdout, ok.stderr) == (
        0,
        b'[{"id": "zenodo:1", "title": "t"}]\n',
        b"",
    )

    read_end, write_end = os.pipe()
    os.close(read_end)  # the reader has already gone
    try:
        closed = subprocess.run(
            cmd, stdout=write_end, stderr=subprocess.PIPE, timeout=120, check=False
        )
    finally:
        os.close(write_end)
    assert (closed.returncode, closed.stderr) == (1, b"")
