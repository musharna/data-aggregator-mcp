# Results: a sharper find-datasets description on Haiku, 2026-12-07

Pre-registration: `PREREG_2026-12-06_skill_description.md`. 60 runs (10 round-5 tasks × 3
runs × 2 sets, dam arm), all valid, all `claude-haiku-5-5`, server at 228f889, run
2026-12-07 with the usage gate raised to `--stop-at 0.98`. Runs:
`~/data-aggregator-mcp-artifacts/h2h/skill-desc-2026-12-06/{control,skill}`. 37 new entries,
pooled from both sets without labels, were judged blind
(`round5/adjudication_desc_2026-12-06.json`, `--prior` the 2026-12-04 file, $1.05): no adds,
3 optional, 4 aliases, 30 rejects. Both sets are scored against it; none left pending.

| task | control | skill |
|---|---|---|
| V1 | 0.44 | 0.61 |
| V2 | 0.26 | 0.38 |
| V3 | 0.07 | 0.12 |
| V4 | 0.55 | 0.52 |
| V5 | 0.71 | 0.77 |
| V6 | 0.56 | 0.47 |
| V7 | 0.70 | 0.53 |
| V8 | 0.46 | 0.42 |
| V9 | 0.29 | 0.43 |
| V10 | 0.39 | 0.28 |

**Primary, as pre-registered: the description helps loading.** The skill loaded in 30 of
30 runs, against 15 of 30 with the shipped description (2026-12-05); one-sided Fisher exact
p = 3 × 10⁻⁶. No control run loaded it.

**Secondary.** Mean recall 0.44 → 0.45, +0.01 (95% CI −0.06 to +0.08); higher on 5 tasks,
lower on 5; sign test p = 1.0. Precision 0.87 and 0.88. Median tool calls 22 and 18.5,
median wall time 155 s and 135 s, cost $3.86 and $3.04. `resolve` calls per run 5.9 and 5.0,
paging 0.07 and 0.00. Loaded against not-loaded runs cannot be compared: every skill run
loaded it.

**Reading.** The description fixed when the skill loads. Loading it every time did not raise
recall: the 2026-12-05 skill set (half loaded) scored 0.46, this one (all loaded) 0.45,
against controls of 0.41 and 0.44. What the skill teaches, not whether it is read, now
limits it; the skill runs used `resolve` and paging no more than the controls.
