"""compare_skills.py: per-task wins and losses between two run sets."""

from __future__ import annotations

import json
import sys
from pathlib import Path

import pytest

H2H = Path(__file__).resolve().parents[1] / "benchmarks" / "h2h"
sys.path.insert(0, str(H2H))
import compare_skills  # noqa: E402


def _set(tmp: Path, name: str, recalls: dict[str, list[float]]) -> Path:
    d = tmp / name
    d.mkdir()
    rows = [
        {
            "task": t,
            "run": f"r{i}",
            "valid": True,
            "recall": r,
            "precision": 1.0,
            "tool_calls": 1,
            "wall_s": 1.0,
        }
        for t, rs in recalls.items()
        for i, r in enumerate(rs, 1)
    ]
    (d / "scores.json").write_text(json.dumps(rows))
    return d


def test_equal_task_means_are_a_tie_whatever_the_float_rounding(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """Recalls are stored to 3 decimals. 0.333+0.5+0.5 and 0.25+0.583+0.5 are both 1.333,
    but their binary means differ in the last bit, which counted the 2026-12-10 V10 tie as
    a loss (review of #388). T2 is a real loss of 0.001 in one run (positive control)."""
    control = _set(tmp_path, "c", {"T1": [0.333, 0.5, 0.5], "T2": [0.333, 0.5, 0.5]})
    skill = _set(tmp_path, "s", {"T1": [0.25, 0.583, 0.5], "T2": [0.333, 0.5, 0.499]})
    monkeypatch.setattr(
        sys, "argv", ["compare_skills", "--control", str(control), "--skill", str(skill)]
    )
    compare_skills.main()
    out = capsys.readouterr().out
    assert "skill higher on 0, lower on 1, sign test p = 1.000" in out
