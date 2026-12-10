"""With/without the find-datasets skill: two run sets of the dam arm, paired by task.

Each set is a directory ``run.py`` filled (``--skill`` or ``--project-settings``) and
scored (``--score-only`` with the final adjudication, which writes ``scores.json``).
Endpoint as in ``analyze.py``: per task, the mean recall of its runs (an invalid run
scores 0); then the skill-minus-control difference over tasks, a bootstrap 95% interval
that resamples tasks, wins and losses, and an exact two-sided sign test. Mechanism, from
each run's transcript: whether the skill was loaded, and how often ``resolve`` and a
paging ``cursor`` were used. Standard library only.

    python3 benchmarks/h2h/compare_skills.py --control <set> --skill <set>
"""

from __future__ import annotations

import argparse
import json
import math
import random
import statistics
from fractions import Fraction
from pathlib import Path

SEED = 20261204


def per_task(rows: list[dict]) -> dict[str, list[float]]:
    out: dict[str, list[float]] = {}
    for r in rows:
        out.setdefault(r["task"], []).append(float(r["recall"]) if r["valid"] else 0.0)
    return out


def _exact_mean(recalls: list[float]) -> Fraction:
    """The mean of recalls as written (``0.333`` is 333/1000), not of their binary floats."""
    return sum((Fraction(repr(r)) for r in recalls), Fraction(0)) / len(recalls)


def sign_test(wins: int, losses: int) -> float:
    n = wins + losses
    if n == 0:
        return 1.0
    k = min(wins, losses)
    p = sum(math.comb(n, i) for i in range(k + 1)) / 2**n
    return min(1.0, 2 * p)


def bootstrap(diffs: list[float], n: int = 10000) -> tuple[float, float]:
    rng = random.Random(SEED)
    means = sorted(statistics.mean(rng.choice(diffs) for _ in diffs) for _ in range(n))
    return means[int(0.025 * n)], means[int(0.975 * n) - 1]


def mechanism(set_dir: Path, rows: list[dict]) -> dict[str, float]:
    loaded = resolves = cursors = 0
    for r in rows:
        log = set_dir / "dam" / r["task"] / str(r["run"]) / "session.jsonl"
        uses = []
        for line in log.read_text().splitlines() if log.exists() else []:
            if not line.startswith("{"):
                continue
            e = json.loads(line)
            if e.get("type") != "assistant":
                continue
            uses += [b for b in e["message"].get("content", []) if b.get("type") == "tool_use"]
        loaded += any(
            u["name"] == "Skill" and "find-datasets" in json.dumps(u["input"]) for u in uses
        )
        resolves += sum(u["name"].endswith("__resolve") for u in uses)
        cursors += sum(
            u["name"].endswith("__search") and bool(u["input"].get("cursor")) for u in uses
        )
    n = len(rows) or 1
    return {"skill_loaded": loaded, "runs": len(rows), "resolve_per_run": resolves / n,
            "paging_per_run": cursors / n}  # fmt: skip


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--control", required=True, type=Path)
    ap.add_argument("--skill", required=True, type=Path)
    a = ap.parse_args()
    sets = {k: json.loads((p / "scores.json").read_text()) for k, p in
            (("control", a.control), ("skill", a.skill))}  # fmt: skip
    tasks = {k: per_task(v) for k, v in sets.items()}
    common = sorted(set(tasks["control"]) & set(tasks["skill"]))
    diffs, wins, losses = [], 0, 0
    print(f"{'task':5} control  skill")
    for t in common:
        c, s = statistics.mean(tasks["control"][t]), statistics.mean(tasks["skill"][t])
        diffs.append(s - c)
        # Win or loss on exact decimal means: recalls are stored to 3 decimals, and float
        # means of equal sums can differ in the last bit, which read a tie as a loss.
        ec, es = _exact_mean(tasks["control"][t]), _exact_mean(tasks["skill"][t])
        wins += es > ec
        losses += es < ec
        print(f"{t:5} {c:.2f}     {s:.2f}")
    lo, hi = bootstrap(diffs)
    mean_c = statistics.mean(statistics.mean(tasks["control"][t]) for t in common)
    mean_s = statistics.mean(statistics.mean(tasks["skill"][t]) for t in common)
    print(f"\nmean recall: control {mean_c:.2f}, skill {mean_s:.2f}; diff {statistics.mean(diffs):+.2f} "
          f"(95% CI {lo:+.2f} to {hi:+.2f}); skill higher on {wins}, lower on {losses}, "
          f"sign test p = {sign_test(wins, losses):.3f}")  # fmt: skip
    verdict = "SKILL HELPS" if lo > 0 and wins > losses else "NOT SEPARATED"
    print(f"primary: {verdict}")
    for k, p in (("control", a.control), ("skill", a.skill)):
        rows = sets[k]
        valid = sum(bool(r["valid"]) for r in rows)
        cost = sum(r.get("cost_usd") or 0 for r in rows)
        prec = [r["precision"] for r in rows if r.get("precision") is not None]
        print(f"{k}: valid {valid}/{len(rows)}, precision {statistics.mean(prec) if prec else float('nan'):.2f}, "
              f"median calls {statistics.median(r['tool_calls'] for r in rows)}, "
              f"median wall {statistics.median(r['wall_s'] for r in rows):.0f}s, cost ${cost:.2f}, "
              f"{mechanism(p, rows)}")  # fmt: skip


if __name__ == "__main__":
    main()
