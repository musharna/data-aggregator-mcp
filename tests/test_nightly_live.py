"""The nightly live job keeps its report when the suite runs long or a run is cancelled.

On 2026-12-14 the suite outgrew the job's 45-minute limit. The job timeout killed pytest
before its summary, so the issue comment named no failed test; the streak steps were
skipped, so that run kept no streaks; and the next run would have read that run's missing
streaks as a first run and restarted every outage count at 0.

Each check here runs the workflow's own step script (read from nightly-live.yml, never a
copy) under bash, with a stand-in ``gh`` that answers as GitHub answered on 2026-12-14 and
applies ``--jq`` with the real jq, and the deadline through a real pytest session.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

import pytest
import yaml

pytest_plugins = ["pytester"]

_ROOT = Path(__file__).resolve().parent.parent
_WORKFLOW = _ROOT / ".github" / "workflows" / "nightly-live.yml"

# GitHub's answers on 2026-12-14 (trimmed to the fields read): the newest completed run is
# the cancelled one, which uploaded no artifact; the newest streaks artifact is the 13th's.
_CANCELLED, _KEPT, _OLDER = 49183031704, 49046300449, 48915811907
_RUNS = [
    {"databaseId": _CANCELLED, "conclusion": "cancelled"},
    {"databaseId": _KEPT, "conclusion": "failure"},
]
_ARTIFACTS = {
    "total_count": 2,
    "artifacts": [
        {
            "name": "live-down-streaks",
            "expired": False,
            "created_at": "2026-12-12T02:32:10Z",
            "workflow_run": {"id": _OLDER, "head_branch": "main"},
        },
        {
            "name": "live-down-streaks",
            "expired": False,
            "created_at": "2026-12-13T01:12:59Z",
            "workflow_run": {"id": _KEPT, "head_branch": "main"},
        },
    ],
}

# Stands in for gh: logs each call, applies -q/--jq with jq as gh does, and downloads an
# artifact only for a run that uploaded one, failing for the rest with gh's own message.
_FAKE_GH = """\
import json, os, subprocess, sys
args = sys.argv[1:]
with open(os.environ["GH_CALLS"], "a") as log:
    log.write(json.dumps(args) + "\\n")
data = json.loads(os.environ["GH_DATA"])
def jq(doc):
    flag = "--jq" if "--jq" in args else "-q"
    out = subprocess.run(["jq", "-r", args[args.index(flag) + 1]], input=json.dumps(doc),
                         capture_output=True, text=True, check=True).stdout
    sys.stdout.write(out)
if args[:2] == ["run", "list"]:
    jq(data["runs"])
elif args[0] == "api" and "/actions/artifacts?" in args[1]:
    jq(data["artifacts"])
elif args[:2] == ["run", "download"]:
    if args[2] not in data["downloads"]:
        sys.exit("no valid artifacts found to download" if data["downloads"] else "HTTP 502")
    dest = args[args.index("-D") + 1]
    os.makedirs(dest, exist_ok=True)
    with open(os.path.join(dest, "streaks.json"), "w") as f:
        f.write(data["downloads"][args[2]])
elif args[:2] == ["issue", "list"]:
    print("371")
"""


def _step(name: str) -> str:
    job = yaml.safe_load(_WORKFLOW.read_text())["jobs"]["live"]
    (step,) = [s for s in job["steps"] if s.get("name") == name]
    return step["run"]


def _run_step(name: str, cwd: Path, env: dict[str, str], **gh) -> subprocess.CompletedProcess:
    bindir = cwd / "bin"
    bindir.mkdir(exist_ok=True)
    fake = bindir / "gh"
    fake.write_text(f"#!{sys.executable}\n{_FAKE_GH}")
    fake.chmod(0o755)
    (cwd / "step.sh").write_text(_step(name))
    full = {
        **os.environ,
        **env,
        "PATH": f"{bindir}{os.pathsep}{os.environ['PATH']}",
        "GH_CALLS": str(cwd / "gh_calls.jsonl"),
        "GH_DATA": json.dumps({"runs": [], "artifacts": {"artifacts": []}, "downloads": {}} | gh),
        "GITHUB_OUTPUT": str(cwd / "github_output"),
        "GITHUB_REPOSITORY": "musharna/data-aggregator-mcp",
        "GH_TOKEN": "unused",
    }
    (cwd / "github_output").touch()
    # GitHub runs a step's script as `bash -e {0}` (the run log's `shell:` line)
    return subprocess.run(
        ["bash", "-e", "step.sh"], cwd=cwd, env=full, capture_output=True, text=True, check=False
    )


def _gh_calls(cwd: Path) -> list[list[str]]:
    return [json.loads(line) for line in (cwd / "gh_calls.jsonl").read_text().splitlines()]


def _posted_body(cwd: Path) -> str:
    (call,) = [c for c in _gh_calls(cwd) if c[:2] == ["issue", "comment"]]
    return call[call.index("--body") + 1]


def test_the_streaks_come_from_the_newest_run_that_kept_them_not_a_cancelled_one(
    tmp_path: Path,
) -> None:
    kept = json.dumps({"tests/t.py::t": {"runs": 4, "reason": "upstream down: 429"}})
    downloads = {str(_KEPT): kept, str(_OLDER): "{}"}
    run = _run_step(
        "Previous run's down streaks",
        tmp_path,
        {"BRANCH": "main"},
        runs=_RUNS,
        artifacts=_ARTIFACTS,
        downloads=downloads,
    )
    assert run.returncode == 0, run.stderr
    assert (tmp_path / "github_output").read_text() == "path=previous/streaks.json\n"
    assert (tmp_path / "previous" / "streaks.json").read_text() == kept  # the 4-run streak

    # positive control: a branch no run kept streaks on counts from this run, and says so
    fresh = tmp_path / "fresh"
    fresh.mkdir()
    first = _run_step(
        "Previous run's down streaks",
        fresh,
        {"BRANCH": "a-new-branch"},
        runs=[],
        artifacts=_ARTIFACTS,
        downloads=downloads,
    )
    assert first.returncode == 0, first.stderr
    assert "counting from this one" in first.stdout
    assert (fresh / "github_output").read_text() == ""


def test_streaks_that_were_kept_but_cannot_be_downloaded_fail_the_step(tmp_path: Path) -> None:
    # restarting every count at 0 here would hide a host down for weeks: the step fails
    run = _run_step(
        "Previous run's down streaks",
        tmp_path,
        {"BRANCH": "main"},
        runs=_RUNS,
        artifacts=_ARTIFACTS,
        downloads={},
    )
    assert run.returncode != 0
    assert "HTTP 502" in run.stdout + run.stderr  # gh's own error reaches the log
    assert (tmp_path / "github_output").read_text() == ""


_DOTS_ONLY = "." * 72 + " [ 93%]\n" + "." * 72 + " [ 95%]\n"
_FINISHED = (
    "=========================== short test summary info ============================\n"
    "FAILED tests/test_pride.py::test_live_pride_manifest_is_complete - AssertionError\n"
    "2 failed, 4714 passed, 13 skipped in 2345.83s (0:39:05)\n"
)


def test_a_cancelled_run_says_it_names_no_failure_instead_of_posting_an_empty_list(
    tmp_path: Path,
) -> None:
    (tmp_path / "live.log").write_text(_DOTS_ONLY)
    env = {"LIVE": "cancelled", "STREAKS": "skipped", "RUN_URL": "https://example.invalid/r"}
    run = _run_step("Upsert or close the tracking issue", tmp_path, env)
    assert run.returncode == 0, run.stderr
    body = _posted_body(tmp_path)
    assert "cancelled before pytest printed its summary" in body
    assert "no failed test is named" in body

    # positive control: a run that finished posts its failures, and no cancel note
    done = tmp_path / "done"
    done.mkdir()
    (done / "live.log").write_text(_FINISHED)
    (done / "streaks.md").write_text("Live tests whose upstream did not answer this run: 0\n")
    env = {"LIVE": "failure", "STREAKS": "success", "RUN_URL": "https://example.invalid/r"}
    run = _run_step("Upsert or close the tracking issue", done, env)
    assert run.returncode == 0, run.stderr
    body = _posted_body(done)
    assert "FAILED tests/test_pride.py::test_live_pride_manifest_is_complete" in body
    assert "2 failed, 4714 passed" in body
    assert "cancelled" not in body


_SESSION = """
import pytest

from data_aggregator_mcp.errors import UpstreamUnavailableError
from tests import _live_deadline

live = pytest.mark.skipif(False, reason="set DATA_AGGREGATOR_MCP_LIVE=1 to run")


@live
def test_1_answered_wrongly():
    assert 306 == 307


@live
def test_2_down_then_the_night_runs_long(request):
    # an hour passes, without waiting an hour: the deadline is measured from this start
    request.config.stash[_live_deadline._START] -= 3600
    raise UpstreamUnavailableError("host unreachable", down=True)


@live
def test_3_never_reached():
    pass


def test_4_never_reached():
    pass
"""


def _session(pytester: pytest.Pytester, monkeypatch: pytest.MonkeyPatch, deadline: str | None):
    monkeypatch.setenv("PYTHONPATH", str(_ROOT))
    monkeypatch.setenv("DATA_AGGREGATOR_MCP_DOWN_FILE", str(pytester.path / "down.json"))
    if deadline is None:
        monkeypatch.delenv("DATA_AGGREGATOR_MCP_DEADLINE", raising=False)
    else:
        monkeypatch.setenv("DATA_AGGREGATOR_MCP_DEADLINE", deadline)
    pytester.makepyfile(test_inner=_SESSION)
    return pytester.runpytest_subprocess(
        "-q",
        "-rfs",
        "-p",
        "tests._live_deadline",
        "-p",
        "tests._upstream_down",
        "-p",
        "no:randomly",
        "-p",
        "no:cacheprovider",
    )


def test_a_night_past_its_deadline_stops_and_still_reports_failures_and_down_hosts(
    pytester: pytest.Pytester, monkeypatch: pytest.MonkeyPatch
) -> None:
    result = _session(pytester, monkeypatch, "1800")
    assert result.ret == pytest.ExitCode.INTERRUPTED  # red, never 0, though nothing else failed
    assert result.parseoutcomes() == {"failed": 1, "skipped": 1}
    result.stdout.fnmatch_lines(["FAILED test_inner.py::test_1_answered_wrongly*"])
    result.stdout.fnmatch_lines(
        [
            "*Interrupted: live deadline: stopped after *DATA_AGGREGATOR_MCP_DEADLINE=1800*"
            "2 of 4 tests not run*"
        ]
    )
    down = json.loads((pytester.path / "down.json").read_text())
    assert down == {
        "test_inner.py::test_2_down_then_the_night_runs_long": (
            "upstream down: [UpstreamUnavailableError] host unreachable"
        )
    }

    # the issue step reads that log: the failure is named and the run is marked partial
    (pytester.path / "live.log").write_text("\n".join(result.outlines) + "\n")
    env = {"LIVE": "failure", "STREAKS": "success", "RUN_URL": "https://example.invalid/r"}
    run = _run_step("Upsert or close the tracking issue", pytester.path, env)
    assert run.returncode == 0, run.stderr
    body = _posted_body(pytester.path)
    assert "FAILED test_inner.py::test_1_answered_wrongly" in body
    assert "Interrupted: live deadline" in body and "2 of 4 tests not run" in body


def test_without_a_deadline_every_test_runs(
    pytester: pytest.Pytester, monkeypatch: pytest.MonkeyPatch
) -> None:
    # positive control for the stop above: the same session, the variable unset
    result = _session(pytester, monkeypatch, None)
    assert result.ret == pytest.ExitCode.TESTS_FAILED
    assert result.parseoutcomes() == {"failed": 1, "skipped": 1, "passed": 2}
    assert "Interrupted" not in result.stdout.str()


@pytest.mark.parametrize("value", ["70m", "-1"])
def test_a_deadline_that_is_not_seconds_fails_before_any_test_runs(
    pytester: pytest.Pytester, monkeypatch: pytest.MonkeyPatch, value: str
) -> None:
    result = _session(pytester, monkeypatch, value)
    assert result.ret == pytest.ExitCode.USAGE_ERROR
    result.stderr.fnmatch_lines([f"*DATA_AGGREGATOR_MCP_DEADLINE={value!r}*"])
    assert "test_1_answered_wrongly" not in result.stdout.str()
    assert _session(pytester, monkeypatch, "3600.5").ret == pytest.ExitCode.TESTS_FAILED


def test_the_nightly_sets_a_deadline_under_its_job_limit_and_this_suite_honours_it(
    request: pytest.FixtureRequest,
) -> None:
    from tests import _live_deadline

    job = yaml.safe_load(_WORKFLOW.read_text())["jobs"]["live"]
    (live,) = [s for s in job["steps"] if s.get("name") == "Live suite"]
    deadline_min = float(live["env"]["DATA_AGGREGATOR_MCP_DEADLINE"]) / 60
    # setup, the test in flight at the deadline and the report steps all fit in the gap
    assert job["timeout-minutes"] - deadline_min >= 15
    hooks = request.config.pluginmanager.hook.pytest_runtest_protocol.get_hookimpls()
    assert _live_deadline.pytest_runtest_protocol in [h.function for h in hooks]
    assert "_isolate_app_env" in request.fixturenames  # positive control: conftest loaded
