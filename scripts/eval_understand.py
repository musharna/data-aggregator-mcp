#!/usr/bin/env python3
"""Recall-lift eval harness for ``search(understand=true)`` (A2.P1).

Runs each natural-language query in ``eval_understand_fixture.json`` twice — with
``understand=false`` (raw keyword query) and ``understand=true`` (LLM NL→structured
rewrite) — computes recall@20 against the fixture's known-relevant ids, and PRINTS the
per-query + mean lift. This is a "show it works" instrument, NOT a pytest assertion:
live recall varies run to run, the labeled set is small/illustrative, and the LLM is
nondeterministic in general (we pin temperature=0 but endpoints differ).

Gated: requires BOTH ``DATA_AGGREGATOR_MCP_LIVE=1`` (real upstream APIs) and an LLM
endpoint (``LLM_API_BASE``). Exits early with a message if either is missing.

Usage:
    DATA_AGGREGATOR_MCP_LIVE=1 LLM_API_BASE=https://... [LLM_API_KEY=...] \
        python scripts/eval_understand.py

Interpreting the output: a POSITIVE mean lift means understanding surfaced more
known-relevant ids in the top-20 across the set; per-query lifts of 0 are expected for
queries with no extractable structure. A negative lift on a single query is possible
(the rewrite narrowed too far) — what matters is the aggregate signal.

The top 20 is the search's first 20 rows: a page the router cut short at its character
budget (``errors['page_size']``) is continued through ``next_cursor`` until 20 rows are
read or the results end.

A query whose rewrite was unavailable (the endpoint failed or answered nothing usable)
is printed with ``n/a`` and left out of the mean: the router then runs the raw query
again, so its "lift" measures nothing about understanding. A query where a source failed
in either run is kept in the mean (a rewrite can trip a source's parser, which is
understanding's own effect) and the failed sources are printed under its row. A malformed
fixture entry is named by its position and skipped; the eval then exits 1.
"""

from __future__ import annotations

import asyncio
import json
import os
import sys
from pathlib import Path

import httpx

from data_aggregator_mcp import router, sources
from data_aggregator_mcp._http import USER_AGENT
from data_aggregator_mcp.models import SearchResult

_FIXTURE = Path(__file__).with_name("eval_understand_fixture.json")
_K = 20
# Pages read to fill the top _K, the first included. A page the router cuts short still
# holds at least one hit, so _K pages always fill it; the bound only stops a cursor that
# keeps answering empty pages.
_MAX_PAGES = _K


async def _top_k(client: httpx.AsyncClient, query: str, *, understand: bool) -> SearchResult:
    """The search's first ``_K`` rows, following ``next_cursor`` while they are short: the
    router stops a page at its character budget and the cursor holds the rest. ``errors``
    holds every page's, the first page's text where two share a key."""
    page = await router.search_page(client, query=query, size=_K, understand=understand)
    rows = list(page.results)
    errors = dict(page.errors)
    cursor = page.next_cursor
    for _ in range(_MAX_PAGES - 1):
        if len(rows) >= _K or cursor is None:
            break
        more = await router.search_page(client, cursor=cursor)
        rows.extend(more.results)
        errors = {**more.errors, **errors}
        cursor = more.next_cursor
    return page.model_copy(update={"results": rows[:_K], "errors": errors})


def _result_ids(result) -> set[str]:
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


def _entry_problem(entry: object) -> str | None:
    """Why a fixture entry cannot be measured, or None. A string ``relevant`` would be
    read as its characters, and a padded id never equals a normalized one."""
    if not isinstance(entry, dict):
        return "not an object"
    query = entry.get("query")
    if not isinstance(query, str) or not query.strip():
        return "'query' must be a non-empty string"
    relevant = entry.get("relevant")
    if not (
        isinstance(relevant, list) and relevant and all(isinstance(x, str) and x for x in relevant)
    ):
        return "'relevant' must be a non-empty list of id strings"
    for x in relevant:
        if x != x.strip():
            return f"'relevant' id {x!r} has surrounding whitespace and can never match"
    return None


def _failed_sources(result) -> tuple[str, ...]:
    """The sources (and sub-streams, ``omics/geo``) that failed in a run, sorted. The
    other ``errors`` keys are notes about the search (``understand``, ``total``, ...)."""
    return tuple(sorted(k for k in result.errors if k.split("/", 1)[0] in sources.ADAPTERS))


def _queries(n: int) -> str:
    return "1 query" if n == 1 else f"{n} queries"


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
    malformed = unavailable = with_failures = 0

    print(f"Recall@{_K} — understand off vs on  ({len(queries)} queries)\n")
    print(f"{'off':>6}  {'on':>6}  {'lift':>6}  query")
    print("-" * 72)

    async with httpx.AsyncClient(
        follow_redirects=True, headers={"User-Agent": USER_AGENT}
    ) as client:
        for n, q in enumerate(queries, 1):
            problem = _entry_problem(q)
            if problem is not None:
                malformed += 1
                print(f"{'skip':>6}  fixture entry {n}: {problem}")
                continue
            query, relevant = q["query"], q["relevant"]
            off = await _top_k(client, query, understand=False)
            on = await _top_k(client, query, understand=True)
            off_r = _recall_at_k(_result_ids(off), relevant)
            if "understand" in on.errors:
                # The router ran the raw query again: nothing about understanding measured.
                unavailable += 1
                print(f"{off_r:6.2f}  {'n/a':>6}  {'n/a':>6}  {query[:48]}")
                print(f"{'':6}  understanding unavailable: {on.errors['understand']}")
                continue
            on_r = _recall_at_k(_result_ids(on), relevant)
            lift = on_r - off_r
            lifts.append(lift)
            print(f"{off_r:6.2f}  {on_r:6.2f}  {lift:+6.2f}  {query[:48]}")
            off_failed, on_failed = _failed_sources(off), _failed_sources(on)
            if off_failed or on_failed:
                with_failures += 1
                print(
                    f"{'':6}  sources failed: off {', '.join(off_failed) or 'none'}; "
                    f"on {', '.join(on_failed) or 'none'}"
                )

    print("-" * 72)
    if lifts:
        mean_lift = sum(lifts) / len(lifts)
        print(
            f"mean recall@{_K} lift (on - off): {mean_lift:+.3f} "
            f"over {len(lifts)} of {_queries(len(queries))}"
        )
    else:
        print(f"mean recall@{_K} lift (on - off): n/a (no query measured)")
    if unavailable:
        print(
            f"{_queries(unavailable)} left out: "
            "understanding was unavailable, so the on run was the raw query again."
        )
    if with_failures:
        print(
            f"{_queries(with_failures)} ran with a "
            "failed source (marked above); the lift may reflect the outage."
        )
    if malformed:
        print(f"fixture entries skipped: {malformed}.")
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
