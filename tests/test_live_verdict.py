"""scripts/live_verdict.py, run as the nightly runs it: one process per night."""

from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path

_SCRIPT = Path(__file__).resolve().parent.parent / "scripts" / "live_verdict.py"


def _night(
    tmp: Path,
    n: int,
    down: dict[str, str],
    previous: Path | None,
    runs: int = 3,
    not_run: tuple[str, ...] | None = (),
):
    """One night as the plugin leaves it: the down file and, unless ``not_run`` is None,
    the list of live tests it never ran beside it."""
    (tmp / f"down{n}.json").write_text(json.dumps(down))
    if not_run is not None:
        (tmp / f"down{n}.not-run.json").write_text(json.dumps(list(not_run)))
    out = tmp / f"streaks{n}.json"
    cmd = [sys.executable, str(_SCRIPT), str(tmp / f"down{n}.json"), str(out), "--runs", str(runs)]
    if previous is not None:
        cmd += ["--previous", str(previous)]
    run = subprocess.run(cmd, capture_output=True, text=True, check=False)
    return run, out


def test_a_test_down_three_runs_in_a_row_fails_the_run_and_one_that_ran_between_does_not(
    tmp_path: Path,
) -> None:
    a, b = "tests/test_a.py::test_a", "tests/test_b.py::test_b"
    one, out1 = _night(tmp_path, 1, {a: "upstream down: A", b: "upstream down: B"}, None)
    two, out2 = _night(tmp_path, 2, {a: "upstream down: A again"}, out1)
    three, out3 = _night(tmp_path, 3, {a: "upstream down: A", b: "upstream down: B"}, out2)
    assert (one.returncode, two.returncode) == (0, 0)  # positive control: no streak yet
    assert json.loads(out2.read_text()) == {a: {"runs": 2, "reason": "upstream down: A again"}}
    assert three.returncode == 1
    assert json.loads(out3.read_text()) == {
        a: {"runs": 3, "reason": "upstream down: A"},
        b: {"runs": 1, "reason": "upstream down: B"},
    }
    gone, rest = three.stdout.split("Down this run only")
    assert a in gone and b not in gone
    assert b in rest


def test_a_run_whose_suite_wrote_no_down_file_fails_loud(tmp_path: Path) -> None:
    run = subprocess.run(
        [sys.executable, str(_SCRIPT), str(tmp_path / "absent.json"), str(tmp_path / "o.json")],
        capture_output=True,
        text=True,
        check=False,
    )
    ok, _ = _night(tmp_path, 1, {}, None)
    assert ok.returncode == 0 and ok.stdout.startswith("Live tests whose upstream")  # control
    assert run.returncode != 0 and "FileNotFoundError" in run.stderr
    assert not (tmp_path / "o.json").exists()


def test_a_test_the_run_never_reached_keeps_its_streak_and_one_that_ran_drops_it(
    tmp_path: Path,
) -> None:
    """Night 2 stops before A (A is in the plugin's not-run list) and runs B, which
    answers. A keeps its streak of 1 and is not counted as down this run, even at a
    ``--runs`` it already meets; B drops its streak. Night 3 asks A again: its streak
    goes on from 1 to 2 and, at ``--runs 2``, fails the run."""
    a, b = "tests/test_a.py::test_a", "tests/test_b.py::test_b"
    _, out1 = _night(tmp_path, 1, {a: "upstream down: A", b: "upstream down: B"}, None)
    two, out2 = _night(tmp_path, 2, {}, out1, runs=1, not_run=(a,))
    assert two.returncode == 0
    assert json.loads(out2.read_text()) == {a: {"runs": 1, "reason": "upstream down: A"}}
    assert two.stdout == (
        "Live tests whose upstream did not answer this run: 0\n"
        "\nNot run this run, streak kept from the last:\n\n"
        f"- `{a}` (1): upstream down: A\n"
    )
    three, out3 = _night(tmp_path, 3, {a: "upstream down: A again"}, out2, runs=2)
    assert three.returncode == 1  # positive control: asked again, the streak counts on
    assert json.loads(out3.read_text()) == {a: {"runs": 2, "reason": "upstream down: A again"}}
    assert f"- `{a}` (2 runs): upstream down: A again\n" in three.stdout


def test_a_down_file_without_its_not_run_list_fails_loud(tmp_path: Path) -> None:
    """Without the list, a test the run never reached would read as one that answered and
    lose its streak, the miss the list exists for: so a missing list is an error, as a
    missing down file is. Positive control: the same night with its list counts on."""
    a = "tests/test_a.py::test_a"
    _, out1 = _night(tmp_path, 1, {a: "upstream down: A"}, None)
    bare, out2 = _night(tmp_path, 2, {}, out1, not_run=None)
    assert bare.returncode != 0 and "FileNotFoundError" in bare.stderr
    assert "down2.not-run.json" in bare.stderr
    assert not out2.exists()
    listed, out3 = _night(tmp_path, 3, {}, out1, not_run=(a,))
    assert listed.returncode == 0
    assert json.loads(out3.read_text()) == {a: {"runs": 1, "reason": "upstream down: A"}}
