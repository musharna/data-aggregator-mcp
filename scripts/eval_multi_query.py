#!/usr/bin/env python3
"""Recall-lift eval harness for ``search(multi_query=true)`` (A2.P2).

Runs each query in ``eval_multi_query_fixture.json`` twice — with ``multi_query=false``
(a single keyword query) and ``multi_query=true`` (LLM-generated diverse reformulations
fanned out, deduped union re-ranked against the original query) — computes recall@20
against the fixture's known-relevant ids, and PRINTS the per-query + mean lift. This is a
"show it works" instrument, NOT a pytest assertion: live recall varies run to run, the
labeled set is small/illustrative, and the LLM is nondeterministic in general (we pin
temperature=0 but endpoints differ).

Gated: requires BOTH ``DATA_AGGREGATOR_MCP_LIVE=1`` (real upstream APIs) and an LLM
endpoint (``LLM_API_BASE``). Exits early with a message if either is missing. A semantic
re-rank (``EMBEDDING_API_BASE``) sharpens the ordering but is optional — without it the
deduped union is returned interleaved (still a recall win, just unranked).

Usage:
    DATA_AGGREGATOR_MCP_LIVE=1 LLM_API_BASE=https://... [LLM_API_KEY=...] \
        [EMBEDDING_API_BASE=https://...] python scripts/eval_multi_query.py

Interpreting the output: a POSITIVE mean lift means multi-query surfaced more
known-relevant ids in the top-20 across the set; per-query lifts of 0 are expected when a
single phrasing already covers the relevant records. Multi-query can only ADD candidates
(the original is always variant 0), so a NEGATIVE lift is only possible via re-rank
reordering pushing a baseline hit out of the top-20 — what matters is the aggregate signal.

A query is left out of the mean, and its row says why, when it cannot be measured: its
fixture entry is malformed or has no labels, a search for it raised, or multi-query fell
back to the single query (``errors['multi_query']``), which makes "on" the "off" run. A
row whose runs reported errors (a source down or rate-limited, no embedding endpoint) is
still measured, with the error keys of each run printed under it.
"""

from __future__ import annotations

import asyncio
import json
import os
import sys
from pathlib import Path

import httpx

from data_aggregator_mcp import router
from data_aggregator_mcp._http import USER_AGENT
from data_aggregator_mcp.models import SearchResult

_FIXTURE = Path(__file__).with_name("eval_multi_query_fixture.json")
_K = 20


def _result_ids(result: SearchResult) -> set[str]:
    """All identifiers a result row might match a fixture id by (id + doi)."""
    ids: set[str] = set()
    for r in result.results:
        if r.id:
            ids.add(r.id.lower())
        if r.doi:
            ids.add(r.doi.lower())
    return ids


def _recall_at_k(found: set[str], relevant: list[str]) -> float:
    if not relevant:
        return 0.0
    rel = {x.lower() for x in relevant}
    hit = sum(1 for x in rel if x in found)
    return hit / len(rel)


def _labels(entry: object) -> tuple[str, list[str]]:
    """The query and its known-relevant ids, or ValueError saying what is wrong with the
    fixture entry. An entry with no labels has no recall to lift, so it is refused too."""
    if not isinstance(entry, dict):
        raise ValueError(f"fixture entry is a {type(entry).__name__}, not an object")
    query, relevant = entry.get("query"), entry.get("relevant")
    if not isinstance(query, str) or not query.strip():
        raise ValueError("'query' must be a non-empty string")
    if not isinstance(relevant, list) or not all(isinstance(x, str) for x in relevant):
        raise ValueError("'relevant' must be a list of strings")
    if not relevant:
        raise ValueError("'relevant' is empty, so recall is undefined")
    return query, relevant


class _NotMeasured(Exception):
    """The query ran, but the two runs do not measure what multi-query adds. ``note``
    carries the runs' other errors, which the row still shows."""

    def __init__(self, reason: str, note: str | None) -> None:
        super().__init__(reason)
        self.note = note


def _error_note(off: SearchResult, on: SearchResult) -> str | None:
    """The errors each run reported, by key (a source, or a note such as ``semantic``):
    a source that failed in one run only moves the lift for a reason that is not
    multi-query, so the row says so. ``multi_query`` itself is left out: a row that has
    it is not measured, and its reason already names it."""
    keys = {name: sorted(set(r.errors) - {"multi_query"}) for name, r in (("off", off), ("on", on))}
    parts = [f"{name}=[{', '.join(k)}]" for name, k in keys.items()]
    return f"errors {' '.join(parts)}" if any(keys.values()) else None


async def _measure(
    client: httpx.AsyncClient, query: str, relevant: list[str]
) -> tuple[float, float, str | None]:
    """Recall@K off and on for one query, and the note on its errors. Raises _NotMeasured
    when multi-query fell back to the single query: the "on" run is then the "off" run."""
    off = await router.search_page(client, query=query, size=_K, multi_query=False)
    on = await router.search_page(client, query=query, size=_K, multi_query=True)
    note = _error_note(off, on)
    if "multi_query" in on.errors:
        raise _NotMeasured(f"multi-query did not run: {on.errors['multi_query']}", note)
    off_r = _recall_at_k(_result_ids(off), relevant)
    on_r = _recall_at_k(_result_ids(on), relevant)
    return off_r, on_r, note


async def main() -> int:
    if os.environ.get("DATA_AGGREGATOR_MCP_LIVE") != "1":
        print("SKIP: set DATA_AGGREGATOR_MCP_LIVE=1 to run the live eval.")
        return 0
    if not os.environ.get("LLM_API_BASE"):
        print("SKIP: set LLM_API_BASE (an OpenAI-compatible /chat/completions endpoint) to run.")
        return 0

    fixture = json.loads(_FIXTURE.read_text())
    queries = fixture["queries"]
    lifts: list[float] = []

    print(f"Recall@{_K} — multi_query off vs on  ({len(queries)} queries)\n")
    print(f"{'off':>6}  {'on':>6}  {'lift':>6}  query")
    print("-" * 72)

    async with httpx.AsyncClient(
        follow_redirects=True, headers={"User-Agent": USER_AGENT}
    ) as client:
        for entry in queries:
            # One query's failure is that query's row: each is its own live measurement,
            # and the rest of the set is still worth reporting.
            label = repr(entry)
            try:
                query, relevant = _labels(entry)
                label = query
                off_r, on_r, note = await _measure(client, query, relevant)
            except Exception as e:
                why = str(e) if isinstance(e, _NotMeasured) else f"{type(e).__name__}: {e}"
                print(f"{'-':>6}  {'-':>6}  {'-':>6}  {label[:48]}  (not measured: {why})")
                if isinstance(e, _NotMeasured) and e.note:
                    print(f"{'':>24}{e.note}")
                continue
            lift = on_r - off_r
            lifts.append(lift)
            print(f"{off_r:6.2f}  {on_r:6.2f}  {lift:+6.2f}  {query[:48]}")
            if note:
                print(f"{'':>24}{note}")

    mean = f"{sum(lifts) / len(lifts):+.3f}" if lifts else "n/a"
    print("-" * 72)
    print(
        f"mean recall@{_K} lift (on - off): {mean}  ({len(lifts)} of {len(queries)} queries measured)"
    )
    return 0


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
