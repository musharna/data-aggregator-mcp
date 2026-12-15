"""Edge inputs to ``server``'s wire layer that the other server tests never sent:
result values JSON has no type for.
"""

from __future__ import annotations

import json

import pytest
from mcp.client import Client

from data_aggregator_mcp import server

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
