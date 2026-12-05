# Results: find-datasets skill A/B on Haiku, 2026-12-05

Pre-registration: `PREREG_2026-12-04_skills.md`. 60 runs (10 round-5 tasks × 3 runs × 2
conditions, dam arm), all valid, all `claude-haiku-5-5`, server at 228f889. Runs:
`~/data-aggregator-mcp-artifacts/h2h/skills-ab-2026-12-04/{control,skill}`. The sweep was
stopped once by Claude Code's low-memory reaper after 16 runs; the two runs in flight were
set aside (`_aborted/`) and rerun. 35 new entries, pooled from both sets without labels, were
judged blind (`round5/adjudication_skills_2026-12-04.json`, $1.39): 6 adds, 1 optional, 4
aliases, 24 rejects. Both sets are scored against it; none left pending.

| task | control | skill |
|---|---|---|
| V1 | 0.22 | 0.39 |
| V2 | 0.38 | 0.32 |
| V3 | 0.09 | 0.14 |
| V4 | 0.47 | 0.52 |
| V5 | 0.58 | 0.65 |
| V6 | 0.49 | 0.47 |
| V7 | 0.57 | 0.67 |
| V8 | 0.50 | 0.50 |
| V9 | 0.38 | 0.46 |
| V10 | 0.39 | 0.47 |

**Primary, as pre-registered: the skill helps, by a small margin.** Mean recall 0.41 →
0.46, +0.05 (95% CI +0.01 to +0.09); higher on 7 tasks, lower on 2, equal on 1; sign test
p = 0.18. The lower bound is close to 0.

**Secondary.** Precision 0.88 and 0.89. Median tool calls 22.5 and 20.5, median wall time
163 s and 135 s, cost $4.11 and $3.67.

**Mechanism.** The skill loaded in 15 of 30 skill runs (the prompt does not point to it).
`resolve` calls per run were 6.2 and 6.1 and paging 0.10 and 0.07, so neither route the
skill teaches was used more. Not pre-registered: runs that loaded the skill were +0.08
over their task's control mean, runs that did not +0.03; the loaded runs are not a random
subset of tasks.

**Reading.** On Haiku the skill raised recall a little and cost nothing more; half the
runs never opened it. The jobd skill loaded in 30 of 30 runs; here, when to load is the
weak link, so the skill's description is the next thing to test.
