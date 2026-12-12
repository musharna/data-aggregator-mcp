"""Adapter: data-aggregator-mcp (this repository), run with the project's own venv.

    .venv/bin/python benchmarks/competitors/run_dam.py '<json spec>'

Calls the same entry point the MCP server and the perf ratchet use
(``server._dispatch``), so the tool code under test is what a client reaches. Prints
one JSON result (see tasks.py). Only the tool call is timed.
"""

from __future__ import annotations

import asyncio
import json
import sys
import time
from typing import Any

if not getattr(sys.modules.get("sitecustomize"), "BENCH_GUARD", False):
    sys.exit("run_dam: the network guard is not loaded (PYTHONPATH must hold netguard/)")

from data_aggregator_mcp import license_compat, server  # noqa: E402


def _plain(obj: Any) -> Any:
    if hasattr(obj, "model_dump"):
        return obj.model_dump(mode="json")
    if isinstance(obj, dict):
        return {k: _plain(v) for k, v in obj.items()}
    if isinstance(obj, list):
        return [_plain(v) for v in obj]
    return obj


def _records(result: Any) -> list[dict]:
    out = []
    for r in result.get("results", []):
        url = next(
            (lk["target_id"] for lk in r.get("links", []) if lk["target_id"].startswith("http")),
            None,
        )
        out.append(
            {
                "id": r["id"].split(":", 1)[1],
                "title": r.get("title"),
                "url": url,
                "license": r.get("license"),
                "doi": r.get("doi"),
            }
        )
    return out


async def _search(query: str, source: str, limit: int) -> tuple[list[dict], dict, int]:
    """One search, then its next_cursor while fewer than ``limit`` records have come back
    (the way a client pages this server). Returns records, errors, calls made."""
    args: dict[str, Any] = {"query": query, "sources": [source], "size": limit}
    recs: list[dict] = []
    errors: dict = {}
    calls = 0
    while True:
        r = _plain(await server._dispatch("search", args))
        calls += 1
        recs += _records(r)
        errors.update(r.get("errors") or {})
        if len(recs) >= limit or not r.get("next_cursor"):
            break
        args = {"cursor": r["next_cursor"]}
    if errors and not recs:  # a source that failed is reported, not scored as empty
        raise RuntimeError(f"search errors: {errors}")
    return recs[:limit], errors, calls


async def run(task: str, inp: dict, workdir: str) -> dict:
    if task == "zenodo-manifest":
        r = _plain(await server._dispatch("resolve", {"id": f"zenodo:{inp['record_id']}"}))
        return {
            "files": [
                {
                    "name": f["name"],
                    "size": f.get("size"),
                    "md5": (f.get("checksum") or "").removeprefix("md5:") or None,
                }
                for f in r.get("files", [])
            ]
        }
    if task in ("fetch-verified", "fetch-tampered"):
        r = _plain(
            await server._dispatch("fetch", {"id": f"zenodo:{inp['record_id']}", "dest": workdir})
        )
        paths = r.get("paths") or [f.get("path") for f in r.get("files", [])]
        return {"files": [{"name": p.rsplit("/", 1)[-1], "path": p} for p in paths if p]}
    if task == "csv-preview":
        r = _plain(
            await server._dispatch(
                "operate",
                {
                    "op": "head",
                    "id": f"zenodo:{inp['record_id']}",
                    "file": inp["file"],
                    "n": inp["rows"],
                },
            )
        )
        if r.get("error"):
            raise RuntimeError(r["error"])
        cols = r.get("columns") or []
        names = [c["name"] if isinstance(c, dict) else c for c in cols]
        rows = [[row[c] for c in names] if isinstance(row, dict) else row for row in r["rows"]]
        return {"columns": names, "rows": rows}
    if task.startswith("kaggle-search") or task == "zenodo-dataset-search":
        source = "zenodo" if task == "zenodo-dataset-search" else "kaggle"
        recs, errors, calls = await _search(inp["query"], source, inp["limit"])
        return {"records": recs, "errors": errors, "calls": calls}
    if task == "license-kaggle-records":
        # What resolve(id, use="commercial") does with a record (server.py): the record's
        # licence as its adapter normalized it, the source's blanket default if any.
        r = await server._dispatch(
            "search", {"query": inp["query"], "sources": ["kaggle"], "size": inp["limit"]}
        )
        default, policy = server.sources.default_license_for("kaggle")
        word = {"ALLOW": "allow", "DENY": "deny", "REVIEW": "unknown"}
        verdicts = []
        for rec in _plain(r)["results"]:
            v = license_compat.check(
                rec.get("license"), "commercial", source_default=default, source_policy=policy
            )
            verdicts.append(
                {
                    "id": rec["id"].split(":", 1)[1],
                    "license": rec.get("license"),
                    "verdict": word[v.verdict],
                    "raw": f"{v.verdict}: {v.reason}",
                }
            )
        return {"verdicts": verdicts}
    if task == "license-text":
        word = {"ALLOW": "allow", "DENY": "deny", "REVIEW": "unknown"}
        verdicts = []
        for s in inp["licenses"]:
            v = license_compat.check(s, "commercial")
            verdicts.append(
                {"license": s, "verdict": word[v.verdict], "raw": f"{v.verdict}: {v.reason}"}
            )
        return {"verdicts": verdicts}
    raise KeyError(task)


def main() -> None:
    spec = json.loads(sys.argv[1])
    t0 = time.perf_counter()
    try:
        out = asyncio.run(run(spec["task"], spec["inputs"], spec["workdir"]))
        res = {"status": "ran", "ok": True, "output": out, "error": None}
    except Exception as exc:
        res = {"status": "ran", "ok": False, "output": {}, "error": f"{type(exc).__name__}: {exc}"}
    res["elapsed_s"] = time.perf_counter() - t0
    print(json.dumps(res, default=str))


if __name__ == "__main__":
    main()
