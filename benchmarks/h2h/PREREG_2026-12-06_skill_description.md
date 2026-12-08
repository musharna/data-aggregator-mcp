# Pre-registration: does a sharper description get the find-datasets skill loaded? (2026-12-06)

Written and committed before the sweep. Follows `PREREG_2026-12-04_skills.md` and
`RESULTS_2026-12-05_skills.md`, where Haiku loaded the skill in 15 of 30 runs.

**Question.** With only the skill's `description:` line changed, does Haiku load
`find-datasets` in more runs, and does recall follow?

**The change.** `skill_variants/desc-v2/find-datasets/SKILL.md` is the shipped skill (228f889)
with one line replaced. Old: "Use when looking for research datasets or sequencing data with
data-aggregator — finding data on a topic or organism, …". New: "Use before the first
data-aggregator search whenever a task asks you to find, list or count public datasets,
deposits or accessions (on a topic, organism or method, or behind a paper), or to show that
none exist. …". It was written knowing that round 5's prompts open "Find every public
dataset, in any archive"; it names none of round 5's topics.

**Design.** Two new sets, run at the same time as before (one run each at a time): a control
(`--project-settings`) and `--skill benchmarks/h2h/skill_variants/desc-v2/find-datasets`. Same
10 tasks × 3 runs, dam arm, `claude-haiku-5-5`, `--server-spec ...@228f889`, `--exclude-newer
2026-12-04T12:00:00Z`, as on 2026-12-04.

**Primary endpoint: load rate.** Runs in the new skill set that call the Skill tool on
`find-datasets` (as `compare_skills.py` counts them), against 15/30 in the 2026-12-05 skill
set. **The description helps loading** if a one-sided Fisher exact test gives p < 0.05, which
needs at least 23 of 30. Otherwise "not separated".

**Secondary (reported, not gated).** Recall, skill minus control, paired by task, by
`compare_skills.py` against the new control (95% bootstrap, seed 20261204). Recall of runs that
loaded the skill against those that did not. Precision, tool calls, cost.

**Scoring.** As on 2026-12-04: `--score-only` against
`round5/adjudication_skills_2026-12-04.json`; entries it does not cover, pooled from both new
sets with no condition attached, are judged blind by `adjudicate.py` (Opus, `--prior` that
file); the merged verdicts score both sets.

**Known limits.** The comparison for the primary endpoint is across days (the old
description's runs are from 2026-12-04/05); loading is decided before any search result is
seen, so archive drift should not move it. One model, 30 runs per set.
