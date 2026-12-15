"""CLI audit: exit codes, stdout vs stderr, --help accuracy, bad flags, missing arguments.

Covers the two entry points ``server.main`` dispatches to: the one-shot ``search``
subcommand and the serve CLI (``--transport`` and its http flags). No test reaches the
network: the search path runs the real router against pytest-httpx, and the subprocess
tests stop before any request (argparse refusals, a port that cannot be bound).

Tests marked ``xfail(strict=True)`` reproduce a defect found by this audit; each puts its
positive control first, so it can only fail at the assertion that names the bug.
"""

from __future__ import annotations

import json
import re
import socket
import subprocess
import sys

import pytest

from data_aggregator_mcp import http_transport, router, server

_ZENODO_SEARCH = re.compile(r"https://zenodo\.org/api/records\?.*")
_DATACITE_SEARCH = re.compile(r"https://api\.datacite\.org/dois\?.*")
_ZENODO_EMPTY = {"hits": {"hits": [], "total": 0}}
_DATACITE_EMPTY = {"data": [], "meta": {"total": 0}}


def _cli(*args: str, timeout: float = 60) -> subprocess.CompletedProcess[str]:
    """The packaged entry point, as a user's shell runs it."""
    return subprocess.run(
        [sys.executable, "-m", "data_aggregator_mcp", *args],
        capture_output=True,
        text=True,
        timeout=timeout,
    )


def _exit_code(argv: list[str]) -> int | str | None:
    """``main``'s exit status: 0 when it returns, else the SystemExit code."""
    try:
        server.main(argv)
    except SystemExit as exc:
        return exc.code
    return 0


@pytest.fixture
def served(monkeypatch):
    """Record what the serve CLI hands the HTTP transport instead of binding a port."""
    calls: list[dict] = []
    monkeypatch.setattr(http_transport, "serve_http", lambda **kw: calls.append(kw))
    return calls


# --- search: argument errors --------------------------------------------------------


def test_search_without_a_query_is_a_usage_error_on_stderr() -> None:
    """Real execution: the installed module, a real interpreter, real stream split."""
    helped = _cli("search", "--help")
    assert helped.returncode == 0
    assert helped.stderr == ""
    assert helped.stdout.startswith("usage: data-aggregator-mcp search [-h] [--json]")

    missing = _cli("search")
    assert missing.returncode == 2
    assert missing.stdout == ""
    assert missing.stderr.startswith("usage: data-aggregator-mcp search ")
    assert missing.stderr.splitlines()[-1] == (
        "data-aggregator-mcp search: error: the following arguments are required: query"
    )


def test_search_rejects_a_non_integer_size_before_dispatch(monkeypatch, capsys) -> None:
    dispatched: list[dict] = []

    async def fake_dispatch(name, args):
        dispatched.append(args)
        return {"results": [], "errors": {}}

    monkeypatch.setattr(server, "_dispatch", fake_dispatch)
    assert _exit_code(["search", "--size", "7", "rice"]) == 0
    assert dispatched == [{"query": "rice", "size": 7, "sources": None}]
    assert capsys.readouterr().out == "[]\n"

    assert _exit_code(["search", "--size", "seven", "rice"]) == 2
    captured = capsys.readouterr()
    assert captured.out == ""
    assert captured.err.splitlines()[-1] == (
        "data-aggregator-mcp search: error: argument --size: invalid int value: 'seven'"
    )
    assert len(dispatched) == 1  # the refused call never reached the router


# --- search: the real router, mocked upstreams --------------------------------------


def test_search_unknown_source_exits_1_before_any_request(httpx_mock, capsys) -> None:
    httpx_mock.add_response(url=_ZENODO_SEARCH, json=_ZENODO_EMPTY, is_reusable=True)
    assert _exit_code(["search", "--sources", "zenodo", "rice"]) == 0
    captured = capsys.readouterr()
    assert (captured.out, captured.err) == ("[]\n", "")
    before = len(httpx_mock.get_requests())
    assert before > 0

    assert _exit_code(["search", "--sources", "zenodo,nosuch", "rice"]) == 1
    captured = capsys.readouterr()
    assert captured.out == ""
    assert captured.err == (
        "data-aggregator-mcp search: unknown source 'nosuch'; available: "
        + ", ".join(router.available_sources())
        + "\n"
    )
    assert len(httpx_mock.get_requests()) == before


def test_search_with_only_blank_source_names_is_refused(httpx_mock, capsys) -> None:
    httpx_mock.add_response(url=_ZENODO_SEARCH, json=_ZENODO_EMPTY, is_reusable=True)
    assert _exit_code(["search", "--sources", " zenodo , ", "rice"]) == 0
    assert capsys.readouterr().out == "[]\n"
    before = len(httpx_mock.get_requests())

    # `--sources ,` is not "omitted" (that means every source): it names none.
    assert _exit_code(["search", "--sources", " , ", "rice"]) == 1
    captured = capsys.readouterr()
    assert captured.out == ""
    assert captured.err == (
        "data-aggregator-mcp search: [ValidationError] sources must name at least one "
        "source (or be omitted for all): " + ", ".join(router.available_sources()) + "\n"
    )
    assert len(httpx_mock.get_requests()) == before


def test_search_prints_one_ascii_json_line_of_dense_hits(httpx_mock, capsys) -> None:
    hit = {
        "id": 123,
        "doi": "10.5281/zenodo.123",
        "metadata": {
            "title": "Café atlas: rice tapetum",
            "resource_type": {"type": "dataset"},
            "publication_date": "2024-01-01",
        },
        "files": [],
    }
    httpx_mock.add_response(
        url=_ZENODO_SEARCH, json={"hits": {"hits": [hit], "total": 1}}, is_reusable=True
    )
    assert _exit_code(["search", "--json", "--sources", "zenodo", "rice"]) == 0
    captured = capsys.readouterr()
    assert captured.err == ""
    assert captured.out.endswith("\n")
    assert captured.out.count("\n") == 1  # one line, so `| jq` and `| head -1` both work
    assert captured.out.isascii()  # non-ASCII is escaped, whatever the terminal encoding
    results = json.loads(captured.out)
    assert [(r["id"], r["title"], r["doi"]) for r in results] == [
        ("zenodo:123", "Café atlas: rice tapetum", "10.5281/zenodo.123")
    ]
    # Dense form: an empty field is left out rather than sent as null / [] / {}.
    assert all(v not in (None, [], {}) for v in results[0].values())


@pytest.mark.xfail(
    strict=True,
    reason="search CLI reads every errors key as a failed source, so a zero-hit search "
    "carrying an advisory note (unbalanced quote, archive alias) exits 1 'every source failed'",
)
def test_a_zero_hit_search_with_an_advisory_note_is_not_an_outage(httpx_mock, capsys) -> None:
    httpx_mock.add_response(url=_ZENODO_SEARCH, json=_ZENODO_EMPTY, is_reusable=True)
    httpx_mock.add_response(url=_DATACITE_SEARCH, json=_DATACITE_EMPTY, is_reusable=True)
    # Positive control: the same upstreams, no note — zero hits is `[]`, exit 0.
    assert _exit_code(["search", "--sources", "zenodo", "rice"]) == 0
    assert capsys.readouterr().out == "[]\n"
    assert _exit_code(["search", "--sources", "datacite", "rice"]) == 0
    assert capsys.readouterr().out == "[]\n"

    # Every upstream answered; the router only added a note about the query or the
    # source selection. That is "no hits", not "every source failed".
    seen = []
    for query, source in (
        ('rice"', "zenodo"),  # errors["unbalanced"]
        ("rice", "figshare"),  # errors["sources"]: figshare -> datacite
    ):
        code = _exit_code(["search", "--sources", source, query])
        captured = capsys.readouterr()
        seen.append((source, code, captured.out, "every source failed" in captured.err))
    assert seen == [("zenodo", 0, "[]\n", False), ("figshare", 0, "[]\n", False)], seen


@pytest.mark.xfail(
    strict=True,
    reason="search CLI skips the tool schema's 1-50 size range: --size 0 is reported as a "
    "ZeroDivisionError outage, --size -3 is sent upstream as size=-3",
)
def test_search_refuses_an_out_of_range_size_before_any_request(httpx_mock, capsys) -> None:
    httpx_mock.add_response(url=_ZENODO_SEARCH, json=_ZENODO_EMPTY, is_reusable=True)
    # Positive control: both ends of the range the MCP tool accepts.
    for size in ("1", "50"):
        assert _exit_code(["search", "--size", size, "--sources", "zenodo", "rice"]) == 0
        assert capsys.readouterr().out == "[]\n"
    before = len(httpx_mock.get_requests())

    seen = []
    for size in ("0", "-3"):
        code = _exit_code(["search", "--size", size, "--sources", "zenodo", "rice"])
        captured = capsys.readouterr()
        sent = len(httpx_mock.get_requests()) - before
        before += sent
        seen.append((size, code, sent, captured.out, "argument --size" in captured.err))
    # A bad flag value exits 2 naming the flag, as `--size seven` already does, and
    # nothing is sent upstream.
    assert seen == [("0", 2, 0, "", True), ("-3", 2, 0, "", True)], seen


# --- serve CLI ----------------------------------------------------------------------


def test_serve_bad_flags_exit_2_with_the_reason_on_stderr(served, capsys) -> None:
    assert _exit_code(["--transport", "http", "--port", "9001"]) == 0
    assert [c["port"] for c in served] == [9001]
    capsys.readouterr()

    for argv, reason in (
        (["--bogus"], "unrecognized arguments: --bogus"),
        (["--transport", "http", "--port", "abc"], "argument --port: invalid int value: 'abc'"),
        (["--transport"], "argument --transport: expected one argument"),
        # `search` is a subcommand only in first position; after a flag it is a stray word.
        (["--transport", "stdio", "search", "rice"], "unrecognized arguments: search rice"),
    ):
        assert _exit_code(argv) == 2, argv
        captured = capsys.readouterr()
        assert captured.out == "", argv
        assert captured.err.splitlines()[-1] == f"data-aggregator-mcp: error: {reason}"
    assert len(served) == 1  # no refused argv reached the transport


def _busy_port() -> socket.socket:
    sock = socket.socket()
    sock.bind(("127.0.0.1", 0))
    sock.listen()
    return sock


def test_http_serve_reports_a_busy_port_on_stderr_without_a_traceback() -> None:
    """Real execution: uvicorn's own bind failure, with stdout left untouched."""
    with _busy_port() as sock:
        port = sock.getsockname()[1]
        proc = _cli("--transport", "http", "--port", str(port))
    assert proc.returncode == 1
    assert proc.stdout == ""
    assert proc.stderr.startswith(
        "data-aggregator-mcp: serving over HTTP — note that fetch() writes to this "
        "server's filesystem, not the client's.\n"
    )
    assert f"error while attempting to bind on address ('127.0.0.1', {port})" in proc.stderr
    assert "Traceback" not in proc.stderr


@pytest.mark.xfail(
    strict=True,
    reason="--port accepts any int: 70000 or -1 passes argparse and crashes uvicorn's bind "
    "with an OverflowError traceback (exit 1) instead of a usage error",
)
def test_an_out_of_range_port_is_a_usage_error() -> None:
    # Positive control: a non-integer port is already refused by argparse.
    bad_type = _cli("--transport", "http", "--port", "abc")
    assert bad_type.returncode == 2
    assert bad_type.stderr.splitlines()[-1] == (
        "data-aggregator-mcp: error: argument --port: invalid int value: 'abc'"
    )

    seen = []
    for port in ("70000", "-1"):
        proc = _cli("--transport", "http", "--port", port)
        last = proc.stderr.splitlines()[-1]
        seen.append((port, proc.returncode, "Traceback" in proc.stderr, "--port" in last, last))
    assert [s[:4] for s in seen] == [("70000", 2, False, True), ("-1", 2, False, True)], seen


@pytest.mark.xfail(
    strict=True,
    reason="top-level --help never mentions the `search` subcommand main() accepts",
)
def test_top_level_help_names_the_search_subcommand(capsys) -> None:
    # Positive control: the subcommand exists and documents itself.
    assert _exit_code(["search", "--help"]) == 0
    assert capsys.readouterr().out.startswith("usage: data-aggregator-mcp search ")

    assert _exit_code(["--help"]) == 0
    captured = capsys.readouterr()
    assert captured.out.startswith("usage: data-aggregator-mcp ")
    assert re.search(r"\bsearch\b", captured.out), captured.out
