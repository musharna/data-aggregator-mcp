"""Shared pytest fixtures for data-aggregator-mcp."""

from __future__ import annotations

import os

import httpx
import pytest

from data_aggregator_mcp import (
    _http,
    _ratelimit,
    egress,
    europepmc,
    massive,
    router,
    taxonomy,
    zenodo,
)
from tests._live_deadline import (  # noqa: F401 - registered by name: stop before the job limit
    pytest_runtest_protocol,
    pytest_sessionstart,
)
from tests._upstream_down import (  # noqa: F401 - registered by name: a live outage is a skip
    _record_down_upstreams,
    pytest_runtest_makereport,
    pytest_sessionfinish,
)

# Every environment variable the server reads as configuration. A test's behavior must
# not depend on which of these happen to be exported in the shell that runs it: with
# UNPAYWALL_EMAIL set, `fulltext.find()` takes the Unpaywall leg, and a test that mocked
# only EuropePMC then dies on an unregistered request. CI has never caught that class
# because CI's environment is empty — the suite was only ever hermetic by accident.
_APP_ENV_VARS = (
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

# Captured at import, before any fixture clears them, because the live tests need the
# real values back. DATA_AGGREGATOR_MCP_LIVE is deliberately absent: it selects which
# tests run, it is not server configuration.
_REAL_ENV = {name: os.environ[name] for name in _APP_ENV_VARS if name in os.environ}


@pytest.fixture(autouse=True)
def _reset_process_singletons():
    """Reset module-level process-lifetime state between tests.

    The rate-limiter buckets and the resolve cache live at module scope so they
    persist across tool calls in the long-lived stdio server (one event loop for
    the process). pytest-asyncio gives each test a *fresh* event loop, so a
    bucket created in one test's now-closed loop would misfire if reused by a
    later test. Clearing both before each test restores the one-loop assumption
    the production code is built on. (test_ratelimit.py also resets locally;
    this lifts that to every test file.)
    """
    _ratelimit.reset()
    router._RESOLVE_CACHE.clear()
    taxonomy._CACHE.clear()
    zenodo._SEARCH_CACHE.clear()  # search-seeded record cache (resolve double-fetch skip)
    massive._COUNTS.clear()  # word counts kept for the next search
    yield
    _ratelimit.reset()
    router._RESOLVE_CACHE.clear()
    taxonomy._CACHE.clear()
    zenodo._SEARCH_CACHE.clear()
    massive._COUNTS.clear()


@pytest.fixture(autouse=True)
def _isolate_app_env(monkeypatch, tmp_path):
    """Run every test against an empty server configuration.

    A test that wants a variable set says so with ``monkeypatch.setenv`` — which still
    wins, since it runs inside the test body, after this fixture. Live tests that need
    the operator's real credentials take the ``live_env`` fixture below.
    """
    for name in _APP_ENV_VARS:
        monkeypatch.delenv(name, raising=False)
    # The egress guard is the one control that must be OFF by default here, and the reason
    # is specific: under MockTransport no request leaves the process, so there is no egress
    # to guard — but the guard would still resolve every fictional host the fixtures use
    # ("https://x/", "https://pub.example"). That is real DNS on the critical path of fake
    # requests: ~160ms per NXDOMAIN, which silently ate the headroom in
    # test_fetch_parallel_overlaps_in_time. Tests that mean to exercise the guard delete
    # this themselves — see tests/test_egress.py.
    monkeypatch.setenv("DATA_AGGREGATOR_MCP_ALLOW_PRIVATE_EGRESS", "1")
    egress._clear_cache()
    # Mocked requests pace against a private NCBI schedule: the machine's would make
    # them wait on live servers here, and delay those. A live run keeps the machine's,
    # since its requests do reach NCBI.
    if os.environ.get("DATA_AGGREGATOR_MCP_LIVE") != "1":
        monkeypatch.setenv(_ratelimit.STATE_DIR_ENV, str(tmp_path))


@pytest.fixture(autouse=True)
def _live_clients_send_the_servers_name(monkeypatch):
    """A live test asks its source as the server does, by name. Most open a client of their
    own, which sent httpx's name: Zenodo refuses one version of that, so 22 of them failed
    every night from 2026-12-21, on requests the server no longer sends."""
    if os.environ.get("DATA_AGGREGATOR_MCP_LIVE") != "1":
        return
    real = httpx.AsyncClient.__init__

    def init(self, *args, headers=None, **kwargs):
        named = {"User-Agent": _http.USER_AGENT, **dict(headers or {})}
        real(self, *args, headers=named, **kwargs)

    monkeypatch.setattr(httpx.AsyncClient, "__init__", init)


@pytest.fixture
def live_env(_isolate_app_env, monkeypatch):
    """Opt back in to the real environment captured at import.

    Live tests talk to real upstreams, which want the identifiers and keys those
    upstreams require. Depends on ``_isolate_app_env`` explicitly so the restore is
    ordered after the clear rather than relying on fixture-ordering luck.
    """
    for name, value in _REAL_ENV.items():
        monkeypatch.setenv(name, value)
    return dict(_REAL_ENV)


# Captured at import, before the fixture below replaces it.
_MINED_LINKS = europepmc.mined_links


@pytest.fixture(autouse=True)
def _no_text_mining(monkeypatch):
    """Resolve a paper without asking Europe PMC which accessions its text names.

    Every paper resolve makes that call, and the resolve tests mock exactly the requests
    they are about (elink, idconv, full text), so an extra one failed 14 of them as an
    unexpected request. A test that means to exercise it takes ``text_mining``.
    """

    async def nothing(client, *, pmid=None, pmcid=None):
        return [], None, None

    monkeypatch.setattr(europepmc, "mined_links", nothing)


@pytest.fixture
def text_mining(_no_text_mining, monkeypatch):
    """Opt back in to the real ``europepmc.mined_links``."""
    monkeypatch.setattr(europepmc, "mined_links", _MINED_LINKS)


def pytest_configure():
    """Keep mutmut's statistics mode out of the processes the tests start.

    In that mode every mutated function asks mutmut for its settings, and a
    process started outside mutants/ has none and dies. Without the variable
    mutmut uses its own copy of the mode here, and a child runs the plain code.
    """
    if os.environ.get("MUTANT_UNDER_TEST") == "stats":
        del os.environ["MUTANT_UNDER_TEST"]
