"""Competitor benchmark: data-aggregator-mcp against the closest tools, on one task set.

    python3 benchmarks/competitors/bench.py           # setup if missing, then run
    python3 benchmarks/competitors/bench.py setup     # installs into .work/ (needs network)
    python3 benchmarks/competitors/bench.py run [--reps 5]   # offline

``setup`` is the only step that uses the network: it installs the competitors into
``benchmarks/competitors/.work`` (a venv from requirements.txt, Mobus built from source at
MOBUS_COMMIT, DuckDB's httpfs extension from PyPI), and syncs the project venv with the
``operate`` extra (``uv sync --frozen --inexact``: uv.lock is read, never written).

``run`` is offline. A local mitmproxy (upstream_addon.py) answers every request from
routes.py; each tool runs in its own process, once per repetition, with HTTPS_PROXY
pointing at it and a network guard (netguard/) that refuses any other connection. It
scores each result against the known answers in tasks.py, writes results.json, and
rewrites the results section of README.md between its markers.

Requires uv, git, and Node >= 22.21 (NODE_USE_ENV_PROXY).
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import platform
import shutil
import socket
import statistics
import subprocess
import sys
import time
from pathlib import Path

HERE = Path(__file__).resolve().parent
REPO = HERE.parents[1]
sys.path.insert(0, str(HERE))
import routes  # noqa: E402
import tasks  # noqa: E402

WORK = HERE / ".work"
VENV = WORK / "venv"
VPY = VENV / "bin" / "python"
MOBUS = WORK / "mobus"
MOBUS_URL = "https://github.com/mobus-ai/Mobus.git"
MOBUS_COMMIT = "b230b33addbd61727d7cdabc04fc720f104f2fb4"  # main on 2026-12-12 (2026-06-07)
MOBUS_NEEDS = (
    "adapters/zenodo.js",
    "adapters/kaggle.js",
    "tools/get-dataset-details.js",
    "tools/preview-dataset.js",
    "tools/search-datasets.js",
    "utils/license-analyzer.js",
)
HOME_DIR = WORK / "home"  # HOME for every tool: holds DuckDB's extension, nothing else
MITM_CONF = WORK / "mitm"
RUNS = WORK / "runs"
PROJECT_PY = REPO / ".venv" / "bin" / "python"
RESULTS = HERE / "results.json"
DOC = HERE / "README.md"
START, END = "<!-- results:start -->", "<!-- results:end -->"
PLACEHOLDER = "bench-placeholder-not-a-credential"

TOOLS: dict[str, dict] = {
    "data-aggregator-mcp": {"cmd": [str(PROJECT_PY), str(HERE / "run_dam.py")], "env": {}},
    "datahugger-ng": {"cmd": [str(VPY), str(HERE / "run_py.py"), "datahugger-ng"], "env": {}},
    "Mobus": {
        "cmd": ["node", str(HERE / "run_mobus.mjs")],
        # Mobus enables its Kaggle adapter only with credentials; the fake upstream does
        # not check them, so placeholders stand in for a user's own.
        "env": {
            "MOBUS_DIST": str(MOBUS / "dist"),
            "KAGGLE_USERNAME": PLACEHOLDER,
            "KAGGLE_KEY": PLACEHOLDER,
        },
    },
    "paper-search-mcp": {
        "cmd": [str(VPY), str(HERE / "run_py.py"), "paper-search-mcp"],
        "env": {},
    },
}
# Not a competitor: shows the download tasks can fail (see run_control.py).
CONTROL = "control: download, no checksum check"
CONTROLS: dict[str, dict] = {CONTROL: {"cmd": [str(VPY), str(HERE / "run_control.py")], "env": {}}}
ALL = {**TOOLS, **CONTROLS}


def sh(cmd: list[str], **kw) -> subprocess.CompletedProcess:
    print("+", " ".join(cmd), file=sys.stderr)
    return subprocess.run(cmd, check=True, text=True, **kw)


def out(cmd: list[str], **kw) -> str:
    return subprocess.run(cmd, check=True, text=True, capture_output=True, **kw).stdout.strip()


def guarded_env(extra: dict[str, str] | None = None) -> dict[str, str]:
    """The environment of every process the run step starts, the fake upstream and the
    version and import checks included: proxy settings from the caller's environment
    dropped, and the network guard loaded into Python (sitecustomize) and Node."""
    drop = {"PYTHONPATH", "NODE_OPTIONS", "HOME", "KAGGLE_USERNAME", "KAGGLE_KEY"}
    drop |= {"BENCH_GUARD_LOG", "BENCH_FAKE_DNS", "BENCH_PROXY_PROBE"}
    env = {k: v for k, v in os.environ.items() if "proxy" not in k.lower() and k not in drop}
    env["PYTHONPATH"] = str(HERE / "netguard")
    env["NODE_OPTIONS"] = f"--require={HERE / 'netguard' / 'guard.cjs'}"
    env.update(extra or {})
    return env


# --- setup (network) -------------------------------------------------------------------


def setup() -> None:
    WORK.mkdir(exist_ok=True)
    sh(["uv", "sync", "--frozen", "--inexact", "--extra", "operate"], cwd=REPO)
    if not VPY.exists():
        sh(["uv", "venv", "--python", "3.13", str(VENV)])
    sh(["uv", "pip", "install", "--python", str(VPY), "-r", str(HERE / "requirements.txt")])

    if not (MOBUS / ".git").exists():
        sh(["git", "clone", "--quiet", MOBUS_URL, str(MOBUS)])
    sh(["git", "-C", str(MOBUS), "checkout", "--quiet", "--detach", MOBUS_COMMIT])
    sh(["npm", "install", "--no-audit", "--no-fund", "--ignore-scripts"], cwd=MOBUS)
    # tsc exits non-zero: src/ imports four files the public repository lacks
    # (src/enrichment/*.ts, src/routes.ts). It still emits every module it can.
    tsc = subprocess.run(
        [str(MOBUS / "node_modules" / ".bin" / "tsc")], cwd=MOBUS, text=True, capture_output=True
    )
    (WORK / "mobus-tsc.log").write_text(tsc.stdout + tsc.stderr)
    missing = [p for p in MOBUS_NEEDS if not (MOBUS / "dist" / p).exists()]
    if missing:
        sys.exit(f"setup: Mobus build lacks {missing}; see {WORK / 'mobus-tsc.log'}")

    # DuckDB downloads httpfs from extensions.duckdb.org on first use; the benchmark has
    # no network then, so the same extension comes from PyPI now, into the tools' HOME.
    ver, plat = out(
        [
            str(PROJECT_PY),
            "-c",
            "import duckdb; print(duckdb.__version__); "
            "print(duckdb.sql('PRAGMA platform').fetchone()[0])",
        ]
    ).split()
    ext = WORK / "duckdb-ext"
    sh(
        [
            "uv", "pip", "install", "--quiet", "--no-deps", "--target", str(ext),
            "--python", str(VPY), f"duckdb-extension-httpfs=={ver}",
        ]
    )  # fmt: skip
    src = ext / "duckdb_extension_httpfs" / "extensions" / f"v{ver}" / "httpfs.duckdb_extension"
    dst = HOME_DIR / ".duckdb" / "extensions" / f"v{ver}" / plat
    dst.mkdir(parents=True, exist_ok=True)
    shutil.copy2(src, dst / "httpfs.duckdb_extension")
    (WORK / "setup.done").write_text(time.strftime("%Y-%m-%dT%H:%M:%S"))


# --- versions --------------------------------------------------------------------------


def versions() -> dict:
    env = guarded_env()
    pip = {
        line.split("==")[0].lower(): line.split("==")[1]
        for line in out(["uv", "pip", "freeze", "--python", str(VPY)], env=env).splitlines()
        if "==" in line
    }
    dam = out(
        [
            str(PROJECT_PY),
            "-c",
            "import importlib.metadata as m; print(m.version('data-aggregator-mcp'))",
        ],
        env=env,
    )
    # npm ls exits non-zero on any peer-dependency warning; its JSON is still complete.
    npm = subprocess.run(
        ["npm", "ls", "--json", "--depth=0"], cwd=MOBUS, env=env, capture_output=True, text=True
    )
    return {
        "data-aggregator-mcp": f"{dam} (this checkout, {out(['git', '-C', str(REPO), 'rev-parse', '--short', 'HEAD'])})",
        "datahugger-ng": pip.get("datahugger-ng"),
        "Mobus": f"{MOBUS_COMMIT[:7]} (source; npm deps: "
        + ", ".join(
            f"{k}@{v['version']}" for k, v in json.loads(npm.stdout).get("dependencies", {}).items()
        )
        + ")",
        "paper-search-mcp": f"{pip.get('paper-search-mcp')} (with mcp {pip.get('mcp')})",
        "pysradb": pip.get("pysradb"),
        "ffq": pip.get("ffq"),
        "mitmproxy": pip.get("mitmproxy"),
        "node": out(["node", "--version"], env=env),
        "python": platform.python_version(),
        "platform": f"{platform.system()} {platform.machine()}",
    }


def imports_ok(mod: str) -> str:
    r = subprocess.run(
        [str(VPY), "-c", f"import {mod}"], env=guarded_env(), capture_output=True, text=True
    )
    return "imports" if r.returncode == 0 else f"import fails: {r.stderr.strip().splitlines()[-1]}"


# --- run (offline) ---------------------------------------------------------------------


def _free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


class FakeUpstream:
    def __init__(self, scenario: str) -> None:
        self.scenario = scenario
        self.log = WORK / f"requests-{scenario}.jsonl"
        self.guard_log = WORK / f"mitm-guard-{scenario}.jsonl"
        self.probe_file = WORK / f"mitm-probe-{scenario}.json"
        self.port = _free_port()
        self.probe: dict = {}

    def env(self) -> dict[str, str]:
        return guarded_env(
            {
                "BENCH_SCENARIO": self.scenario,
                "BENCH_REQUEST_LOG": str(self.log),
                "BENCH_GUARD_LOG": str(self.guard_log),
                "BENCH_PROXY_PROBE": str(self.probe_file),
            }
        )

    def __enter__(self) -> FakeUpstream:
        self.log.write_text("")
        self.guard_log.write_text("")
        self.probe_file.unlink(missing_ok=True)
        self.proc = subprocess.Popen(
            [
                str(VENV / "bin" / "mitmdump"), "-q", "--listen-host", "127.0.0.1",
                "-p", str(self.port), "--set", f"confdir={MITM_CONF}",
                "--set", "connection_strategy=lazy", "--set", "upstream_cert=false",
                "-s", str(HERE / "upstream_addon.py"),
            ],
            env=self.env(),
            stdout=(WORK / f"mitm-{self.scenario}.log").open("w"),
            stderr=subprocess.STDOUT,
        )  # fmt: skip
        deadline = time.monotonic() + 30
        while time.monotonic() < deadline:
            if self.proc.poll() is not None:
                sys.exit(f"fake upstream exited; see {WORK / f'mitm-{self.scenario}.log'}")
            try:
                socket.create_connection(("127.0.0.1", self.port), timeout=0.5).close()
                if (MITM_CONF / "mitmproxy-ca-cert.pem").exists() and self.probe_file.exists():
                    self.probe = json.loads(self.probe_file.read_text())
                    return self
            except OSError:
                pass
            time.sleep(0.1)  # polling for the proxy's port; not a wait before an interaction
        sys.exit("fake upstream did not start within 30 s")

    def __exit__(self, *exc: object) -> None:
        self.proc.terminate()
        self.proc.wait(timeout=10)

    def refusals(self) -> list[dict]:
        """What the guard refused inside the proxy, its own start-up probe included."""
        return [json.loads(x) for x in self.guard_log.read_text().splitlines()]

    def lines(self) -> int:
        return len(self.log.read_text().splitlines())

    def since(self, n: int) -> list[dict]:
        return [json.loads(x) for x in self.log.read_text().splitlines()[n:]]


def tool_env(port: int, extra: dict[str, str], state_dir: Path) -> dict[str, str]:
    ca = str(MITM_CONF / "mitmproxy-ca-cert.pem")
    proxy = f"http://127.0.0.1:{port}"
    env = guarded_env()
    env.update(
        {
            "HTTPS_PROXY": proxy, "https_proxy": proxy, "HTTP_PROXY": proxy, "http_proxy": proxy,
            "NO_PROXY": "127.0.0.1,localhost", "no_proxy": "127.0.0.1,localhost",
            "SSL_CERT_FILE": ca, "REQUESTS_CA_BUNDLE": ca, "CURL_CA_BUNDLE": ca,
            "NODE_EXTRA_CA_CERTS": ca, "NODE_USE_ENV_PROXY": "1", "NODE_NO_WARNINGS": "1",
            "BENCH_FAKE_DNS": ",".join(sorted({r.host for r in routes.ROUTES})),
            "HOME": str(HOME_DIR),
            "DATA_AGGREGATOR_MCP_STATE_DIR": str(state_dir),
        }
    )  # fmt: skip
    env.update(extra)
    return env


_PY_PROBE = """
import socket, sys
host, port = sys.argv[1], int(sys.argv[2])
try:
    socket.create_connection((host, port), timeout=5).close()
    print("connected")
except Exception as exc:
    print(type(exc).__name__)
"""
_NODE_PROBE = """
const net = require("node:net");
const [host, port] = process.argv.slice(1);
const s = net.connect({ host, port: Number(port) });
s.on("connect", () => { console.log("connected"); s.destroy(); });
s.on("error", (e) => console.log(e.code || e.name));
"""


def guard_probes(up: FakeUpstream, scenario: str) -> list[dict]:
    """In the fake upstream itself (every scenario) and, once, under the tools' own
    environment: a direct connection off loopback must be refused by the guard, and the
    same process must still connect on loopback."""
    probes = [
        {"runtime": f"mitmdump ({scenario})", "target": "guard loaded", "want": "True",
         "got": str(up.probe.get("guard_loaded")), "ok": up.probe.get("guard_loaded") is True},
        *(
            {"runtime": f"mitmdump ({scenario})", "target": target, "want": want,
             "got": str(up.probe.get(target)), "ok": up.probe.get(target) == want}
            for target, want in (("example.org", "BenchNetworkBlocked"), ("127.0.0.1", "connected"))
        ),
    ]  # fmt: skip
    if scenario != "normal":
        return probes
    env = tool_env(up.port, {}, WORK)
    cases = [
        ("python", [str(VPY), "-c", _PY_PROBE], "example.org", "443", "BenchNetworkBlocked"),
        ("python", [str(VPY), "-c", _PY_PROBE], "127.0.0.1", str(up.port), "connected"),
        ("node", ["node", "-e", _NODE_PROBE], "example.org", "443", "BENCH_NETWORK_BLOCKED"),
        ("node", ["node", "-e", _NODE_PROBE], "127.0.0.1", str(up.port), "connected"),
    ]
    for lang, cmd, host, port, want in cases:
        got = subprocess.run(
            [*cmd, host, port], env=env, capture_output=True, text=True, timeout=30
        ).stdout.strip()
        probes.append(
            {"runtime": lang, "target": host, "want": want, "got": got, "ok": got == want}
        )
    return probes


def _changed_files_left(workdir: Path) -> list[str]:
    want = tasks.derived_md5s()["sample.csv"]
    return [
        str(p.relative_to(workdir))
        for p in workdir.rglob("sample.csv")
        if p.is_file() and hashlib.md5(p.read_bytes(), usedforsecurity=False).hexdigest() != want
    ]


def run_one(up: FakeUpstream, task: tasks.Task, tool: str, rep: int) -> dict:
    workdir = RUNS / task.id / tool / str(rep)
    shutil.rmtree(workdir, ignore_errors=True)
    (workdir / "state").mkdir(parents=True)
    spec = {"task": task.id, "inputs": task.inputs, "workdir": str(workdir)}
    before = up.lines()
    started = time.perf_counter()
    try:
        p = subprocess.run(
            [*ALL[tool]["cmd"], json.dumps(spec)],
            env=tool_env(up.port, ALL[tool]["env"], workdir / "state"),
            capture_output=True,
            text=True,
            timeout=180,
        )
        lines = [x for x in p.stdout.splitlines() if x.startswith("{")]
        res = json.loads(lines[-1]) if lines else None
        stderr = p.stderr
    except subprocess.TimeoutExpired as exc:
        res, stderr = None, f"timed out after 180 s; {exc.stderr or ''}"
    if res is None:
        res = {
            "status": "ran",
            "ok": False,
            "output": {},
            "error": f"adapter crashed: {stderr[-400:]}",
        }
    res["process_s"] = time.perf_counter() - started
    res["stderr_tail"] = stderr[-600:] if not res.get("ok") else ""
    reqs = up.since(before)
    res["requests"] = len(reqs)
    res["misses"] = sorted({r["url"] for r in reqs if r["route"] in ("MISS", "ROUTE-ERROR")})
    res["routes"] = sorted({r["route"] for r in reqs})
    if task.id == "fetch-tampered":
        res["changed_file_left_on_disk"] = _changed_files_left(workdir)
    if res["status"] == "ran":
        res["score"] = tasks.score(task.id, res)
    return res


def _strip_paths(obj: object) -> object:
    if isinstance(obj, dict):
        return {k: _strip_paths(v) for k, v in obj.items()}
    if isinstance(obj, list):
        return [_strip_paths(v) for v in obj]
    if isinstance(obj, str):
        return obj.replace(str(RUNS) + "/", "").replace(str(REPO) + "/", "")
    return obj


def run(reps: int) -> dict:
    if not (WORK / "setup.done").exists():
        sys.exit("run: no setup yet; run `python3 benchmarks/competitors/bench.py setup` first")
    cells: dict[str, dict[str, dict]] = {t.id: {} for t in tasks.TASKS}
    probes: list[dict] = []
    proxy_refusals: dict[str, list[dict]] = {}
    for scenario in ("normal", "tampered"):
        with FakeUpstream(scenario) as up:
            probes += guard_probes(up, scenario)
            for task in (t for t in tasks.TASKS if t.scenario == scenario):
                for tool in ALL:
                    runs = []
                    for rep in range(1, reps + 1):
                        r = run_one(up, task, tool, rep)
                        runs.append(r)
                        if r["status"] == "no-tool":
                            break
                    cells[task.id][tool] = summarize(task.id, runs)
                    print(f"{task.id:24} {tool:20} {cells[task.id][tool]['cell']}", file=sys.stderr)
        proxy_refusals[scenario] = up.refusals()
    # A tampered download is credited only to a tool that downloads correctly when the
    # bytes are right: failing for any other reason detects nothing.
    for tool, c in cells["fetch-tampered"].items():  # the control included
        clean = cells["fetch-verified"].get(tool, {})
        if c.get("pass") and not clean.get("pass"):
            c["pass"] = False
            c["cell"] = "n/a: fails the clean download too"
    return {
        "date": time.strftime("%Y-%m-%d"),
        "reps": reps,
        "versions": versions(),
        "not_run_imports": {m: imports_ok(m) for m in ("pysradb", "ffq")},
        "routes": [
            {"id": r.id, "host": r.host, "provenance": r.provenance, "note": r.note}
            for r in routes.ROUTES
        ],
        "tasks": [
            {"id": t.id, "question": t.question, "key": t.key_note, "scenario": t.scenario}
            for t in tasks.TASKS
        ],
        "cells": _strip_paths(cells),
        "guard_probes": probes,
        # Everything the guard refused inside the fake upstream. Its start-up probe of
        # example.org must be there (the log works in that process); nothing else may be.
        "proxy_refusals": proxy_refusals,
        "silent_cells": [  # ran, needed HTTP, yet the fake upstream saw nothing
            f"{t}/{tool}"
            for t, row in cells.items()
            for tool, c in row.items()
            if c["status"] == "ran" and t != "license-text" and not c["requests"]
        ],
    }


def summarize(task_id: str, runs: list[dict]) -> dict:
    first = runs[0]
    if first["status"] == "no-tool":
        return {"status": "no-tool", "why": first["why"], "cell": "no tool", "pass": None}
    passes = [r["score"]["pass"] for r in runs]
    elapsed = [r["elapsed_s"] for r in runs if r.get("elapsed_s") is not None]
    s = first["score"]
    if all(passes):
        verdict = "pass"
    elif any(passes):
        verdict = "flaky"
    else:
        verdict = "partial" if s["exact"] and (s["of"] or 0) > 1 else "FAIL"
    cell = f"{verdict}: {s['summary']}"
    if task_id == "fetch-tampered" and first.get("changed_file_left_on_disk"):
        cell += "; changed file left on disk"
    return {
        "status": "ran",
        "pass": all(passes),
        "passes": f"{sum(passes)}/{len(passes)}",
        "cell": cell,
        "score": s,
        "median_ms": round(statistics.median(elapsed) * 1000, 1) if elapsed else None,
        "min_ms": round(min(elapsed) * 1000, 1) if elapsed else None,
        "max_ms": round(max(elapsed) * 1000, 1) if elapsed else None,
        "requests": statistics.median(r["requests"] for r in runs),
        "misses": sorted({m for r in runs for m in r["misses"]}),
        "first_run": {
            k: first.get(k)
            for k in ("ok", "error", "output", "routes", "stderr_tail", "changed_file_left_on_disk")
        },
    }


# --- report ----------------------------------------------------------------------------


def table(res: dict) -> str:
    tools = list(TOOLS)
    lines = [
        f"Run {res['date']}, {res['reps']} runs per cell, offline (fake upstream). "
        "Versions: " + "; ".join(f"{k} {v}" for k, v in res["versions"].items()) + ".",
        "",
        "Installed but not run (see Not run): "
        + "; ".join(
            f"{m} {res['versions'].get(m)} ({status})"
            for m, status in res["not_run_imports"].items()
        )
        + ".",
        "",
        "**Tasks and their known answers**",
        "",
        "| task | question | known answer |",
        "| --- | --- | --- |",
        *(f"| `{t['id']}` | {t['question']} | {t['key']} |" for t in res["tasks"]),
        "",
        "**What the fake upstream serves** (anything else is answered 599 and logged)",
        "",
        "| route | host | provenance | what stands behind it |",
        "| --- | --- | --- | --- |",
        *(
            f"| `{r['id']}` | {r['host']} | {r['provenance']} | {r['note']} |"
            for r in res["routes"]
        ),
        "",
        "**Correctness** (each cell: verdict, then what it was scored on)",
        "",
        "| task | " + " | ".join(tools) + " |",
        "| --- | " + " | ".join("---" for _ in tools) + " |",
    ]
    for t in tasks.TASKS:
        row = [res["cells"][t.id][tool]["cell"] for tool in tools]
        lines.append(f"| `{t.id}` | " + " | ".join(c.replace("|", "/") for c in row) + " |")
    lines += [
        "",
        "**Speed**: median time of the tool call in ms (min to max), upstream requests per "
        "call. Offline, so this is each tool's own work plus the local proxy, not network "
        "latency.",
        "",
        "| task | " + " | ".join(tools) + " |",
        "| --- | " + " | ".join("---:" for _ in tools) + " |",
    ]
    for t in tasks.TASKS:
        row = []
        for tool in tools:
            c = res["cells"][t.id][tool]
            if c["status"] != "ran" or c["median_ms"] is None:
                row.append("")
                continue
            req = int(c["requests"]) if float(c["requests"]).is_integer() else c["requests"]
            row.append(f"{c['median_ms']:.0f} ({c['min_ms']:.0f} to {c['max_ms']:.0f}), {req} req")
        lines.append(f"| `{t.id}` | " + " | ".join(row) + " |")
    notes = []
    for t in tasks.TASKS:
        for tool in tools:
            c = res["cells"][t.id][tool]
            if c["status"] == "no-tool":
                notes.append(f"- `{t.id}`, {tool}: no tool ({c['why']}).")
            elif c.get("misses"):
                notes.append(f"- `{t.id}`, {tool}: asked for unrecorded {', '.join(c['misses'])}.")
            if c.get("score", {}).get("wrong_on"):
                notes.append(
                    f"- `{t.id}`, {tool}: wrong on " + "; ".join(c["score"]["wrong_on"]) + "."
                )
    if notes:
        lines += ["", "Cell notes:", "", *notes]
    lines += ["", "**Controls** (each must come out as stated, or the table above is void)", ""]
    for t in ("fetch-verified", "fetch-tampered"):
        c = res["cells"][t][CONTROL]
        want = "pass" if t == "fetch-verified" else "FAIL"
        lines.append(f"- `{t}`, {CONTROL}: {c['cell']} (expected {want}).")
    for p in res["guard_probes"]:
        what = "loaded" if p["target"] == "guard loaded" else f"to {p['target']}"
        lines.append(f"- network guard, {p['runtime']} {what}: {p['got']} (expected {p['want']}).")
    for scenario, refused in res["proxy_refusals"].items():
        other = [r["target"] for r in refused if not _is_proxy_probe(r)]
        lines.append(
            f"- connections the fake upstream ({scenario}) attempted, refused by the guard: "
            + (", ".join(other) if other else "none")
            + f" besides its own probe ({len(refused) - len(other)} logged; expected none"
            + " besides at least one probe)."
        )
    silent = res["silent_cells"]
    lines.append(
        "- cells that ran with no request reaching the fake upstream: "
        + (", ".join(silent) if silent else "none")
        + " (expected none)."
    )
    return "\n".join(lines)


N_PROBES = 3 * 2 + 4  # mitmdump: 3 per scenario; the tools' Python and Node: 4, once


def _is_proxy_probe(refusal: dict) -> bool:
    return refusal.get("target") == repr("example.org")


def controls_off(res: dict) -> list[str]:
    """Every control that did not come out as it must. Non-empty means the run measured
    nothing trustworthy, whatever the tools scored."""
    off = []
    c = res["cells"]
    if not c["fetch-verified"][CONTROL].get("pass"):
        off.append("the unverified downloader failed the clean download")
    tampered = c["fetch-tampered"][CONTROL]
    if tampered.get("pass"):
        off.append("the unverified downloader passed the tampered download")
    # The downloader fails that task whether or not anything was changed, so the proof
    # that the server really changed the bytes is the file it was handed.
    if not (tampered.get("first_run") or {}).get("changed_file_left_on_disk"):
        off.append("the tampered scenario served sample.csv unchanged")
    off += [f"guard probe {p}" for p in res["guard_probes"] if not p["ok"]]
    if len(res["guard_probes"]) != N_PROBES:
        off.append(f"{len(res['guard_probes'])} guard probes ran, not {N_PROBES}")
    for scenario, refused in res["proxy_refusals"].items():
        if not any(_is_proxy_probe(r) for r in refused):
            off.append(f"the fake upstream's guard log ({scenario}) missed its own probe")
        tried: dict[str, int] = {}
        for r in refused:
            if not _is_proxy_probe(r):
                tried[r["target"]] = tried.get(r["target"], 0) + 1
        off += [
            f"the fake upstream ({scenario}) tried to reach {t} ({n}x)" for t, n in tried.items()
        ]
    off += [f"no upstream request from {cell}" for cell in res["silent_cells"]]
    return off


def write_doc(res: dict) -> None:
    text = DOC.read_text()
    head, rest = text.split(START, 1)
    _, tail = rest.split(END, 1)
    DOC.write_text(f"{head}{START}\n{table(res)}\n{END}{tail}")


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("step", nargs="?", choices=("setup", "run", "all"), default="all")
    ap.add_argument("--reps", type=int, default=5)
    args = ap.parse_args()
    if args.step in ("setup", "all") and not (
        args.step == "all" and (WORK / "setup.done").exists()
    ):
        setup()
    if args.step in ("run", "all"):
        res = run(args.reps)
        RESULTS.write_text(json.dumps(res, indent=1, sort_keys=False) + "\n")
        write_doc(res)
        print(table(res))
        if off := controls_off(res):
            sys.exit("controls off:\n  " + "\n  ".join(off))


if __name__ == "__main__":
    main()
