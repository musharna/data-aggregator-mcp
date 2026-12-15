"""Edge inputs to ``server``'s wire layer and search CLI that the other server tests
never sent: result values JSON has no type for, a search page whose ``errors`` holds
only notes, and a ``--size`` the tool schema refuses.
"""

from __future__ import annotations

import json

import httpx
import pytest
from mcp.client import Client

from data_aggregator_mcp import server
from data_aggregator_mcp.models import SearchResult

# --- operate cells that JSON has no type for --------------------------------------------

_TYPED_CELLS_SQL = (
    "SELECT 'A' AS site, DATE '2024-01-02' AS day, "
    "TIMESTAMP '2024-01-02 03:04:05' AS ts, 1.50::DECIMAL(5, 2) AS amount, "
    "'00000000-0000-0000-0000-000000000001'::UUID AS u, '\\x00\\xFF'::BLOB AS b, "
    "TIME '10:00:00' AS t"
)


def _duckdb_rows(sql: str) -> dict:
    """What ``duckquery`` hands back for ``sql``: DuckDB's own Python values for each
    cell, read from a real (in-memory, network-free) DuckDB connection."""
    duckdb = pytest.importorskip("duckdb")
    con = duckdb.connect()
    try:
        rel = con.sql(sql)
        names = [d[0] for d in rel.description]
        rows = [dict(zip(names, r, strict=True)) for r in rel.fetchall()]
    finally:
        con.close()
    return {"columns": [{"name": n} for n in names], "rows": rows, "truncated": False}


@pytest.fixture
def operate_returns(monkeypatch):
    def install(result: dict) -> None:
        async def fake_run(client, rid, op, **kwargs):
            return {**result, "file": "obs.csv", "op": op}

        monkeypatch.setattr(server.operate, "run", fake_run)

    return install


async def test_operate_rows_with_dates_decimals_uuids_and_blobs_reach_the_client(
    operate_returns,
) -> None:
    """``operate`` returns DuckDB's cells as Python objects. ``_call_tool`` encoded the
    result with ``json.dumps``, which raised on the first ``date``, so ``head``/``sql`` on
    any CSV with an ISO date column failed the whole call with "Object of type date is not
    JSON serializable". Driven through the real SDK client, in memory."""
    operate_returns(_duckdb_rows(_TYPED_CELLS_SQL))
    async with Client(server.server) as c:
        out = await c.call_tool("operate", {"id": "zenodo:1", "op": "sql", "query": "x"})
    assert out.is_error is False, out.content[0].text
    assert out.structured_content is not None
    assert out.structured_content["rows"] == [
        {
            "site": "A",
            "day": "2024-01-02",
            "ts": "2024-01-02T03:04:05",
            "amount": "1.50",
            "u": "00000000-0000-0000-0000-000000000001",
            "b": "AP8=",
            "t": "10:00:00",
        }
    ]
    # The text block and structuredContent say the same thing about every cell.
    assert json.loads(out.content[0].text) == out.structured_content


async def test_operate_rows_of_plain_json_values_are_unchanged(operate_returns) -> None:
    """Positive control: a result that was JSON already reaches the client as it was."""
    plain = _duckdb_rows("SELECT 'A' AS site, 3 AS n, 0.5::DOUBLE AS r, NULL AS z, true AS ok")
    operate_returns(plain)
    async with Client(server.server) as c:
        out = await c.call_tool("operate", {"id": "zenodo:1", "op": "sql", "query": "x"})
    assert out.is_error is False
    expected = {**plain, "file": "obs.csv", "op": "sql"}
    assert out.structured_content == expected
    assert out.content[0].text == json.dumps(expected, indent=2)


# --- search CLI: notes in ``errors`` are not failures ------------------------------------


def _zero_hits(request: httpx.Request) -> httpx.Response:
    return httpx.Response(200, json={"hits": {"total": 0, "hits": []}})


@pytest.fixture
def zenodo_answers_nothing(monkeypatch):
    """Every request the CLI's search makes answers a well-formed empty Zenodo page; the
    real router and adapter run, only the socket is replaced. The egress hook resolves
    the host in DNS, which an offline run cannot, so it is let through."""
    real = httpx.AsyncClient.__init__

    def init(self, *args, **kwargs):
        kwargs["transport"] = httpx.MockTransport(_zero_hits)
        real(self, *args, **kwargs)

    async def allow(request) -> None:
        return None

    monkeypatch.setattr(httpx.AsyncClient, "__init__", init)
    monkeypatch.setattr(server.egress, "enforce_on_request", allow)


def test_search_cli_exits_0_when_errors_holds_only_a_note(zenodo_answers_nothing, capsys) -> None:
    """A stray quote is dropped by the router and reported in ``errors['unbalanced']``.
    The CLI counted every key of ``errors`` as a failed source, so a search that ran and
    found nothing exited 1 claiming "every source failed"."""
    server.main(["search", "--sources", "zenodo", 'rice "tapetum'])
    captured = capsys.readouterr()
    assert captured.out == "[]\n"
    assert captured.err.splitlines() == [
        'data-aggregator-mcp search: unbalanced: dropped an unmatched " that most sources '
        "cannot parse; searched for: rice tapetum"
    ]


def _page(results: list, errors: dict) -> dict:
    return SearchResult(
        query="q", total=len(results), count=len(results), results=results, errors=errors
    ).model_dump()


@pytest.mark.parametrize(
    "label",
    ["zenodo", "zenodo/title", "omics/sra", "datacite/deposits#v1", "literature/openaire"],
)
def test_search_cli_still_exits_1_when_a_source_failed(monkeypatch, capsys, label) -> None:
    """Positive control: a failed source is keyed by its stream label (the source, a
    ``/<stream>`` of it, a ``#v<n>`` query variant) and still fails the run, notes or not."""

    async def failed(name, args):
        return _page([], {"total": "a note", label: "UpstreamUnavailableError: 503"})

    monkeypatch.setattr(server, "_dispatch", failed)
    with pytest.raises(SystemExit) as exc:
        server.main(["search", "rice"])
    assert exc.value.code == 1
    assert capsys.readouterr().err.splitlines()[-1] == (
        "data-aggregator-mcp search: every source failed"
    )


def _note_keys() -> set[str]:
    """Every literal ``errors["..."]`` key the search path writes, read from its source."""
    import inspect
    import re

    from data_aggregator_mcp import _ontology, router

    text = inspect.getsource(router) + inspect.getsource(_ontology)
    return set(re.findall(r"""errors(?:\[|\.setdefault\()\s*["']([a-z_]+)["']""", text))


def test_no_note_the_router_writes_counts_as_a_failed_source() -> None:
    """A source named like a note (``total``, ``sources``) would make that note fail the
    CLI again; a note renamed to a source's name would too."""
    notes = _note_keys()
    assert {"unbalanced", "sources", "total", "next_page", "taxonomy", "mesh"} <= notes
    assert [k for k in sorted(notes) if server._is_source_failure(k)] == []
    # Positive control: every source in the catalog is a failure when keyed by name.
    assert all(server._is_source_failure(s["name"]) for s in server._SOURCES)


# --- search CLI: a size the tool refuses -------------------------------------------------


@pytest.fixture
def searched(monkeypatch):
    calls: list[dict] = []

    async def fake_dispatch(name, args):
        calls.append(args)
        return _page([], {})

    monkeypatch.setattr(server, "_dispatch", fake_dispatch)
    return calls


@pytest.mark.parametrize("size", ["0", "-1", "-50"])
def test_search_cli_refuses_a_size_below_1(searched, capsys, size) -> None:
    """``search``'s schema sets ``size`` to at least 1, but the CLI called ``_dispatch``
    directly, past that check: ``--size 0`` searched nothing and printed ``[]`` with exit
    0 (indistinguishable from "no hits"), and ``--size -1`` sent ``size=-1`` upstream."""
    with pytest.raises(SystemExit) as exc:
        server.main(["search", "--size", size, "rice"])
    assert exc.value.code == 2
    assert searched == []
    assert f"argument --size: must be at least 1, got {size}" in capsys.readouterr().err


def test_search_cli_accepts_a_size_of_1(searched) -> None:
    """Positive control: the smallest size the schema allows still searches."""
    server.main(["search", "--size", "1", "rice"])
    assert searched == [{"query": "rice", "size": 1, "sources": None}]


def test_search_cli_names_a_size_that_is_not_an_int_as_before(searched, capsys) -> None:
    """The refusal of a non-integer keeps the words argparse's ``int`` gave it."""
    with pytest.raises(SystemExit) as exc:
        server.main(["search", "--size", "ten", "rice"])
    assert exc.value.code == 2
    assert searched == []
    assert "argument --size: invalid int value: 'ten'" in capsys.readouterr().err
