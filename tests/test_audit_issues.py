"""Reproductions for the open issues, run offline (issues category of the test-only audit).

#371 "Nightly live suite failing" tracks the nightly live job. Its failures are upstream
answers (OpenAIRE's v1 405, GEO/BioStudies/ENA 403, PRIDE's 307th file). Those need the
real hosts, and later fixes or test updates cleared all of them except ENA's 403. What
can run offline is the job's own bookkeeping, which the 2026-12-14 comment showed going
wrong: a down streak per test, carried from night to night by ``scripts/live_verdict.py``,
and the deadline stop (``tests/_live_deadline.py``) added after that night's job timeout.

Each night below is a real pytest session in a subprocess, with the two plugins the suite
registers (``tests._live_deadline``, ``tests._upstream_down``). It writes the down file the
nightly writes. Then ``live_verdict.py`` runs on that file as a separate process, as the
nightly's "Down streaks" step runs it, reading the previous night's ``streaks.json``.

#88 (surviving mutants) is a coverage report, not a bug report. Its biggest survivor
groups are uniprot, dandi and cellxgene. Open PRs #440, #427 and #424 work on those three
modules. #440 already fixes the two uniprot defects this audit reproduced (a superscript
``x-total-results`` raising a bare ``ValueError``, and ``uniprot:None`` named as a merge
target), so they are not repeated here.
"""

from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path

import pytest

pytest_plugins = ["pytester"]

_ROOT = Path(__file__).resolve().parent.parent
_VERDICT = _ROOT / "scripts" / "live_verdict.py"

# Two live tests. A passes every night. On a long night it is the test in flight when the
# deadline passes: it rewinds the session start by an hour instead of waiting one. B's host
# is down every night B runs.
_NIGHT = """
import os

import pytest

from data_aggregator_mcp.errors import UpstreamUnavailableError
from tests import _live_deadline

live = pytest.mark.skipif(False, reason="set DATA_AGGREGATOR_MCP_LIVE=1 to run")


@live
def test_a_answers(request):
    request.config.stash[_live_deadline._START] -= 3600


@live
def test_b_host_gone():
    raise UpstreamUnavailableError("B unreachable", down=True)
"""

_A = "test_night.py::test_a_answers"
_B = "test_night.py::test_b_host_gone"
_B_REASON = "upstream down: [UpstreamUnavailableError] B unreachable"


def _night(
    pytester: pytest.Pytester,
    monkeypatch: pytest.MonkeyPatch,
    n: int,
    *,
    deadline: str | None,
) -> tuple[pytest.RunResult, subprocess.CompletedProcess[str], Path]:
    """One nightly run: the live suite, then the streak step on what it wrote."""
    down = pytester.path / f"down{n}.json"
    monkeypatch.setenv("PYTHONPATH", str(_ROOT))
    monkeypatch.setenv("DATA_AGGREGATOR_MCP_DOWN_FILE", str(down))
    if deadline is None:
        monkeypatch.delenv("DATA_AGGREGATOR_MCP_DEADLINE", raising=False)
    else:
        monkeypatch.setenv("DATA_AGGREGATOR_MCP_DEADLINE", deadline)
    if not (pytester.path / "test_night.py").exists():
        pytester.makepyfile(test_night=_NIGHT)
    suite = pytester.runpytest_subprocess(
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
    out = pytester.path / f"streaks{n}.json"
    cmd = [sys.executable, str(_VERDICT), str(down), str(out)]
    previous = pytester.path / f"streaks{n - 1}.json"
    if previous.exists():
        cmd += ["--previous", str(previous)]
    verdict = subprocess.run(cmd, capture_output=True, text=True, check=False)
    return suite, verdict, out


def test_a_host_down_three_complete_nights_in_a_row_turns_the_job_red(
    pytester: pytest.Pytester, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Positive control for the xfail below: when every night runs every test, B's streak
    counts 1, 2, 3 and the third night exits 1, naming B. A ran and passed every night,
    so it has no streak."""
    codes = []
    for n in (1, 2, 3):
        suite, verdict, out = _night(pytester, monkeypatch, n, deadline=None)
        assert suite.parseoutcomes() == {"passed": 1, "skipped": 1}
        assert json.loads(out.read_text()) == {_B: {"runs": n, "reason": _B_REASON}}
        codes.append(verdict.returncode)
    assert codes == [0, 0, 1]
    assert verdict.stdout == (
        "Live tests whose upstream did not answer this run: 1\n"
        "\nDown 3 runs in a row or more (the job fails on these):\n\n"
        f"- `{_B}` (3 runs): {_B_REASON}\n"
    )


def test_a_night_stopped_by_its_deadline_never_asks_the_test_after_it(
    pytester: pytest.Pytester, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The precondition of the xfail below, kept outside it so that it can fail visibly.
    On a long night A runs and passes, the session stops before B, and the run is not
    green. The down file is empty, and this run alone gives the verdict nothing to fail on.
    Positive control: with no deadline set, the same session runs B too and B is down."""
    suite, verdict, out = _night(pytester, monkeypatch, 1, deadline="1800")
    assert suite.ret == pytest.ExitCode.INTERRUPTED
    assert suite.parseoutcomes() == {"passed": 1}
    suite.stdout.fnmatch_lines(["*Interrupted: live deadline: *1 of 2 tests not run*"])
    assert "test_b_host_gone" not in suite.stdout.str()
    assert json.loads((pytester.path / "down1.json").read_text()) == {}
    assert (verdict.returncode, json.loads(out.read_text())) == (0, {})

    full, _, out2 = _night(pytester, monkeypatch, 2, deadline=None)
    assert full.ret == pytest.ExitCode.OK
    assert full.parseoutcomes() == {"passed": 1, "skipped": 1}
    assert json.loads(out2.read_text()) == {_B: {"runs": 1, "reason": _B_REASON}}


@pytest.mark.xfail(
    strict=True,
    reason=(
        "live_verdict.streaks drops the streak of a test the deadline stopped before it "
        "ran, so a host down 3 nights it was asked stays green"
    ),
)
def test_a_night_stopped_by_its_deadline_keeps_the_streak_of_a_test_it_never_reached(
    pytester: pytest.Pytester, monkeypatch: pytest.MonkeyPatch
) -> None:
    """B's host is down on every night B runs: nights 1, 2 and 4. Night 3 runs long and
    the deadline stops it after A, so B is not asked at all that night. Night 3 says
    nothing about B's host. Night 4 is the third night in a row that B was asked and its
    host did not answer, so night 4 should exit 1, as the third night does in the control
    above.

    live_verdict.py carries a streak only for a test named in tonight's down file. The
    down file lists the tests that ran and were down, so night 3 drops B's streak of 2,
    and night 4 counts B's outage as 1, exit 0. The nightly-live.yml comment on the
    "Previous run's down streaks" step describes the same miss, fixed there for a
    cancelled run: "would have counted a 4-run outage as 1". A deadline-stopped night
    still uploads streaks, so it repeats the miss for every test it did not reach."""
    one, v1, s1 = _night(pytester, monkeypatch, 1, deadline=None)
    two, v2, s2 = _night(pytester, monkeypatch, 2, deadline=None)
    assert (v1.returncode, v2.returncode) == (0, 0)
    assert json.loads(s2.read_text()) == {_B: {"runs": 2, "reason": _B_REASON}}

    three, v3, s3 = _night(pytester, monkeypatch, 3, deadline="1800")
    # Night 3 really stopped before B: A passed, B never ran, and the run is not green.
    assert three.ret == pytest.ExitCode.INTERRUPTED
    assert three.parseoutcomes() == {"passed": 1}
    three.stdout.fnmatch_lines(["*Interrupted: live deadline: *1 of 2 tests not run*"])
    assert json.loads((pytester.path / "down3.json").read_text()) == {}
    assert v3.returncode == 0

    four, v4, s4 = _night(pytester, monkeypatch, 4, deadline=None)
    assert four.parseoutcomes() == {"passed": 1, "skipped": 1}
    # The defect: night 3 wrote {} as its streaks, so night 4 counts B from 1 and exits 0.
    assert json.loads(s4.read_text())[_B] == {"runs": 3, "reason": _B_REASON}
    assert f"- `{_B}` (3 runs): {_B_REASON}\n" in v4.stdout
    assert v4.returncode == 1
