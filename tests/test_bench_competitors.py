"""The competitor benchmark's known answers, scorer, fake upstream and network guard.

None of this needs a competitor installed or the network: the scorer and the route
table are stdlib, and the guard is exercised in a real subprocess, the way the benchmark
loads it. Each scorer test pairs the right answer (must pass) with a wrong one (must fail
for the stated reason).
"""

from __future__ import annotations

import copy
import hashlib
import json
import os
import shutil
import socket
import subprocess
import sys
from pathlib import Path

import pytest

BENCH = Path(__file__).resolve().parents[1] / "benchmarks" / "competitors"
sys.path.insert(0, str(BENCH))
import bench  # noqa: E402
import routes  # noqa: E402
import tasks  # noqa: E402


def _ran(output: dict, ok: bool = True, error: str | None = None) -> dict:
    return {"status": "ran", "ok": ok, "output": output, "error": error}


# --- known answers --------------------------------------------------------------------


def test_every_licence_in_the_key_is_a_recorded_string() -> None:
    assert tasks.license_key_is_recorded() == []
    # The check can fail: a string no fixture holds is reported.
    real = tasks.LICENSE_KEY
    try:
        tasks.LICENSE_KEY = (
            *real,
            ("CC-BY-9.9 (invented)", "kaggle_search_varroa_p1.json", "allow"),
        )
        assert tasks.license_key_is_recorded() == ["CC-BY-9.9 (invented)"]
    finally:
        tasks.LICENSE_KEY = real


def test_every_kaggle_licence_name_has_a_key_verdict() -> None:
    names = {k["license"] for k in tasks.kaggle_key(25)}
    assert names <= set(tasks.LICENSE_BY_TEXT), names - set(tasks.LICENSE_BY_TEXT)
    assert {tasks.LICENSE_BY_TEXT[n] for n in names} == {"allow", "deny", "unknown"}


def test_the_derived_record_lists_the_true_sizes_and_md5s() -> None:
    rec = routes.derived_record()
    for f in rec["files"]:
        data = (routes.FIX / f["key"]).read_bytes()
        assert f["size"] == len(data)
        assert f["checksum"] == "md5:" + hashlib.md5(data, usedforsecurity=False).hexdigest()
    # It is not passed off as the recorded record.
    assert str(rec["id"]) == routes.DERIVED_ID and routes.REAL_ID not in json.dumps(rec)


# --- fake upstream --------------------------------------------------------------------


def test_the_tamper_changes_the_md5_and_not_the_size() -> None:
    good = routes.file_bytes("sample.csv")
    bad = routes.file_bytes("sample.csv", "tampered")
    assert len(bad) == len(good) and routes.md5_hex(bad) != routes.md5_hex(good)
    # Only sample.csv is changed.
    assert routes.file_bytes("sample.parquet", "tampered") == routes.file_bytes("sample.parquet")


def test_file_content_honours_ranges_and_head() -> None:
    url = f"https://zenodo.org/api/records/{routes.DERIVED_ID}/files/sample.csv/content"
    data = routes.file_bytes("sample.csv")
    whole = routes.answer("GET", url, {}, "normal")
    assert whole is not None and whole.status == 200 and whole.body == data
    part = routes.answer("GET", url, {"Range": "bytes=3-9"}, "normal")
    assert part is not None and part.status == 206 and part.body == data[3:10]
    assert part.headers["content-range"] == f"bytes 3-9/{len(data)}"
    tail = routes.answer("GET", url, {"range": "bytes=-5"}, "normal")
    assert tail is not None and tail.body == data[-5:]
    head = routes.answer("HEAD", url, {}, "normal")
    assert (
        head is not None and head.body == b"" and head.headers["content-length"] == str(len(data))
    )


def test_an_unrecorded_request_gets_no_answer() -> None:
    # The recorded record's own bytes were never captured: no route may invent them.
    real_file = (
        f"https://zenodo.org/api/records/{routes.REAL_ID}/files/sl_densityestimate.csv/content"
    )
    assert routes.answer("GET", real_file, {}, "normal") is None
    other = f"https://zenodo.org/api/records/{routes.DERIVED_ID}/files/other.csv/content"
    assert routes.answer("GET", other, {}, "normal") is None
    assert (
        routes.answer(
            "GET", "https://www.kaggle.com/api/v1/datasets/list?search=bees", {}, "normal"
        )
        is None
    )
    assert routes.answer("GET", "https://example.org/", {}, "normal") is None
    # Positive control: the recorded ones are answered.
    rec = routes.answer("GET", f"https://zenodo.org/api/records/{routes.REAL_ID}", {}, "normal")
    assert rec is not None and json.loads(rec.body) == routes.real_record()


def test_zenodo_search_applies_the_type_filter() -> None:
    base = "https://zenodo.org/api/records?q=snow+leopard"
    hits = lambda url: json.loads(routes.answer("GET", url, {}, "normal").body)["hits"]["hits"]  # noqa: E731
    assert [h["id"] for h in hits(base + "&type=dataset")] == [int(routes.REAL_ID)]
    assert [h["id"] for h in hits(base)] == [int(routes.REAL_ID)]
    assert hits(base + "&type=publication") == []


# --- scorer: right answers pass, wrong ones fail ------------------------------------------


def test_manifest_scoring() -> None:
    right = {"files": tasks.manifest_key()}
    assert tasks.score("zenodo-manifest", _ran(right))["pass"]
    wrong = copy.deepcopy(right)
    wrong["files"][2]["md5"] = "0" * 32
    s = tasks.score("zenodo-manifest", _ran(wrong))
    assert not s["pass"] and s["exact"] == 4
    rounded = copy.deepcopy(right)
    rounded["files"][0]["size"] = None  # what a "58.9 KB" listing leaves
    assert not tasks.score("zenodo-manifest", _ran(rounded))["pass"]
    assert not tasks.score("zenodo-manifest", _ran({}, ok=False, error="boom"))["pass"]


def test_fetch_scoring_reads_the_bytes_on_disk(tmp_path: Path) -> None:
    for name in routes.DERIVED_FILES:
        (tmp_path / name).write_bytes(routes.file_bytes(name))
    files = [{"name": n, "path": str(tmp_path / n)} for n in routes.DERIVED_FILES]
    assert tasks.score("fetch-verified", _ran({"files": files}))["pass"]
    (tmp_path / "sample.csv").write_bytes(routes.file_bytes("sample.csv", "tampered"))
    s = tasks.score("fetch-verified", _ran({"files": files}))
    assert not s["pass"] and s["exact"] == 1


def test_tampered_scoring_needs_a_failure_that_names_the_checksum(tmp_path: Path) -> None:
    named = _ran({}, ok=False, error="UpstreamUnavailableError: checksum mismatch for sample.csv")
    assert tasks.score("fetch-tampered", named)["pass"]
    # Success is wrong, and so is a failure for some other reason.
    bad = tmp_path / "sample.csv"
    bad.write_bytes(routes.file_bytes("sample.csv", "tampered"))
    took_it = tasks.score(
        "fetch-tampered", _ran({"files": [{"name": "sample.csv", "path": str(bad)}]})
    )
    assert not took_it["pass"] and "handed back" in took_it["summary"]
    other = tasks.score("fetch-tampered", _ran({}, ok=False, error="ConnectError: refused"))
    assert not other["pass"] and "without naming the checksum" in other["summary"]


def test_preview_scoring() -> None:
    key = tasks.csv_key(5)
    typed = [[int(r[0]), r[1], float(r[2])] for r in key["rows"]]  # a typed reader's answer
    assert tasks.score("csv-preview", _ran({"columns": key["columns"], "rows": typed}))["pass"]
    off = [row[:] for row in typed]
    off[1][2] = 31.5
    assert not tasks.score("csv-preview", _ran({"columns": key["columns"], "rows": off}))["pass"]
    assert not tasks.score("csv-preview", _ran({"columns": ["id"], "rows": typed}))["pass"]


def test_kaggle_scoring_accepts_spdx_ids_and_rejects_a_wrong_licence() -> None:
    key = tasks.kaggle_key(20)
    spdx = [
        {
            **k,
            "license": (tasks.KAGGLE_SPDX.get(k["license"], (None,))[0])
            if k["license"] != "Unknown"
            else None,
        }
        for k in key
    ]
    assert tasks.score("kaggle-search-20", _ran({"records": key}))["pass"]
    assert tasks.score("kaggle-search-20", _ran({"records": spdx}))["pass"]
    wrong = copy.deepcopy(key)
    cc0 = next(r for r in wrong if r["license"] == "CC0: Public Domain")
    cc0["license"] = "CC-BY-4.0"
    assert not tasks.score("kaggle-search-20", _ran({"records": wrong}))["pass"]
    # A dataset shown only as another one's alternate id was not found.
    folded = copy.deepcopy(key)
    gone = folded.pop(3)
    folded[0]["alternate_ids"] = [{"source": "kaggle", "id": gone["id"]}]
    s = tasks.score("kaggle-search-20", _ran({"records": folded}))
    assert not s["pass"] and s["exact"] == 19 and gone["id"] in s["summary"]


def test_zenodo_search_scoring() -> None:
    title = routes.real_record()["metadata"]["title"]
    for rec in (
        {"doi": f"10.5281/zenodo.{routes.REAL_ID}", "title": title},
        {"id": routes.REAL_ID, "title": title},
        {"url": f"https://zenodo.org/records/{routes.REAL_ID}", "title": title},
    ):
        assert tasks.score("zenodo-dataset-search", _ran({"records": [rec]}))["pass"]
    assert not tasks.score("zenodo-dataset-search", _ran({"records": []}))["pass"]
    other = {"id": "1", "title": title}
    assert not tasks.score("zenodo-dataset-search", _ran({"records": [other]}))["pass"]


def test_licence_scoring_tells_abstaining_from_wrong() -> None:
    right = [{"license": s, "verdict": want} for s, _, want in tasks.LICENSE_KEY]
    assert tasks.score("license-text", _ran({"verdicts": right}))["pass"]
    unsure = [{**v, "verdict": "unknown"} if v["verdict"] == "deny" else v for v in right]
    s = tasks.score("license-text", _ran({"verdicts": unsure}))
    assert not s["pass"] and "0 wrong" in s["summary"] and s["wrong_on"] == []
    flipped = [{**v, "verdict": "allow"} if v["verdict"] == "unknown" else v for v in right]
    s = tasks.score("license-text", _ran({"verdicts": flipped}))
    assert not s["pass"] and len(s["wrong_on"]) == 3


# --- network guard: real processes ----------------------------------------------------


def _probe(
    host: str, port: int, guarded: bool, raw: bool = False, extra: dict[str, str] | None = None
) -> str:
    """raw: socket.connect on an address tuple, which skips getaddrinfo, so the connect
    check is what answers (create_connection resolves even a literal first)."""
    call = (
        f"s=socket.socket(); s.settimeout(2); s.connect(({host!r}, {port})); s.close()"
        if raw
        else f"socket.create_connection(({host!r}, {port}), timeout=2).close()"
    )
    code = (
        "import socket,sys\n"
        "try:\n"
        f"    {call}; print('connected')\n"
        "except Exception as e:\n"
        "    print(type(e).__name__)\n"
    )
    env = {k: v for k, v in os.environ.items() if k != "PYTHONPATH"}
    if guarded:
        env["PYTHONPATH"] = str(BENCH / "netguard")
    env.update(extra or {})
    return subprocess.run(
        [sys.executable, "-c", code], env=env, capture_output=True, text=True, timeout=30
    ).stdout.strip()


def test_the_python_guard_refuses_the_network_and_allows_loopback() -> None:
    with socket.socket() as srv:
        srv.bind(("127.0.0.1", 0))
        srv.listen()
        port = srv.getsockname()[1]
        assert _probe("127.0.0.1", port, guarded=True) == "connected"
        # Without the guard the same process is a plain Python: loopback still connects,
        # and nothing names the guard (no probe off loopback: tests make no network call).
        assert _probe("127.0.0.1", port, guarded=False) == "connected"
        assert _probe("127.0.0.1", port, guarded=True, raw=True) == "connected"
    # Guarded, an address and a name off loopback are refused before a packet leaves.
    assert _probe("192.0.2.1", 9, guarded=True) == "BenchNetworkBlocked"
    assert _probe("192.0.2.1", 9, guarded=True, raw=True) == "BenchNetworkBlocked"
    assert _probe("example.org", 443, guarded=True) == "BenchNetworkBlocked"


def test_the_python_guard_logs_each_refusal_and_nothing_else(tmp_path: Path) -> None:
    """The fake upstream runs with BENCH_GUARD_LOG: an empty log is the evidence that the
    proxy never tried to dial out, so a refusal must land in it and a loopback connect
    must not."""
    log = tmp_path / "guard.jsonl"
    log.write_text("")
    extra = {"BENCH_GUARD_LOG": str(log)}
    with socket.socket() as srv:
        srv.bind(("127.0.0.1", 0))
        srv.listen()
        assert _probe("127.0.0.1", srv.getsockname()[1], guarded=True, extra=extra) == "connected"
    assert log.read_text() == ""
    assert _probe("example.org", 443, guarded=True, extra=extra) == "BenchNetworkBlocked"
    assert _probe("192.0.2.1", 9, guarded=True, raw=True, extra=extra) == "BenchNetworkBlocked"
    entries = [json.loads(x) for x in log.read_text().splitlines()]
    assert [(e["refused"], e["target"]) for e in entries] == [
        ("name lookup of", repr("example.org")),
        ("connection to", repr(("192.0.2.1", 9))),
    ]
    assert bench._is_proxy_probe(entries[0]) and not bench._is_proxy_probe(entries[1])


def test_the_fake_upstream_and_every_tool_run_with_the_guard_and_no_ambient_proxy(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The proxy is the process placed to reach a real upstream: it must load the guard
    and must not inherit a proxy from the caller's environment (review of PR 397)."""
    ambient = {
        "HTTPS_PROXY": "http://ambient.invalid:1",
        "http_proxy": "http://ambient.invalid:1",
        "PYTHONPATH": "/ambient",
        "BENCH_GUARD_LOG": "/ambient.jsonl",
    }
    for k, v in ambient.items():
        monkeypatch.setenv(k, v)
    netguard = str(BENCH / "netguard")
    up = bench.FakeUpstream("normal")
    proxy_env = up.env()
    for env in (bench.guarded_env(), proxy_env):
        assert not [k for k in env if k.lower() in ("https_proxy", "http_proxy", "all_proxy")]
        assert not [k for k, v in env.items() if v in ambient.values()]
        assert env["PYTHONPATH"] == netguard
        assert env["NODE_OPTIONS"] == f"--require={BENCH / 'netguard' / 'guard.cjs'}"
    assert proxy_env["BENCH_GUARD_LOG"] == str(up.guard_log)
    assert proxy_env["BENCH_PROXY_PROBE"] == str(up.probe_file)
    # Positive control: the tools' environment keeps the guard and points at the fake
    # upstream, not at the ambient proxy.
    tool = bench.tool_env(up.port, {}, BENCH)
    assert tool["HTTPS_PROXY"] == f"http://127.0.0.1:{up.port}"
    assert tool["PYTHONPATH"] == netguard
    assert "BENCH_GUARD_LOG" not in tool


@pytest.mark.skipif(shutil.which("node") is None, reason="node is not installed")
def test_the_node_guard_refuses_the_network_and_allows_loopback() -> None:
    code = (
        "const s=require('node:net').connect({host:process.argv[1],port:+process.argv[2]});"
        "s.on('connect',()=>{console.log('connected');s.destroy()});"
        "s.on('error',e=>console.log(e.code||e.name));"
    )
    env = {**os.environ, "NODE_OPTIONS": f"--require={BENCH / 'netguard' / 'guard.cjs'}"}

    def probe(host: str, port: int) -> str:
        return subprocess.run(
            ["node", "-e", code, host, str(port)],
            env=env,
            capture_output=True,
            text=True,
            timeout=30,
        ).stdout.strip()

    with socket.socket() as srv:
        srv.bind(("127.0.0.1", 0))
        srv.listen()
        assert probe("127.0.0.1", srv.getsockname()[1]) == "connected"
    assert probe("192.0.2.1", 9) == "BENCH_NETWORK_BLOCKED"
    assert probe("example.org", 443) == "BENCH_NETWORK_BLOCKED"
