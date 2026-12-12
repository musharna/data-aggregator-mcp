"""Control adapter: a plain downloader that never checks a checksum.

It shows the download tasks can fail: it must pass fetch-verified (the bytes are right)
and fail fetch-tampered (it hands back the changed file as a success). If it ever passes
fetch-tampered, the task or the fake upstream is broken, not the tools. Stdlib only;
run with the benchmark venv like the other Python adapters.
"""

from __future__ import annotations

import json
import sys
import time
import urllib.request
from pathlib import Path

if not getattr(sys.modules.get("sitecustomize"), "BENCH_GUARD", False):
    sys.exit("run_control: the network guard is not loaded (PYTHONPATH must hold netguard/)")


def _get(url: str) -> bytes:
    with urllib.request.urlopen(url, timeout=30) as resp:  # nosec B310 - https URL from the fake upstream's record, read through its proxy
        return resp.read()


def main() -> None:
    spec = json.loads(sys.argv[1])
    if not spec["task"].startswith("fetch-"):
        print(json.dumps({"status": "no-tool", "why": "control for the download tasks only"}))
        return
    t0 = time.perf_counter()
    rid = spec["inputs"]["record_id"]
    rec = json.loads(_get(f"https://zenodo.org/api/records/{rid}"))
    dest = Path(spec["workdir"]) / "control"
    dest.mkdir(parents=True, exist_ok=True)
    files = []
    for f in rec["files"]:
        path = dest / f["key"]
        path.write_bytes(_get(f["links"]["self"]))
        files.append({"name": f["key"], "path": str(path)})
    print(
        json.dumps(
            {
                "status": "ran",
                "ok": True,
                "output": {"files": files},
                "error": None,
                "elapsed_s": time.perf_counter() - t0,
            }
        )
    )


if __name__ == "__main__":
    main()
