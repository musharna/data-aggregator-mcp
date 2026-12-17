"""Configuration audit: every environment variable and CLI flag the server reads.

Each test pins a documented value, default, precedence or error message with exact
values, beside a positive control (the legitimate configuration still works). The
tests marked ``xfail(strict=True, raises=AssertionError)`` reproduce bugs found by
this audit: they fail on the current code for the reason their assertion states, and
turn into an XPASS (a strict failure) the day the bug is fixed, so the marker must go.

No test reaches the network: upstreams are ``httpx.MockTransport`` handlers or real
listeners on 127.0.0.1 (the system boundary is driven for real where the bug lives in
it: h11's header check, the SDK's Host check, uvicorn's bind).
"""

from __future__ import annotations

import contextlib
import http.server
import json
import logging
import math
import os
import pathlib
import socket
import subprocess
import sys
import threading
import time
from collections.abc import Callable, Generator, Iterator
from pathlib import Path

import httpx
import pytest

from data_aggregator_mcp import (
    _eutils,
    _http,
    _ratelimit,
    datagov,
    dataverse,
    egress,
    embeddings,
    fulltext,
    http_transport,
    idconv,
    llm,
    operate,
    router,
    server,
)
from data_aggregator_mcp._cache import MISS, TTLCache
from data_aggregator_mcp.errors import (
    DataAggregatorError,
    OperateNotSupportedError,
    ValidationError,
)
from data_aggregator_mcp.models import DataResource, FileEntry

_REPO = pathlib.Path(__file__).resolve().parent.parent
_PARQUET_URL = (_REPO / "tests" / "fixtures" / "sample.parquet").as_uri()
_APP_ENV = (
    "CACHE_TTL_SECONDS",
    "DATAVERSE_BASE_URL",
    "DATA_AGGREGATOR_MCP_ALLOW_FILE_URLS",
    "DATA_AGGREGATOR_MCP_ALLOW_PRIVATE_EGRESS",
    "DATA_AGGREGATOR_MCP_STATE_DIR",
    "DATA_GOV_API_KEY",
    "EMBEDDING_API_BASE",
    "EMBEDDING_API_KEY",
    "EMBEDDING_MODEL",
    "LLM_API_BASE",
    "LLM_API_KEY",
    "LLM_MODEL",
    "NCBI_API_KEY",
    "NCBI_EMAIL",
    "UNPAYWALL_EMAIL",
)


@pytest.fixture
def sleeps(monkeypatch: pytest.MonkeyPatch) -> list[float]:
    """``_http``'s retry backoff, recorded instead of slept: a retry shows up here."""
    waited: list[float] = []

    async def _record(seconds: float) -> None:
        waited.append(seconds)

    monkeypatch.setattr(_http.asyncio, "sleep", _record)
    return waited


def _clean_env(**extra: str) -> dict[str, str]:
    """The current environment without any server configuration, plus ``extra``."""
    env = {k: v for k, v in os.environ.items() if k not in _APP_ENV}
    env.update(extra)
    return env


def _recording(answer: Callable[[httpx.Request], httpx.Response]):
    seen: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return answer(request)

    return seen, handler


# --------------------------------------------------------------------------
# CACHE_TTL_SECONDS
# --------------------------------------------------------------------------


def test_cache_ttl_documented_values_and_what_the_cache_does_with_them(monkeypatch) -> None:
    """docs/reference.md: ``0`` or less turns the cache off, ``inf`` keeps entries for the
    life of the process. Each parsed value is handed to a TTLCache to show the effect."""
    clock = [1000.0]
    expected = {
        "12.5": 12.5,
        " 60 ": 60.0,
        "0": 0.0,
        "-5": -5.0,
        "inf": math.inf,
        "1e400": math.inf,
    }
    for raw, ttl in expected.items():
        monkeypatch.setenv("CACHE_TTL_SECONDS", raw)
        assert router._cache_ttl() == ttl, raw

    # Positive control: a positive TTL stores and serves until it lapses.
    monkeypatch.setenv("CACHE_TTL_SECONDS", "12.5")
    live = TTLCache(4, router._cache_ttl(), now=lambda: clock[0])
    live.set("k", "v")
    assert live.get("k") == "v"
    clock[0] += 12.5
    assert live.get("k") is MISS

    for off in ("0", "-5"):
        monkeypatch.setenv("CACHE_TTL_SECONDS", off)
        disabled = TTLCache(4, router._cache_ttl(), now=lambda: clock[0])
        disabled.set("k", "v")
        assert disabled.get("k") is MISS, off

    monkeypatch.setenv("CACHE_TTL_SECONDS", "inf")
    forever = TTLCache(4, router._cache_ttl(), now=lambda: clock[0])
    forever.set("k", "v")
    clock[0] += 1e12
    assert forever.get("k") == "v"


def test_cache_ttl_that_is_not_a_number_falls_back_to_an_hour_with_a_warning(
    monkeypatch, caplog
) -> None:
    for raw in ("", "60s", "0x10", "1,5", "nan", "-nan"):
        monkeypatch.setenv("CACHE_TTL_SECONDS", raw)
        caplog.clear()
        with caplog.at_level(logging.WARNING, logger="data_aggregator_mcp.router"):
            assert router._cache_ttl() == 3600.0, raw
        assert caplog.messages == [
            f"CACHE_TTL_SECONDS={raw!r} is not a number of seconds; using 3600"
        ]
    # Positive control: unset is the default WITHOUT a warning, a number is taken as is.
    caplog.clear()
    with caplog.at_level(logging.WARNING, logger="data_aggregator_mcp.router"):
        monkeypatch.delenv("CACHE_TTL_SECONDS")
        assert router._cache_ttl() == 3600.0
        monkeypatch.setenv("CACHE_TTL_SECONDS", "1e3")
        assert router._cache_ttl() == 1000.0
    assert caplog.messages == []


def test_cache_ttl_is_read_once_when_the_router_is_imported() -> None:
    """The resolve cache is built at import, so the variable must be in the environment
    the server process starts with. Real interpreter, real import."""
    code = "from data_aggregator_mcp import router; print(repr(router._RESOLVE_CACHE.ttl))"

    def ttl_in(env: dict[str, str]) -> str:
        proc = subprocess.run(
            [sys.executable, "-c", code], env=env, capture_output=True, text=True, timeout=120
        )
        assert proc.returncode == 0, proc.stderr
        return proc.stdout.strip()

    assert ttl_in(_clean_env()) == "3600.0"  # positive control: the default
    assert ttl_in(_clean_env(CACHE_TTL_SECONDS="0")) == "0.0"
    assert ttl_in(_clean_env(CACHE_TTL_SECONDS="inf")) == "inf"
    assert ttl_in(_clean_env(CACHE_TTL_SECONDS="soon")) == "3600.0"


# --------------------------------------------------------------------------
# NCBI_API_KEY and DATA_AGGREGATOR_MCP_STATE_DIR
# --------------------------------------------------------------------------


def test_ncbi_api_key_sets_the_param_and_the_pace_and_an_empty_key_is_no_key(
    monkeypatch,
) -> None:
    monkeypatch.delenv("NCBI_API_KEY", raising=False)
    assert _eutils._common_params(_eutils._api_key()) == {"retmode": "json"}
    assert _ratelimit._ncbi_rate() == 2.0
    monkeypatch.setenv("NCBI_API_KEY", "")
    assert _eutils._common_params(_eutils._api_key()) == {"retmode": "json"}
    assert _ratelimit._ncbi_rate() == 2.0
    # Positive control: a key is sent and lifts the pace to two thirds of 10/s.
    monkeypatch.setenv("NCBI_API_KEY", "abc123")
    assert _eutils._common_params(_eutils._api_key()) == {"retmode": "json", "api_key": "abc123"}
    assert _ratelimit._ncbi_rate() == pytest.approx(20 / 3, rel=1e-12)


async def test_ncbi_pace_is_sampled_when_the_schedule_is_made_and_lives_in_the_state_dir(
    monkeypatch, tmp_path
) -> None:
    """The documented restart requirement: a key exported after the first NCBI request
    does not change the pace of the schedule already made."""
    first, second = tmp_path / "first", tmp_path / "second"
    monkeypatch.setenv(_ratelimit.STATE_DIR_ENV, str(first))
    monkeypatch.delenv("NCBI_API_KEY", raising=False)
    url = f"{_eutils.BASE_URL}/esearch.fcgi"
    await _ratelimit.acquire("NCBI esearch", url)
    keyless = _ratelimit._BUCKETS["ncbi"]
    assert isinstance(keyless, _ratelimit.SharedSchedule)
    assert (keyless.path, keyless.rate) == (first / "ncbi.schedule", 2.0)
    # The next free slot, written for every process on the machine to read.
    assert float((first / "ncbi.schedule").read_text()) > 0

    monkeypatch.setenv("NCBI_API_KEY", "abc123")
    assert _ratelimit._bucket_for("NCBI esearch", url) == "ncbi"
    assert _ratelimit._BUCKETS["ncbi"] is keyless and keyless.rate == 2.0

    # Positive control: a fresh schedule (a restart) takes the key and the new directory.
    _ratelimit.reset()
    monkeypatch.setenv(_ratelimit.STATE_DIR_ENV, str(second))
    await _ratelimit.acquire("NCBI esearch", url)
    keyed = _ratelimit._BUCKETS["ncbi"]
    assert (keyed.path, keyed.rate) == (second / "ncbi.schedule", pytest.approx(20 / 3, rel=1e-12))
    assert (second / "ncbi.schedule").is_file()


def test_state_dir_defaults_to_the_download_cache_when_unset_or_empty(monkeypatch) -> None:
    default = Path.home() / ".cache" / "data-aggregator-mcp"
    monkeypatch.delenv(_ratelimit.STATE_DIR_ENV, raising=False)
    assert _ratelimit.state_dir() == default
    monkeypatch.setenv(_ratelimit.STATE_DIR_ENV, "")
    assert _ratelimit.state_dir() == default
    monkeypatch.setenv(_ratelimit.STATE_DIR_ENV, "relative/dir")  # positive control
    assert _ratelimit.state_dir() == Path("relative/dir")


async def test_a_state_dir_that_cannot_hold_the_schedule_paces_this_process_alone(
    monkeypatch, tmp_path, caplog
) -> None:
    blocker = tmp_path / "a-file"
    blocker.write_text("not a directory")
    bad = blocker / "state"
    monkeypatch.setenv(_ratelimit.STATE_DIR_ENV, str(bad))
    url = f"{_eutils.BASE_URL}/esearch.fcgi"
    with caplog.at_level(logging.WARNING, logger="data_aggregator_mcp._ratelimit"):
        await _ratelimit.acquire("NCBI esearch", url)  # does not raise
    (message,) = caplog.messages
    prefix = f"NCBI requests are paced in this process only: cannot lock {bad / 'ncbi.schedule'} ("
    assert message.startswith(prefix), message
    assert "Not a directory" in message
    schedule = _ratelimit._BUCKETS["ncbi"]
    assert isinstance(schedule._local, _ratelimit.TokenBucket)
    assert schedule._local.rate == 2.0

    # Positive control: a writable directory holds the shared schedule, with no warning.
    _ratelimit.reset()
    caplog.clear()
    monkeypatch.setenv(_ratelimit.STATE_DIR_ENV, str(tmp_path / "ok"))
    with caplog.at_level(logging.WARNING, logger="data_aggregator_mcp._ratelimit"):
        await _ratelimit.acquire("NCBI esearch", url)
    assert caplog.messages == []
    assert _ratelimit._BUCKETS["ncbi"]._local is None
    assert (tmp_path / "ok" / "ncbi.schedule").is_file()


# --------------------------------------------------------------------------
# DATA_AGGREGATOR_MCP_ALLOW_PRIVATE_EGRESS / DATA_AGGREGATOR_MCP_ALLOW_FILE_URLS
# --------------------------------------------------------------------------


@pytest.mark.parametrize("value", ["true", "yes", "on", " 1", "1 ", "01", "0", ""])
async def test_private_egress_is_opened_only_by_exactly_1(monkeypatch, value: str) -> None:
    url = "http://127.0.0.1:9/data.csv"
    egress._clear_cache()
    monkeypatch.setenv(egress.ALLOW_PRIVATE_ENV, value)
    with pytest.raises(ValidationError) as refused:
        await egress.assert_public_url(url, what="file 'data.csv'")
    assert str(refused.value) == (
        "[ValidationError] file 'data.csv': '127.0.0.1' resolves to the non-public address "
        "127.0.0.1; refusing to fetch http://127.0.0.1:9/data.csv. A record pointing into "
        "private address space would make this server read something the caller cannot "
        "reach itself. Set DATA_AGGREGATOR_MCP_ALLOW_PRIVATE_EGRESS=1 only if you "
        "deliberately serve records from there."
    )
    # Positive control: exactly "1" lets the same URL through.
    monkeypatch.setenv(egress.ALLOW_PRIVATE_ENV, "1")
    assert await egress.assert_public_url(url, what="file 'data.csv'") is None


async def test_file_urls_for_operate_are_opened_only_by_exactly_1(monkeypatch) -> None:
    monkeypatch.setattr(operate, "OPERATE_AVAILABLE", True)

    async def fake_resolve(client, rid):
        files = [FileEntry(name="sample.parquet", url=_PARQUET_URL)]
        return DataResource(id=rid, source="zenodo", kind="dataset", title="t", files=files)

    monkeypatch.setattr(router, "resolve", fake_resolve)
    async with httpx.AsyncClient() as client:
        for value in ("true", "yes", " 1", "0", ""):
            monkeypatch.setenv("DATA_AGGREGATOR_MCP_ALLOW_FILE_URLS", value)
            with pytest.raises(OperateNotSupportedError) as refused:
                await operate.run(client, "zenodo:1", "schema")
            assert str(refused.value) == (
                "[OperateNotSupportedError] URL scheme 'file' is not allowed for operate "
                f"(only http/https): {_PARQUET_URL}"
            ), value
        # Positive control: "1" opens file:// and the schema is read.
        monkeypatch.setenv("DATA_AGGREGATOR_MCP_ALLOW_FILE_URLS", "1")
        out = await operate.run(client, "zenodo:1", "schema")
    assert out["file"] == "sample.parquet"
    assert "columns" in out


# --------------------------------------------------------------------------
# DATA_GOV_API_KEY
# --------------------------------------------------------------------------


def test_data_gov_key_selects_the_gateway_and_an_empty_key_the_keyless_catalog(
    monkeypatch,
) -> None:
    keyless = ("https://catalog.data.gov", "/api/dataset/", {"Accept": "application/json"})
    monkeypatch.delenv("DATA_GOV_API_KEY", raising=False)
    assert datagov._api() == keyless
    monkeypatch.setenv("DATA_GOV_API_KEY", "")
    assert datagov._api() == keyless
    monkeypatch.setenv("DATA_GOV_API_KEY", "k-123")  # positive control
    assert datagov._api() == (
        "https://api.gsa.gov/technology/datagov/v4",
        "/dataset/",
        {"Accept": "application/json", "X-Api-Key": "k-123"},
    )


class _DataGov(http.server.BaseHTTPRequestHandler):
    """A data.gov search endpoint that records the key each request carried."""

    keys: list[str | None] = []

    def do_GET(self):  # noqa: N802 - http.server's name
        type(self).keys.append(self.headers.get("X-Api-Key"))
        body = json.dumps({"results": [], "after": None}).encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *_a):
        pass


@pytest.fixture
def data_gov_gateway(monkeypatch) -> Iterator[list[str | None]]:
    """A real listener on 127.0.0.1 standing in for the api.data.gov gateway: h11, which
    checks header values, only runs on a real socket (MockTransport skips it)."""
    _DataGov.keys = []
    srv = http.server.HTTPServer(("127.0.0.1", 0), _DataGov)
    thread = threading.Thread(target=srv.serve_forever, args=(0.05,), daemon=True)
    thread.start()
    monkeypatch.setattr(datagov, "GATEWAY", f"http://127.0.0.1:{srv.server_port}")
    try:
        yield _DataGov.keys
    finally:
        srv.shutdown()
        srv.server_close()


_DG_SECRET = "dg-SECRET-0123456789"


@pytest.mark.xfail(
    strict=True,
    raises=AssertionError,
    reason="datagov._api sends DATA_GOV_API_KEY unvalidated: a CRLF .env key is retried "
    "as an outage and the error text returned to the caller quotes the key",
)
@pytest.mark.parametrize("tail", ["\r", " "])
async def test_a_data_gov_key_with_trailing_whitespace_never_reaches_an_error_message(
    data_gov_gateway, sleeps, monkeypatch, caplog, tail: str
) -> None:
    async with httpx.AsyncClient() as client:
        # Positive control: the clean key is sent and the search answers.
        monkeypatch.setenv("DATA_GOV_API_KEY", _DG_SECRET)
        assert await datagov.search(client, "water") == (0, [])
        assert data_gov_gateway == [_DG_SECRET]

        monkeypatch.setenv("DATA_GOV_API_KEY", _DG_SECRET + tail)
        with caplog.at_level(logging.DEBUG):
            try:
                outcome: object = await datagov.search(client, "water")
            except DataAggregatorError as exc:
                outcome = exc
    # Whatever the fix (refuse the key up front, or strip it), the key must not be
    # quoted back and a configuration error must not be retried as a dead network.
    assert _DG_SECRET not in str(outcome), outcome
    assert _DG_SECRET not in caplog.text
    assert sleeps == []


@pytest.mark.xfail(
    strict=True,
    raises=AssertionError,
    reason="datagov._api sends a non-ASCII DATA_GOV_API_KEY as is: search raises a bare "
    "UnicodeEncodeError instead of a DataAggregatorError",
)
async def test_a_non_ascii_data_gov_key_fails_as_a_server_error(
    data_gov_gateway, sleeps, monkeypatch
) -> None:
    async with httpx.AsyncClient() as client:
        monkeypatch.setenv("DATA_GOV_API_KEY", _DG_SECRET)  # positive control
        assert await datagov.search(client, "water") == (0, [])
        monkeypatch.setenv("DATA_GOV_API_KEY", "dg-SÉCRET")
        try:
            outcome: object = await datagov.search(client, "water")
        except Exception as exc:  # the type is what is under test
            outcome = exc
    assert not isinstance(outcome, UnicodeEncodeError), repr(outcome)
    assert isinstance(outcome, (DataAggregatorError, tuple)), repr(outcome)
    assert data_gov_gateway == [_DG_SECRET]  # the bad key never went out


# --------------------------------------------------------------------------
# NCBI_EMAIL / UNPAYWALL_EMAIL
# --------------------------------------------------------------------------


async def test_idconv_contact_address_prefers_ncbi_email_then_unpaywall_email(
    monkeypatch,
) -> None:
    record = {"records": [{"doi": "10.1/x", "pmid": 7}]}
    seen, handler = _recording(lambda _r: httpx.Response(200, json=record))
    cases = [
        (
            {"NCBI_EMAIL": "ncbi@example.org", "UNPAYWALL_EMAIL": "up@example.org"},
            "ncbi@example.org",
        ),
        ({"NCBI_EMAIL": "", "UNPAYWALL_EMAIL": "up@example.org"}, "up@example.org"),
        ({"UNPAYWALL_EMAIL": "up@example.org"}, "up@example.org"),
        ({"NCBI_EMAIL": "ncbi@example.org"}, "ncbi@example.org"),
        ({}, None),
        ({"NCBI_EMAIL": "", "UNPAYWALL_EMAIL": ""}, None),
    ]
    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        for env, email in cases:
            for name in ("NCBI_EMAIL", "UNPAYWALL_EMAIL"):
                monkeypatch.delenv(name, raising=False)
            for name, value in env.items():
                monkeypatch.setenv(name, value)
            out, err = await idconv.identifiers_for(client, "10.1/x")
            assert (out, err) == ({"doi": "10.1/x", "pmid": "7"}, None), env
            params = dict(seen[-1].url.params)
            expected = {"ids": "10.1/x", "format": "json", "tool": "data-aggregator-mcp"}
            if email is not None:
                expected["email"] = email
            assert params == expected, env
    assert len(seen) == len(cases)


async def test_unpaywall_leg_needs_unpaywall_email_and_ncbi_email_does_not_enable_it(
    monkeypatch, caplog
) -> None:
    answer = {"is_oa": True, "best_oa_location": {"url_for_pdf": "https://x.org/a.pdf"}}
    seen, handler = _recording(lambda _r: httpx.Response(200, json=answer))
    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        monkeypatch.setenv("NCBI_EMAIL", "ncbi@example.org")
        for unset in (None, ""):
            if unset is None:
                monkeypatch.delenv("UNPAYWALL_EMAIL", raising=False)
            else:
                monkeypatch.setenv("UNPAYWALL_EMAIL", unset)
            caplog.clear()
            with caplog.at_level(logging.WARNING, logger="data_aggregator_mcp.fulltext"):
                skipped = await fulltext._unpaywall(client, "10.1/x")
            assert skipped == fulltext.FullText()
            assert caplog.messages == [
                "full text: UNPAYWALL_EMAIL unset; skipping Unpaywall leg for '10.1/x'"
            ]
        assert seen == []
        # Positive control: the address enables the leg and is sent as the contact.
        monkeypatch.setenv("UNPAYWALL_EMAIL", "up@example.org")
        found = await fulltext._unpaywall(client, "10.1/x")
    (req,) = seen
    assert str(req.url) == "https://api.unpaywall.org/v2/10.1/x?email=up%40example.org"
    assert found.access == "open"
    assert found.file is not None and found.file.url == "https://x.org/a.pdf"


# --------------------------------------------------------------------------
# DATAVERSE_BASE_URL
# --------------------------------------------------------------------------


def test_dataverse_installation_precedence_landing_url_then_env_then_harvard(
    monkeypatch, caplog
) -> None:
    harvard, other = "10.7910/DVN/ABC", "10.5072/FK2/XYZ"
    landing = "https://data.example.edu/dataset.xhtml?persistentId=doi:10.5072/FK2/XYZ"
    monkeypatch.delenv("DATAVERSE_BASE_URL", raising=False)
    assert dataverse._base_url(harvard, None) == "https://dataverse.harvard.edu"
    assert dataverse._base_url(other, None) is None
    monkeypatch.setenv("DATAVERSE_BASE_URL", "")  # empty is unset
    assert dataverse._base_url(harvard, None) == "https://dataverse.harvard.edu"
    assert dataverse._base_url(other, None) is None

    monkeypatch.setenv("DATAVERSE_BASE_URL", "https://dv.example.org//")
    # The record's own landing URL names its installation and wins over the env...
    assert dataverse._base_url(other, landing) == "https://data.example.edu"
    assert dataverse._base_url(harvard, landing) == "https://data.example.edu"
    # ...which wins over the Harvard default, trailing slashes stripped.
    assert dataverse._base_url(harvard, None) == "https://dv.example.org"
    assert dataverse._base_url(other, None) == "https://dv.example.org"
    # A landing URL that names no web installation falls through to the env.
    assert dataverse._base_url(other, "ftp://data.example.edu/x") == "https://dv.example.org"
    assert dataverse._base_url(other, "/relative/path") == "https://dv.example.org"
    with caplog.at_level(logging.WARNING, logger="data_aggregator_mcp.dataverse"):
        assert dataverse._base_url(other, "https://[::1/x") == "https://dv.example.org"
    assert caplog.messages == [
        "ignoring malformed landing URL 'https://[::1/x' for 10.5072/FK2/XYZ: Invalid IPv6 URL"
    ]


async def test_dataverse_files_without_any_installation_makes_no_request(
    monkeypatch, caplog
) -> None:
    dataset = {"data": {"id": 1, "latestVersion": {"files": []}}}
    seen, handler = _recording(lambda _r: httpx.Response(200, json=dataset))
    monkeypatch.delenv("DATAVERSE_BASE_URL", raising=False)
    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        with caplog.at_level(logging.WARNING, logger="data_aggregator_mcp.dataverse"):
            assert await dataverse.files(client, "10.5072/FK2/XYZ") == []
        assert seen == []
        assert caplog.messages == [
            "Dataverse DOI 10.5072/FK2/XYZ: installation unknown (no landing URL, no "
            "DATAVERSE_BASE_URL, not a Harvard 10.7910 DOI); no file listing attempted"
        ]
        # Positive control: with the env set, the listing is asked of that installation.
        monkeypatch.setenv("DATAVERSE_BASE_URL", "https://dv.example.org/")
        assert await dataverse.files(client, "10.5072/FK2/XYZ") == []
    (req,) = seen
    assert str(req.url) == (
        "https://dv.example.org/api/datasets/:persistentId/?persistentId=doi%3A10.5072%2FFK2%2FXYZ"
    )


# --------------------------------------------------------------------------
# LLM_* and EMBEDDING_*
# --------------------------------------------------------------------------

_CHAT = {"choices": [{"message": {"content": '{"ok": 1}'}}]}
_VECTORS = {"data": [{"index": 0, "embedding": [1.0, 0.0]}]}


def _model_server():
    def answer(req: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json=_VECTORS if req.url.path.endswith("/embeddings") else _CHAT)

    return _recording(answer)


async def test_model_endpoints_are_off_when_the_base_is_unset_or_empty(monkeypatch) -> None:
    seen, handler = _model_server()
    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        for value in (None, ""):
            for name in ("LLM_API_BASE", "EMBEDDING_API_BASE"):
                if value is None:
                    monkeypatch.delenv(name, raising=False)
                else:
                    monkeypatch.setenv(name, value)
            # A key and a model without a base configure nothing.
            monkeypatch.setenv("LLM_API_KEY", "sk-1")
            monkeypatch.setenv("EMBEDDING_API_KEY", "sk-2")
            assert llm._config() is None and embeddings._config() is None
            assert embeddings.is_configured() is False
            assert (await llm.complete_json(client, system="s", user="u")) == (
                None,
                "no LLM endpoint configured (LLM_API_BASE is unset)",
            )
            assert (await embeddings.embed(client, ["q"])) == (
                None,
                "no embedding endpoint configured (EMBEDDING_API_BASE is unset)",
            )
        assert seen == []
        # Positive control: a base turns both on.
        monkeypatch.setenv("LLM_API_BASE", "http://models.example/v1")
        monkeypatch.setenv("EMBEDDING_API_BASE", "http://models.example/v1")
        assert embeddings.is_configured() is True
        assert (await llm.complete_json(client, system="s", user="u")) == ({"ok": 1}, None)
        assert (await embeddings.embed(client, ["q"])) == ([[1.0, 0.0]], None)
    assert [str(r.url) for r in seen] == [
        "http://models.example/v1/chat/completions",
        "http://models.example/v1/embeddings",
    ]


async def test_model_endpoint_defaults_slashes_and_optional_key(monkeypatch) -> None:
    seen, handler = _model_server()
    monkeypatch.setenv("LLM_API_BASE", "http://models.example/v1//")
    monkeypatch.setenv("EMBEDDING_API_BASE", "http://models.example/v1/")
    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        for key in (None, ""):  # keyless local servers: no Authorization header at all
            for name in ("LLM_API_KEY", "EMBEDDING_API_KEY"):
                if key is None:
                    monkeypatch.delenv(name, raising=False)
                else:
                    monkeypatch.setenv(name, key)
            assert (await llm.complete_json(client, system="s", user="u")) == ({"ok": 1}, None)
            assert (await embeddings.embed(client, ["q"])) == ([[1.0, 0.0]], None)
        # Positive control: a key and a model are sent as given.
        monkeypatch.setenv("LLM_API_KEY", "sk-llm")
        monkeypatch.setenv("EMBEDDING_API_KEY", "sk-emb")
        monkeypatch.setenv("LLM_MODEL", "llama3.1")
        monkeypatch.setenv("EMBEDDING_MODEL", "nomic-embed-text")
        assert (await llm.complete_json(client, system="s", user="u")) == ({"ok": 1}, None)
        assert (await embeddings.embed(client, ["q"])) == ([[1.0, 0.0]], None)
    sent = [
        (str(r.url), r.headers.get("authorization"), json.loads(r.content)["model"]) for r in seen
    ]
    chat, emb = "http://models.example/v1/chat/completions", "http://models.example/v1/embeddings"
    assert sent == [
        (chat, None, "gpt-4o-mini"),
        (emb, None, "text-embedding-3-small"),
        (chat, None, "gpt-4o-mini"),
        (emb, None, "text-embedding-3-small"),
        (chat, "Bearer sk-llm", "llama3.1"),
        (emb, "Bearer sk-emb", "nomic-embed-text"),
    ]


@pytest.mark.xfail(
    strict=True,
    raises=AssertionError,
    reason="llm._config: LLM_MODEL set but empty sends model '' instead of the "
    "gpt-4o-mini default (an empty LLM_API_BASE is treated as unset)",
)
async def test_an_empty_llm_model_falls_back_to_the_default(monkeypatch) -> None:
    seen, handler = _model_server()
    monkeypatch.setenv("LLM_API_BASE", "http://models.example/v1")
    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        monkeypatch.delenv("LLM_MODEL", raising=False)  # positive control: unset
        assert (await llm.complete_json(client, system="s", user="u")) == ({"ok": 1}, None)
        monkeypatch.setenv("LLM_MODEL", "")
        assert (await llm.complete_json(client, system="s", user="u")) == ({"ok": 1}, None)
    assert [json.loads(r.content)["model"] for r in seen] == ["gpt-4o-mini", "gpt-4o-mini"]


@pytest.mark.xfail(
    strict=True,
    raises=AssertionError,
    reason="embeddings._config: EMBEDDING_MODEL set but empty sends model '' instead of "
    "the text-embedding-3-small default (an empty EMBEDDING_API_BASE is treated as unset)",
)
async def test_an_empty_embedding_model_falls_back_to_the_default(monkeypatch) -> None:
    seen, handler = _model_server()
    monkeypatch.setenv("EMBEDDING_API_BASE", "http://models.example/v1")
    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        monkeypatch.delenv("EMBEDDING_MODEL", raising=False)  # positive control: unset
        assert (await embeddings.embed(client, ["q"])) == ([[1.0, 0.0]], None)
        monkeypatch.setenv("EMBEDDING_MODEL", "")
        assert (await embeddings.embed(client, ["q"])) == ([[1.0, 0.0]], None)
    assert [json.loads(r.content)["model"] for r in seen] == [
        "text-embedding-3-small",
        "text-embedding-3-small",
    ]


@pytest.mark.parametrize(
    ("base", "why"),
    [
        ("models.example/v1", "not an http(s) URL"),
        ("ftp://models.example/v1", "not an http(s) URL"),
        ("http://models.example/v1\r", "not an http(s) URL"),
        (" http://models.example/v1", "not an http(s) URL"),
    ],
)
async def test_a_model_base_that_is_not_an_http_url_is_skipped_with_its_name(
    monkeypatch, caplog, base: str, why: str
) -> None:
    seen, handler = _model_server()
    monkeypatch.setenv("LLM_API_BASE", base)
    monkeypatch.setenv("EMBEDDING_API_BASE", base)
    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        with caplog.at_level(logging.WARNING):
            assert (await llm.complete_json(client, system="s", user="u")) == (
                None,
                f"LLM_API_BASE is {why}",
            )
            assert (await embeddings.embed(client, ["q"])) == (None, f"EMBEDDING_API_BASE is {why}")
        assert seen == []
        assert caplog.messages == [
            f"query understanding skipped: LLM_API_BASE is {why}",
            f"semantic re-rank skipped: EMBEDDING_API_BASE is {why}",
        ]
        # Positive control: the same client reaches a well-formed base.
        monkeypatch.setenv("LLM_API_BASE", "http://models.example/v1")
        assert (await llm.complete_json(client, system="s", user="u")) == ({"ok": 1}, None)
    assert len(seen) == 1


# --------------------------------------------------------------------------
# CLI: --transport / --host / --port
# --------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("argv", "message"),
    [
        (["--transport", "ws"], "argument --transport: invalid choice: 'ws'"),
        (
            ["--transport", "http", "--port", "eighty"],
            "argument --port: invalid int value: 'eighty'",
        ),
    ],
)
def test_cli_rejects_unknown_transport_and_non_integer_port_with_usage(
    monkeypatch, capsys, argv: list[str], message: str
) -> None:
    served: list[dict] = []
    monkeypatch.setattr(http_transport, "serve_http", lambda **kw: served.append(kw))
    with pytest.raises(SystemExit) as stop:
        server.main(argv)
    assert stop.value.code == 2
    err = capsys.readouterr().err
    assert err.startswith("usage: data-aggregator-mcp ")
    assert message in err
    assert served == []
    # Positive control: valid flags reach serve_http with what was given.
    server.main(["--transport", "http", "--port", "8123", "--allow-host", "a.example:8123"])
    assert served == [
        {
            "host": "127.0.0.1",
            "port": 8123,
            "allow_hosts": ["a.example:8123"],
            "allow_origins": None,
            "stateless": False,
            "json_response": False,
        }
    ]


def _run_cli(*argv: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [sys.executable, "-m", "data_aggregator_mcp", *argv],
        env=_clean_env(),
        capture_output=True,
        text=True,
        timeout=60,
    )


@pytest.mark.xfail(
    strict=True,
    raises=AssertionError,
    reason="server._run_serve_cli takes --port as any int: an out-of-range port dies in "
    "uvicorn's bind with an OverflowError traceback and exit 1, not a usage error",
)
def test_an_out_of_range_port_is_a_usage_error_not_a_traceback() -> None:
    # Positive control: the CLI's own configuration error is one line, exit 2.
    refused = _run_cli("--transport", "http", "--host", "0.0.0.0", "--port", "8000")
    assert refused.returncode == 2
    assert "Traceback" not in refused.stderr
    assert "data-aggregator-mcp: [ValidationError] refusing to serve on non-loopback host" in (
        refused.stderr
    )

    bad = _run_cli("--transport", "http", "--port", "70000")
    assert "Traceback" not in bad.stderr, bad.stderr[-400:]
    assert bad.returncode == 2


def _free_port(host: str) -> int:
    with socket.socket() as s:
        s.bind((host, 0))
        return int(s.getsockname()[1])


@contextlib.contextmanager
def _serving(host: str) -> Generator[int]:
    """The packaged entry point serving HTTP on ``host``; yields the port."""
    port = _free_port(host)
    proc = subprocess.Popen(
        [sys.executable, "-m", "data_aggregator_mcp", "--transport", "http"]
        + ["--host", host, "--port", str(port)],
        env=_clean_env(),
        stdout=subprocess.DEVNULL,
        stderr=subprocess.PIPE,
    )
    try:
        deadline = time.monotonic() + 30
        while True:
            if proc.poll() is not None:
                _, err = proc.communicate()
                pytest.fail(f"server exited early: {err.decode(errors='replace')}")
            try:
                with socket.create_connection((host, port), timeout=0.5):
                    break
            except OSError:
                if time.monotonic() > deadline:  # pragma: no cover
                    pytest.fail(f"server on {host} did not accept connections within 30s")
                time.sleep(0.1)  # polling a socket, not a wait before an interaction
        yield port
    finally:
        proc.terminate()
        try:
            proc.wait(timeout=10)
        except subprocess.TimeoutExpired:  # pragma: no cover
            proc.kill()
            proc.wait(timeout=10)


_INITIALIZE = {
    "jsonrpc": "2.0",
    "id": 1,
    "method": "initialize",
    "params": {
        "protocolVersion": "2025-06-18",
        "capabilities": {},
        "clientInfo": {"name": "probe", "version": "1"},
    },
}
_POST = {"Content-Type": "application/json", "Accept": "application/json, text/event-stream"}


def _initialize_status(host: str, port: int) -> tuple[int, str]:
    url = f"http://{host}:{port}{http_transport.MCP_PATH}/"
    with httpx.Client(timeout=15) as client:
        resp = client.post(url, json=_INITIALIZE, headers=_POST)
    return resp.status_code, resp.text[:80]


@pytest.mark.xfail(
    strict=True,
    raises=AssertionError,
    reason="http_transport.build_security_settings: a loopback bind other than "
    "127.0.0.1/localhost/::1 (e.g. 127.0.0.2) derives a Host allowlist without the bound "
    "address, so every request to the server is refused 421",
)
def test_a_server_bound_to_another_loopback_address_answers_requests_to_it() -> None:
    assert http_transport._is_loopback("127.0.0.2") is True  # accepted without --allow-host
    with _serving("127.0.0.1") as port:  # positive control: the default bind answers
        assert _initialize_status("127.0.0.1", port)[0] == 200
    with _serving("127.0.0.2") as port:
        status, text = _initialize_status("127.0.0.2", port)
    assert status == 200, f"127.0.0.2 bind answered {status}: {text}"


async def _initialize_in_process(settings, host_header: str) -> int:
    app = http_transport.build_app(settings)
    async with (
        app.router.lifespan_context(app),
        httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url=f"http://{host_header}"
        ) as client,
    ):
        resp = await client.post(f"{http_transport.MCP_PATH}/", json=_INITIALIZE, headers=_POST)
    return resp.status_code


@pytest.mark.xfail(
    strict=True,
    raises=AssertionError,
    reason="http_transport.build_security_settings: --port 0 (bind any free port) derives "
    "the allowlist 127.0.0.1:0, which no request's Host header can match, so every "
    "request is refused 421",
)
async def test_port_0_derives_an_allowlist_that_admits_the_port_actually_bound() -> None:
    # Positive control: a fixed port admits its own Host header.
    fixed = http_transport.build_security_settings("127.0.0.1", 8123)
    assert await _initialize_in_process(fixed, "127.0.0.1:8123") == 200
    # uvicorn binds a free port for 0; 54321 stands for the one it picked.
    any_port = http_transport.build_security_settings("127.0.0.1", 0)
    assert await _initialize_in_process(any_port, "127.0.0.1:54321") == 200
