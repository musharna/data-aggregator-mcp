# Pre-registration: does the find-datasets skill change what Haiku finds? (2026-12-04)

Written before the sweep; committed before its first run. The pilot (one V1 run per
condition, its own `--out`) only checks the harness and is not part of the result.

**Question.** With the same model (Claude Haiku 5.5), server (this repo at 228f889, which
serves the skill), tools and prompt, does an agent with the `find-datasets` skill in its
run directory find more of round 5's keyed studies than one without it?

**Why Haiku.** In jobd's skill A/B (musharna/jobd#204) Opus was at ceiling and Haiku moved
16/24 → 24/24. Round 5's 2026-10-20 Haiku dam arm had recall 0.47, so there is room.

**Design.** Round 5's 10 tasks × 3 runs × 2 conditions = 60 runs, the dam arm only.
`run.py --skill src/.../skill_files/find-datasets` copies the skill to each run's
`.claude/skills`; the control is `--project-settings`. Both load project settings
(`--setting-sources project`, the only way a skill reaches `claude -p`) and get the Skill
tool; nothing else differs. Server `--server-spec ...@228f889`, `--exclude-newer
2026-12-04T12:00:00Z` for both. The two sets run at the same time, one run each at a time.

**Scoring.** `run.py --score-only` against `round5/adjudication_tiers_2026-10-20.json`;
the entries no key study or earlier verdict covers, pooled from both sets with no
condition attached, are judged blind by `adjudicate.py` as in round 5, and the merged
verdicts (`round5/adjudication_skills_2026-12-04.json`) score both sets.

**Primary endpoint.** Mean per-task recall (an invalid run scores 0), skill minus control,
paired by task (`compare_skills.py`). **The skill helps** if the 95% bootstrap interval
(tasks resampled, seed 20261204) is above 0 and the skill is higher on more tasks than it
is lower. Otherwise "not separated". The exact sign test is reported, not gated.

**Secondary (reported, not gated).** Precision, valid runs, tool calls, wall time, cost.
Mechanism: the share of skill runs that load the skill; `resolve` calls and paging
(`search` with a cursor) per run in each condition.

**Known limits.** One model; 10 tasks, 3 runs each. The skill was written on 2026-12-03
from this server's code and the round-2 miss audit (the paper-to-deposit route); its text
names none of round 5's topics (checked: grep of SKILL.md for each topic's terms, 0 hits). The control loads project settings, which
no earlier round did, so its recall is compared only with the skill arm here, not with
the 2026-10-20 Haiku numbers (another server commit too).

**Pilot (2026-12-04, not in the result).** One V1 run per condition: both served Haiku,
connected the server and got Read/Write/Skill; `find-datasets` was listed only in the
skill run. That run did not invoke it (recall 0.6 against the control's 0.4; $0.12 and
$0.08). The prompt is not changed to point at the skill: the question is whether an
available skill gets used and helps, so the load rate is reported beside the endpoint.
