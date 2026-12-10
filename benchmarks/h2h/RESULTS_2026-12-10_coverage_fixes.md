# Results: Haiku recall after the OpenAIRE, OSF and NeuroVault fixes, 2026-12-10

Not pre-registered; run with the design of `PREREG_2026-12-06_skill_description.md`. 30 runs
(10 round-5 tasks × 3 runs, dam arm), all valid, all `claude-haiku-5-5`, server at cdb8bcf
(OpenAIRE Graph v2 #383, `osf` source #384, `neurovault` source #385), shipped skill. Compared
across days with the 2026-12-08 control set (shipped skill, server f923b13), both scored on
this adjudication. Runs: `~/data-aggregator-mcp-artifacts/h2h/coverage-fixes-2026-12-10/runs`.
8 new entries, pooled without labels, were judged blind
(`round5/adjudication_coverage_2026-12-10.json`, `--prior` the 2026-12-08 file, prefix CF,
$0.53): 1 add naming a new V5 Zenodo honey NMR study (CFA1), 7 rejects (papers and two listed
near misses). None left pending.

| task | 12-08 control | 12-10 fixes |
|---|---|---|
| V1 | 0.61 | 0.50 |
| V2 | 0.44 | 0.48 |
| V3 | 0.17 | 0.33 |
| V4 | 0.64 | 0.59 |
| V5 | 0.74 | 0.73 |
| V6 | 0.60 | 0.47 |
| V7 | 0.60 | 0.63 |
| V8 | 0.50 | 0.58 |
| V9 | 0.39 | 0.38 |
| V10 | 0.44 | 0.44 |

**The new sources find their studies.** Ten key studies had no source (OSF: V3 S4, S5, S12,
S13, V4 S22, S23; NeuroVault: V3 S9, S10, S11, S14) and no run of any earlier sweep found one.
Here they were found 8 times: V3 S9 in 3 of 3 runs, S10 in 2, S11 in 1, V4 S22 and S23 in 1.
Every V3 run called `neurovault` and `osf`. V3 recall rose from 0.17 to 0.33.

**Mean recall does not move.** 0.51 and 0.51, +0.00 (95% CI −0.05 to +0.05); higher on 4
tasks, lower on 5, equal on 1 (V10); sign test p = 1.0. The gain sits in two of ten tasks, and three runs a
task do not separate it from swings elsewhere (V1 −0.11, V6 −0.13, tasks the change does not
touch). Precision 0.89 and 0.88, median tool calls 23.5 and 20.5, cost $4.64 and $3.71.
The sets ran two days apart, not randomized against each other.

**Reading.** Keep the sources. They turn studies no run could reach into studies Haiku finds;
measuring their effect on the mean needs more runs of V3 and V4, not of all ten tasks.
