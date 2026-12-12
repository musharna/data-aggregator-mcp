"""Adapter: the Python competitors, run with the benchmark venv (.work/venv).

    .work/venv/bin/python benchmarks/competitors/run_py.py <tool> '<json spec>'

<tool> is ``paper-search-mcp`` or ``datahugger-ng``. Each is called through its public
API: paper-search-mcp's MCP tool functions (FastMCP returns the undecorated coroutine),
datahugger-ng's ``resolve`` / ``crawl_file`` / ``download_with_validation``. Prints one
JSON result (see tasks.py); only the tool call is timed.
"""

from __future__ import annotations

import asyncio
import json
import sys
import time
from pathlib import Path

if not getattr(sys.modules.get("sitecustomize"), "BENCH_GUARD", False):
    sys.exit("run_py: the network guard is not loaded (PYTHONPATH must hold netguard/)")

NO_TOOL = {
    "paper-search-mcp": {
        "zenodo-manifest": "no call lists a record's files; download_zenodo fetches a PDF only",
        "fetch-verified": "download_zenodo fetches a record's PDF only, not data files",
        "fetch-tampered": "download_zenodo fetches a record's PDF only, not data files",
        "csv-preview": "no tabular preview",
        "kaggle-search-20": "Kaggle is not among its sources",
        "kaggle-search-25": "Kaggle is not among its sources",
        "license-kaggle-records": "no licence check",
        "license-text": "no licence check",
    },
    "datahugger-ng": {
        "csv-preview": "no tabular preview",
        "kaggle-search-20": "no search (it resolves a known dataset URL)",
        "kaggle-search-25": "no search (it resolves a known dataset URL)",
        "zenodo-dataset-search": "no search (it resolves a known dataset URL)",
        "license-kaggle-records": "no licence check",
        "license-text": "no licence check",
    },
}


def _datahugger(task: str, inp: dict, workdir: str):
    import datahugger

    url = f"https://zenodo.org/records/{inp['record_id']}"  # the form its README uses
    if task == "zenodo-manifest":
        files = []
        for e in datahugger.resolve(url).crawl_file():
            md5 = next((v for algo, v in e.checksum if algo.lower() == "md5"), None)
            files.append({"name": e.filename, "size": e.size, "md5": md5})
        return {"files": files}
    if task in ("fetch-verified", "fetch-tampered"):
        dest = Path(workdir) / "datahugger"
        datahugger.resolve(url).download_with_validation(str(dest))
        return {"files": [{"name": p.name, "path": str(p)} for p in dest.rglob("*") if p.is_file()]}
    raise KeyError(task)


def _paper_search(task: str, inp: dict, workdir: str):
    from paper_search_mcp import server

    if task == "zenodo-dataset-search":
        r = asyncio.run(
            server.search_papers(
                inp["query"], max_results_per_source=inp["limit"], sources="zenodo"
            )
        )
        if r.get("errors") and not r.get("papers"):
            raise RuntimeError(f"search errors: {r['errors']}")
        return {
            "records": [
                {
                    "id": p.get("paper_id"),
                    "title": p.get("title"),
                    "url": p.get("url"),
                    "doi": p.get("doi"),
                }
                for p in r.get("papers", [])
            ],
            "errors": r.get("errors"),
        }
    raise KeyError(task)


def main() -> None:
    tool, spec = sys.argv[1], json.loads(sys.argv[2])
    task = spec["task"]
    if why := NO_TOOL[tool].get(task):
        print(json.dumps({"status": "no-tool", "why": why}))
        return
    fn = {"datahugger-ng": _datahugger, "paper-search-mcp": _paper_search}[tool]
    # Imports happen before the clock starts, as in the other adapters.
    __import__({"datahugger-ng": "datahugger", "paper-search-mcp": "paper_search_mcp.server"}[tool])
    t0 = time.perf_counter()
    try:
        out = fn(task, spec["inputs"], spec["workdir"])
        res = {"status": "ran", "ok": True, "output": out, "error": None}
    except Exception as exc:
        files = []
        dest = Path(spec["workdir"]) / "datahugger"
        if dest.exists():  # what a failed download left on disk is part of the answer
            files = [{"name": p.name, "path": str(p)} for p in dest.rglob("*") if p.is_file()]
        res = {
            "status": "ran",
            "ok": False,
            "output": {"files": files},
            "error": f"{type(exc).__name__}: {exc}",
        }
    res["elapsed_s"] = time.perf_counter() - t0
    print(json.dumps(res, default=str))


if __name__ == "__main__":
    main()
