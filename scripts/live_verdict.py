"""Count, per live test, the runs in a row its upstream was down; fail at ``--runs``.

The nightly live suite reports a test that failed because a host did not answer as
skipped (``tests/_upstream_down.py``), so one night's outage no longer turns it red.
A host that is gone for good would then never turn it red either, so this carries a
streak per test from the last run to this one, and exits 1 once any test has been
down ``--runs`` runs in a row. A test that ran (passed or failed) drops its streak. A
test the run never reached (a deadline or ``-x`` stopped it first) was not asked, so it
keeps its streak unchanged: one night that stops early does not reset an outage.

    live_verdict.py DOWN_JSON OUT_JSON [--previous PREV_JSON] [--runs N]

DOWN_JSON is what the plugin wrote: {test id: reason}. Beside it, at the same path with
the suffix ``.not-run.json``, the plugin writes the list of live tests it never ran.
Either file missing is an error, never an empty run: without the list, a test the run
never reached would read as one that answered. OUT_JSON and PREV_JSON are
{test id: {"runs": n, "reason": last reason}}. A Markdown report goes to stdout.
"""

from __future__ import annotations

import argparse
import json
import sys
from collections.abc import Collection
from pathlib import Path


def streaks(
    down: dict[str, str], previous: dict[str, dict], not_run: Collection[str] = ()
) -> dict[str, dict]:
    kept = {test: previous[test] for test in not_run if test in previous}
    counted = {
        test: {"runs": previous.get(test, {}).get("runs", 0) + 1, "reason": reason}
        for test, reason in down.items()
    }
    return dict(sorted({**kept, **counted}.items()))


def report(now: dict[str, dict], runs: int, down: Collection[str]) -> tuple[str, bool]:
    gone = [t for t in now if t in down and now[t]["runs"] >= runs]
    lines = [f"Live tests whose upstream did not answer this run: {len(down)}"]
    if gone:
        lines.append(f"\nDown {runs} runs in a row or more (the job fails on these):\n")
        lines += [f"- `{t}` ({now[t]['runs']} runs): {now[t]['reason']}" for t in gone]
    rest = [t for t in now if t in down and t not in gone]
    if rest:
        lines.append("\nDown this run only, or for fewer runs (skipped):\n")
        lines += [f"- `{t}` ({now[t]['runs']}): {now[t]['reason']}" for t in rest]
    kept = [t for t in now if t not in down]
    if kept:
        lines.append("\nNot run this run, streak kept from the last:\n")
        lines += [f"- `{t}` ({now[t]['runs']}): {now[t]['reason']}" for t in kept]
    return "\n".join(lines) + "\n", bool(gone)


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("down", type=Path)
    ap.add_argument("out", type=Path)
    ap.add_argument("--previous", type=Path)
    ap.add_argument("--runs", type=int, default=3)
    args = ap.parse_args(argv)
    if args.runs < 1:
        ap.error("--runs must be at least 1")
    down = json.loads(args.down.read_text())
    not_run = json.loads(args.down.with_suffix(".not-run.json").read_text())
    previous = json.loads(args.previous.read_text()) if args.previous else {}
    now = streaks(down, previous, not_run)
    args.out.write_text(json.dumps(now, indent=1, sort_keys=True) + "\n")
    text, failed = report(now, args.runs, down)
    sys.stdout.write(text)
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
