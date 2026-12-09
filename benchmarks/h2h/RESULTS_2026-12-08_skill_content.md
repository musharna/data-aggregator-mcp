# Results: query-shape advice in the find-datasets skill on Haiku, 2026-12-08

Not pre-registered; run with the design of `PREREG_2026-12-06_skill_description.md`. 60 runs
(10 round-5 tasks × 3 runs × 2 sets, dam arm), all valid, all `claude-haiku-5-5`, server at
f923b13 (archive-name source aliases, #376), usage gate raised to `--stop-at 0.98`.
Control: the shipped skill (`skill_variants/desc-v2`). Skill: `skill_variants/content-v3`,
the same text plus two bullets: search a group through its member genera, and cross every
organism with every method. Runs: `~/data-aggregator-mcp-artifacts/h2h/skill-content-2026-12-08/{control,skill}`.
20 new entries (19 records: `zenodo:24931449` was pooled under two spellings), pooled
without labels, were judged blind (`round5/adjudication_content_2026-12-08.json`, `--prior`
the 2026-12-06 file, prefix SC, $0.83): 5 adds naming two new V5 Zenodo honey studies,
3 aliases, 12 rejects. None left pending. Two records an October adjudication rejected under
one spelling were kept by later sweeps under another (`SKA2`, `SDB1`); the stale rejects are
dropped from the 2026-12-04, 2026-12-06 and this file, which changes no score in the three
sweeps (the scorer already let the kept verdict win).

| task | control | skill |
|---|---|---|
| V1 | 0.61 | 0.39 |
| V2 | 0.44 | 0.66 |
| V3 | 0.17 | 0.12 |
| V4 | 0.64 | 0.57 |
| V5 | 0.77 | 0.79 |
| V6 | 0.60 | 0.58 |
| V7 | 0.60 | 0.80 |
| V8 | 0.50 | 0.46 |
| V9 | 0.39 | 0.38 |
| V10 | 0.44 | 0.44 |

**The new bullets do not raise recall.** Mean 0.52 and 0.52, +0.00 (95% CI −0.07 to +0.08);
higher on 3 tasks, lower on 6; sign test p = 0.51. Both sets loaded the skill in 30 of 30
runs. Precision 0.89 and 0.89, median tool calls 23.5 and 23.5, cost $4.64 and $4.95.

**They change behavior only on the task they describe.** On V2 (cnidarian chromatin) search
queries per run rose from 22.7 to 37 and recall from 0.44 to 0.66; elsewhere query counts
barely moved. Control runs already crossed genera with assays (`Acropora ATAC-seq`,
`Hydra ChIP-seq`), so the advice mostly made the agent more thorough where it was already
pointed.

**Exploratory: the server fix.** The shipped skill on Haiku, scored against this
adjudication, recalled 0.45 on server 228f889 (2026-12-07 skill set) and 0.52 on f923b13
(this control set): +0.07 (95% CI +0.03 to +0.10 over tasks), higher on 8 of 10. Runs with
an `unknown source` error fell from 13 of 30 to 0. The two sets ran a day apart, not
randomized against each other.

**Reading.** Keep the shipped skill text. The recall gain came from accepting archive names
as sources, not from query advice.
