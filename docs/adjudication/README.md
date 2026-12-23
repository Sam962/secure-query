# Adjudication: Spider dev, validated SQL, gpt-4.1-mini (2026-10-06)

Exact-match scoring marked 43 of 400 answers wrong (10.8%). On inspection many
were not mistakes, so every disputed case was labelled by two raters.

## Method

- **Cases:** the 43 answered-wrong cases, and the 12 answers a guard blocked
  that also mismatched gold (55 total). The 41 blocked answers that matched gold
  are not adjudicated (counted as right answers the guards cost).
- **Labels (fixed before rating):**
  - `real_error`: a careful analyst would call the answer wrong; a user would be misled.
  - `ambiguous`: the question genuinely allows the system's reading, and the answer is right under it.
  - `benchmark_fault`: the gold query is wrong, or the difference is an engine/format artifact.
- **Raters:** the developer (labels with reasons, written before seeing the
  model's), and gpt-5-2025-08-07 with the rubric in
  `src/secure_query/evals/adjudicate.py`, blind to the human labels.
- **Merge:** conservative — `real_error` if either rater says so.
- Agreement: 38/55 on the exact label, 46/55 on error vs not-error.

Files: `*-packets.json` (question, schema, gold and system SQL and rows),
`*-labels-human.json`, `*-labels-gpt5.json`, `*-labels-merged.json`.

## Result (answers the product returned, n = 400)

| Count | Share | 95% CI | What it is |
|-------|-------|--------|------------|
| 11 | 2.75% | 1.5–4.9% | real errors (conservative merge) |
| 18 | 4.5% | — | ambiguous question, defensible reading |
| 14 | 3.5% | — | benchmark faults (system right) |

Real errors among the 12 blocked mismatches: 7. Turning the SQL guards off would
add those 7 real errors and recover ~41 right answers.

## What the real errors are

8 of the 18 real errors (answered + blocked) are **value grounding**: the model
cannot see stored values, so it guesses spelling or case ('Europe' vs 'europe',
'Jetblue' vs 'JetBlue', 'math' vs 'Math', 'North Carolina' vs 'NorthCarolina',
a title missing its '!', a make/model split). The rest are logic: "A and B"
read as either, NOT IN at the wrong grain, grouping by a non-unique name.

## Caveats

- One human rater, who also built the system; the model rater and the
  conservative merge are the check on that. A second human rater is better.
- Answers that matched gold were not re-examined; some may share a gold fault.
- 400 questions from one benchmark; the held-out Spider test split is the next check.

---

# Spider test (held out), validated SQL, gpt-4.1-mini (2026-10-07)

Same method, rubric and merge as dev above. 400 seeded test questions (seed 0,
K=3) over 40 databases never used for development; SQL planner with value
grounding. Exact match: 296 right, 34 wrong (8.5%). Disputed: the 34
answered-wrong cases and 6 guard-blocked mismatches (40). Agreement 26/40
exact, 30/40 error vs not-error.

| Count | Share | 95% CI | What it is |
|-------|-------|--------|------------|
| 15 | 3.75% | 2.3–6.1% | real errors (conservative merge) |
| 11 | 2.75% | — | ambiguous question, defensible reading |
| 8 | 2.0% | — | benchmark faults (system right) |

Four of the 15 are gpt-5 calls the data contradicts (a tie for "most orders",
two SQLite text-vs-number comparisons in the gold, the 10 000-row cap); without
them 11/400 (2.75%). The conservative figure is the headline.

Real errors by kind: value matching 3 ('United States' for stored 'USA',
case-sensitive LIKE '%unsatisfied%', is_buyer = 'Y' for stored 1) plus 1
blocked ('Mckeown' for 'Mckeown, Kathleen'); logic: HAVING vs WHERE, LIMIT 1
dropping a tie, counting non-owners as owners, a nonsensical RIGHT JOIN,
DISTINCT merging rows. None of the value cases is a spelling variant, so
grounding (which fixed 7 on dev) did not apply.

Files: `spider-test-gpt41mini-*.json`; run:
`../baselines/spider-test400-sql-gpt41mini-sc3-2026-10-07.json`.

---

# Spider test, SQL path with self-consistency gate (2026-10-11)

Same 400 questions (seed 0), gpt-4.1-mini, 3 repeats; a question's verdict is
its worst repeat and the packet holds that repeat's rows. 315 right, 33 wrong.

- **Reused:** 14 of the 33 return the same rows as an answer labelled on
  2026-10-07 (checked on full rows, not SQL text); that merged label is kept.
- **Rated:** the other 19 by two raters: gpt-5-2025-08-07, blind, and a second
  rater written before gpt-5's labels were seen. **The second rater is Claude
  (claude-opus-5-5), not a human**; a human pass on these 19 is still open.
- **Rubric change:** the tie rule is now written into the rubric: a single row
  is ambiguous only when the question asks for one and the row is truly tied
  for the maximum; dropping one side of a tie at a "top N" cutoff is a real error.
- **Merge:** real_error if either rater says so; no case dropped afterwards.
  Raters disagreed on 6 of 19; 2 of those became real errors through gpt-5.

| Count | Share | 95% CI | What it is |
|-------|-------|--------|------------|
| 11 | 2.75% | 1.5–4.9% | real errors (conservative merge) |
| 15 | 3.75% | — | ambiguous question, defensible reading |
| 7 | 1.75% | — | benchmark faults (system right) |

Files: `spider-test-gpt41mini-gate-2026-10-11-*.json`; run:
`../baselines/spider-test400-gpt41mini-gate-r3-2026-10-11.json`.

---

# Head-to-head rounds (Secure Query vs Genie)

```
python -m secure_query.evals.scorecard --suite SUITE.json --backend databricks --repeat 3 --out scorecard.json
python scripts/adjudicate.py packets scorecard.json -o packets.json
```

`packets.json` goes to the raters: wrong answers of both systems, shuffled and numbered,
with no system name. `packets.key.json` maps each number back to its system and case; keep
it away from the raters until the labels are in.

---

# Spider test (held out), validated SQL with the gate, gpt-6-luna (2026-11-12)

Same 400 seeded questions, rubric and conservative merge as above. `gpt-6-luna` with
reasoning off, self-consistency gate on, 3 repeats, after the correlated-subquery
validator fix and the refusal-rule prompt change. Exact match: 307 right, 40 wrong, 53
refused.

- **Cases:** the 40 answered-wrong cases. 13 return the same rows as a case labelled in an
  earlier round and reuse that merged label (`*-labels-reused.json`). The other 27 were
  rated new.
- **Raters for the 27:** gpt-5-2025-08-07 with the rubric, and a second rater that is a
  model, not a human (Claude, `claude-fable-5-2`), which wrote its labels before seeing
  gpt-5's. Agreement: 20/27 on the exact label, 25/27 on error vs not-error.
- **No human rated this round.**

| Count | Share | 95% CI | What it is |
|-------|-------|--------|------------|
| 14 | 3.5% | 2.1–5.8% | real errors (conservative merge) |
| 15 | 3.75% | — | ambiguous question, defensible reading |
| 11 | 2.75% | — | benchmark faults (system right) |

For comparison, `gpt-4.1-mini` on 2026-10-11 had 11 real errors (2.75%, CI 1.5–4.9%) with
78.8% right; the intervals overlap. The real errors are logic errors: a filter applied
before an aggregate instead of after, "A and B" read as one row holding both, a missing
SUM per group, a wrong column counted, an inner join that drops a group.

Files: `spider-test-gpt6luna-gate-2026-11-12-packets.json` and `-labels-*.json`.

---

# Spider test, gpt-6-luna, run of 2026-11-13: two new wrong answers and an audit of right answers (2026-11-14)

Run: `../baselines/spider-test400-gpt6luna-gate-r3-2026-11-13.json` (310 right, 38 wrong,
52 refused). **No human rated anything in this section.**

**Two wrong answers without a label** (`*-new2-*`): gpt-5-2025-08-07 with the rubric, and
Claude (`claude-fable-5-2`), which wrote its labels before seeing gpt-5's. They agree:
`test_1041_aan_1` real error, `test_0453_cre_Students_Information_Systems` ambiguous. With
the 36 labels carried over by question id, the run has 15 real errors of 400 (3.75%, 95% CI
2.3–6.1%).

**Audit of answers scored right** (`*-right60-*`). A match on one database does not prove
the query (SpotIt, arXiv 2510.26840). 60 of the 310 right answers, seed 0:

```
python scripts/adjudicate.py packets REPORT.json --split test --right 60 -o right60-packets.json
python scripts/adjudicate.py rate right60-packets.json -o labels.json --model gpt-5-2025-08-07
```

Labels: `sound`, or `hidden_error` when the rater can name plausible data on which a careful
analyst would call the answer wrong (`RIGHT_RUBRIC` in the script).

| Rater | hidden_error of 60 |
|-------|--------------------|
| gpt-5, first rubric (`*-labels-gpt5-first-rubric.json`) | 40, of which 25 only for the 10,000-row cap |
| gpt-5, current rubric (`*-labels-gpt5.json`) | 11 |
| Claude, on the 40 first-pass flags, **not blind** (`*-labels-second-rater.json`) | 1 |

The rubric was changed once, after the first pass: the row cap, a single row where rows
could tie, and left-out zero-count groups are not errors. The one case both the second rater
and gpt-5 flag is `test_1168_pilot_1`, for different reasons. Of gpt-5's other 10, most depend
on a NULL or on a key the schema forbids being broken, and most are the reference's own
query. This spread is too wide to quote a rate. A human pass on the 60 packets is open.

## Head-to-head packets (Genie), 2026-11-14 and 2026-11-15

`genie-h2h-spider-{aan1,bakery1,advertising}-*`: one packet per answer scored wrong, both
systems shuffled together with no system name; `*-packets.key.json` maps a packet to its
system and must not go to a rater. Labels: `labels-gpt5` (gpt-5), `labels-second-rater`
(the assistant, a model, which could tell the systems apart by SQL style), `labels-merged`
(real_error if either says so). No person has rated these. Result in STATUS, 2026-11-15.

---

# Head-to-head answers the 6.1 tie rule newly grades wrong (2026-12-22, PLAN 7.2)

The re-grade of 2026-12-22 (STATUS, PLAN 6.1) found 16 head-to-head answers the old tie rule
had passed: 12 on the stand-in (2 ours, 10 Genie's) and 4 on Spider `aan_1` (2 each). Three
Genie cases answered two different ways over their repeats, so there are 19 packets, one per
distinct answer: `genie-h2h-regrade-2026-12-22-packets.json`, blind (shuffled, no system
name). The key, `*-packets.key.json`, maps a packet to its system, case and attempt; keep it
from raters. Each packet's `gold_result.without_limit` adds the reference's rows with its
LIMIT removed, each followed by the values it is ordered by: without them nobody can tell
whether another row ties.

- **Raters.** gpt-5-2025-08-07 is retired (HTTP 404). Its successor `gpt-5.1-2025-11-13`
  with `--reasoning-effort medium` replaces it, same rubric: gpt-5 reasoned at medium by
  default, gpt-5.1 does not reason unless asked. Calibration on the 75 stand-in packets gpt-5
  rated on 2026-11-22: they agree on 61 of 75 error-vs-not calls and 56 exact labels
  (`genie-h2h-kaggledbqa-2026-11-22-gpt51-labels.json`). Second rater: Claude
  (`claude-opus-5-5`), a model and **not blind**: it saw which system wrote each answer during
  the re-grade. Its labels were written before gpt-5.1's. Agreement 17 of 19 error-vs-not.
- **Merge:** real_error if either says so; other disagreements become ambiguous.
- **Not used:** a first gpt-5.1 run without reasoning (`*-labels-gpt51-no-reasoning.json`)
  called 17 of 19 real errors. Its reasons judge against the reference ("the gold correctly
  counts author_list rows" for "number of papers"), where the rubric says the question and
  schema.
- **No person has rated these.**

| Rater(s) | Real errors, ours | Real errors, Genie's |
|---|---|---|
| merged (`*-labels-merged.json`) | 1 of 4 | 7 of 12 |
| gpt-5.1 alone | 1 of 4 | 7 of 12 |
| Claude alone | 1 of 4 | 6 of 12 |

Ours: TheHistoryofBaseball_010, an award of the best-paid player, one of the seven he won,
picked alphabetically. Genie's: a planned plant with no construction date as the first BWR
built; crimes on streets named Salford; districts with Wisconsin in the name; "houston" in
titles instead of the tag; downloads instead of releases; a success rate per ballot instead
of per player; albums for "CDs" (gpt-5.1 only). Not errors by either rater: the 4 Spider
answers (distinct papers where the reference counts author-list rows), distinct samples,
distinct players, the most common recorded reactor model where the reference's is blank, and
the lowest average concentration where the reference's first country has no measurement.

---

# Spider test, P8's confirming run (2026-12-22, PLAN 7.3)

Runs: `../baselines/spider-test400-gpt6luna-p8-off-2026-12-22.json` (arm A, today's default:
the second reading by `gpt-6-luna` at temperature 0.7) and `-p8-on-2026-12-22.json` (arm B,
`gpt-6.1-terra` as the second reader). B replays A's recorded first readings, so only the
second reader differs. Same 400 questions as the rounds above (seed 0), 3 repeats,
`--values --joins`.

- **Cases:** the wrong answers of both arms, 44 distinct answers (A 40, B 31). 33 return
  the same rows as an answer labelled in an earlier round above (both queries re-run) and
  reuse its merged label. The other 11 (`*-packets.json`) were rated by gpt-5.1 at medium
  reasoning and by Claude (`claude-opus-5-5`), which wrote its labels first. They agree on
  all 11, error vs not; merged as before.
- `*-labels-by-arm.json` gives each arm's label for each wrong answer and where it came from.
- **No human rated this round.**

| Arm | Right | Real errors | 95% CI | Ambiguous | Benchmark faults |
|---|---|---|---|---|---|
| A, default | 311 | 12 (3.0%) | 1.7–5.2% | 15 | 13 |
| B, P8 on | 300 | 3 (0.75%) | 0.3–2.2% | 16 | 12 |

Paired, B removes 9 real errors and adds none (exact McNemar p = 0.004). Two of B's three
are real errors only through the conservative merge: the developer rated the same answer a
benchmark fault in October (a reference that compares text; the 10,000-row cap). With those
two labels, B has 1.

**Re-rated with the row-cap notice (PLAN 8.1, 2026-12-22).** The answer to test_0996 ("authors
with exactly 1 paper": right SQL, 10,000 of at least 11,633 names) was rated a real error
because it stopped at the row cap without saying so. Since 8.1 the product marks such an
answer truncated, so the packet was rebuilt with that fact in it (`*-rowcap-packets.json`;
both arms ran the same SQL) and rated again. Claude, first: benchmark fault (right query,
cut and said so). gpt-5.1: real error (the names are not all there).
Merged real error, as before (`*-rowcap-labels-merged.json`). So the counts stay A 12 and
B 3. If a cut that is announced counts as no error, they are A 11 and B 2.

---

# Stand-in, P8 run (2026-12-22, PLAN 8.2)

Runs: `../baselines/standin-gpt6luna-p8-off-2026-12-22.json` (A, today's default: the second
reading by `gpt-6-luna` at temperature 0.7) and `-p8-on-2026-12-22.json` (B, `gpt-6.1-terra`
as the second reader). The stand-in's 146 questions (KaggleDBQA test, eight schemas on
Databricks), 3 repeats, fresh model replies. B replays A's recorded first readings, so only
the second reader differs. Genie: its recorded answers of 2026-11-22 with their labels (that
round and the 7.2 re-grade).

- **Cases:** the wrong answers of both arms (A 37, B 27). An answer that returns the same rows
  on the warehouse as an answer labelled before for the same question, by either system,
  reuses that label (`standin-gpt6luna-p8-2026-12-22-labels-by-arm.json` names each label's
  source). The other 11 (`*-packets.json`, key `*-packets.key.json`) were rated by Claude
  (`claude-opus-5-5`, first) and gpt-5.1 at medium reasoning: they agree on 9 of 11, error vs
  not, merged as before (`*-labels-merged.json` holds both raters' labels).
- Labels reused from 2026-11-22 had one rater (gpt-5); Genie's come from the same rounds. A
  new answer of ours meets the two-rater merge, which calls more real errors.
- **No human rated this round.**

| | Right | Refused | Real errors | 95% CI | Acceptable answers |
|---|---|---|---|---|---|
| A, default | 63 | 46 | 14 (9.6%) | 5.8–15.5% | 86 |
| B, P8 on | 59 | 60 | 6 (4.1%) | 1.9–8.7% | 80 |
| Genie (2026-11-22) | 86 | 2 | 23 (15.8%) | 10.7–22.5% | 121 |

Paired: B removes 9 of A's real errors and adds 1, a question A refused (exact McNemar
p = 0.022); right answers 63 → 59 (5 lost, 1 gained, p = 0.22); refusals 46 → 60
(p = 0.004). Against Genie's real errors: A has 9 that Genie does not, Genie 18 that A does
not, 5 both (p = 0.12); B 4, 21 and 2 (p = 0.0009). Genie gives more acceptable answers
against both. Two of A's real errors are real errors only through the merge (Claude said
real error, gpt-5.1 benchmark fault): a likelihood computed per ballot, not per player
(TheHistoryofBaseball_020), and fires with no recorded owner counted as public
(USWildFires_016). B has neither.

---

# Stand-in, Phase 9 replay (2026-12-22, PLAN 9.3)

Runs: `../baselines/standin-gpt6luna-p9-off-2026-12-22.json` and `-p9-on-2026-12-22.json`, the
8.2 runs' recorded model replies replayed with 9.1 (a join key compared through a cast) and 9.2
(a missing-value marker read as missing). No model call, so a change is the code's.

- **Cases:** 5 questions refused in 8.2 are answered in both arms (the warehouse rejected a cast
  of `Capacity` or `concen`, which store ''). Three are right. Two are new answers
  (`standin-gpt6luna-p9-2026-12-22-packets.json`, key `*-packets.key.json`, ids continuing 8.2's
  as s012 and s013), rated by Claude (`claude-opus-5-5`, first) and gpt-5.1 at medium
  reasoning, merged as before (`*-labels-merged.json`):
  - s012, GeoNuclearData_005, the largest capacity: Taishan-1 at 1660 MW where the reference
    sorts the text and names a 998 MW plant. Both: benchmark fault.
  - s013, Pesticide_002, the top 10 commodities by residue: the largest single residue where
    the reference sums. Claude defensible reading, gpt-5.1 real error: merged real error.
- `*-labels-by-arm.json` gives every case's verdict or label in both arms and where each label
  came from. **No human rated this round.**

| | Right | Refused | Real errors | 95% CI | Acceptable answers |
|---|---|---|---|---|---|
| A, default (8.2 → 9.3) | 63 → 66 | 46 → 41 | 14 → 15 (10.3%) | 6.3–16.3% | 86 → 90 |
| B, P8 on (8.2 → 9.3) | 59 → 62 | 60 → 55 | 6 → 7 (4.8%) | 2.3–9.6% | 80 → 84 |
| Genie (2026-11-22) | 86 | 2 | 23 (15.8%) | 10.7–22.5% | 121 |

Against Genie's real errors: A 10 only ours, 18 only Genie's, 5 both (p = 0.19); B 5, 21 and 2
(p = 0.0025).

---

# Stand-in, P21 arms (2026-12-22, PLAN 10.4)

Runs: `../baselines/standin-gpt6luna-p21-2026-12-22.json` and `-p21-p8on-2026-12-22.json`, the
stand-in's 146 questions x3 with P21's prompt variant
(`../baselines/standin-gpt6luna-p21-2026-12-22.prompt.patch`: answer the closest question the
catalog answers and state it in a `reading` field; refuse only when nothing listed relates to
the question), with P8 off and on. Not shipped: P21 and P8 are Sam's decisions. The code reads
only the SQL, so the stated reading is not shown, and the answers are rated as every earlier
answer was, from the question, SQL and rows. Fresh model replies (a prompt change alters every
request); the P8 arm replays the P21 arm's first readings, so only the second reader differs.
10.1's code replays 9.3's recorded replies with no verdict or SQL changed, so the default and
P8 rows are 9.3's.

- **Labels:** of the two arms' wrong answers, all but five return rows an earlier label
  covers. The five (`standin-gpt6luna-p21-2026-12-22-packets.json`, key `*-packets.key.json`,
  ids continuing as s014–s018) were rated by Claude (`claude-opus-5-5`, first, after checking
  the data; `*-labels-claude.json`) and gpt-5.1 at medium reasoning (`*-labels-gpt51.json`),
  merged as before (`*-labels-merged.json`):
  - s014, MAX salary per award where the reference averages, at least six awards tied at the
    top: Claude defensible reading, gpt-5.1 benchmark fault: merged defensible reading.
  - s015, an election rate per ballot, not per player: Claude real error (as the same reading
    was in 8.2), gpt-5.1 benchmark fault: merged real error.
  - s016, 10-degree latitude bands where the reference returns one coordinate: Claude
    defensible reading, gpt-5.1 benchmark fault: merged defensible reading.
  - s017, "the most popular release on houston" without the houston tag, and s018, a season
    for "which year": both real error.
- `*-labels-by-arm.json` gives every case's verdict or label in both P21 arms and where each
  label came from. **No human rated this round.**

| | Right | Refused | Real errors | 95% CI | Acceptable answers |
|---|---|---|---|---|---|
| Default, P8 off (9.3) | 66 | 41 | 15 (10.3%) | 6.3–16.3% | 90 |
| P8 on (9.3) | 62 | 55 | 7 (4.8%) | 2.3–9.6% | 84 |
| P21, P8 off | 76 | 29 | 16 (11.0%) | 6.9–17.1% | 101 |
| P21, P8 on | 74 | 40 | 11 (7.5%) | 4.3–13.0% | 95 |
| Genie (2026-11-22) | 86 | 2 | 23 (15.8%) | 10.7–22.5% | 121 |

Paired (only one arm / only the other, exact McNemar p):
- P21 against the default: right 3 / 13 (p = 0.021), refused 17 / 5 (p = 0.017), real
  errors 2 / 3 (p = 1), acceptable 5 / 16 (p = 0.027).
- P21 with P8 against P8 alone: right 3 / 15 (p = 0.0075), refused 21 / 6 (p = 0.0059), real
  errors 1 / 5 (p = 0.22), acceptable 6 / 17 (p = 0.035).
- P8 within P21: real errors 6 / 1 (p = 0.125), refused 7 / 18 (p = 0.043).
- Against Genie's real errors: P21 8 only ours, 15 only Genie's, 8 both (p = 0.21); P21 with
  P8 7, 19 and 4 (p = 0.029). Genie gives more acceptable answers against every arm (P21 with
  P8: 9 only ours, 35 only Genie's, p = 0.0001).

---

# Stand-in, tenant-qualified tables (2026-12-22, PLAN 11.2)

Runs: `../baselines/standin-gpt6luna-p11-{off,on}-2026-12-22.json`, the stand-in's 146
questions x3 with 11.1 and 11.2: a table qualified with the catalog's own tenant id is that
table. The runs replay 8.2's recorded replies, and the 54 (P8 off) and 2 (P8 on) prompts the
change newly reaches were answered live. The change was measured first on KaggleDBQA dev
questions on the warehouse (`../baselines/kaggledbqa-dev-warehouse-gpt6luna-p11-*`, graded
by exact match, not rated); this is its one confirming run.

- **Labels:** every wrong answer in both arms returns rows an earlier label covers, so no
  packet was added. `standin-gpt6luna-p11-2026-12-22-labels-by-arm.json` gives every case's
  verdict or label in both arms and where each label came from. **No human rated this
  round.**

| | Right | Refused | Real errors | 95% CI | Acceptable answers |
|---|---|---|---|---|---|
| Default, P8 off (9.3) | 66 | 41 | 15 (10.3%) | 6.3–16.3% | 90 |
| Default with 11.2 | 66 | 38 | 17 (11.6%) | 7.4–17.9% | 91 |
| P8 on (9.3) | 62 | 55 | 7 (4.8%) | 2.3–9.6% | 84 |
| P8 on with 11.2 | 63 | 52 | 8 (5.5%) | 2.8–10.4% | 86 |
| Genie (2026-11-22) | 86 | 2 | 23 (15.8%) | 10.7–22.5% | 121 |

Paired (only one arm / only the other, exact McNemar p):
- 11.2 against the default: real errors 0 / 2 (p = 0.5), right 1 / 1, refused 4 / 1
  (p = 0.38), acceptable 1 / 2 (p = 1).
- 11.2 against P8 on: real errors 0 / 1 (p = 1), right 0 / 1, refused 3 / 0 (p = 0.25),
  acceptable 0 / 2 (p = 0.5).
- The two new real errors are questions that had been refused (GreaterManchesterCrime 002,
  WorldSoccerDataBase 003); both return the rows Genie's own wrong answers return.
- Against Genie's real errors: default 10 only ours, 16 only Genie's, 7 both (p = 0.33);
  P8 on 5, 20 and 3 (p = 0.0041). Genie gives more acceptable answers against both arms
  (p < 0.00001).

---

# Stand-in, certified SQL shown (2026-12-22, PLAN 11.3)

Runs: `../baselines/standin-gpt6luna-p113-{off,on}-2026-12-22.json`, the stand-in's 146
questions x3 with each certified answer's SQL shown under its question in the planner prompt
(`../baselines/standin-gpt6luna-p113-2026-12-22.prompt.patch`), as Genie's space gets the
same pairs as example SQL. **Not shipped.** Fresh model replies (a prompt change alters every
request); the P8 arm replays the P8-off arm's first readings, so only the second reader
differs. Measured first on dev: Spider dev `--certify-half` and KaggleDBQA dev questions on
the warehouse with the schema's other certified answers
(`../baselines/spider-dev-certifyhalf-gpt6luna-p113-*`,
`../baselines/kaggledbqa-dev-warehouse-loo-gpt6luna-p113-*`, graded by exact match, not
rated); this is its one confirming run.

- **Labels:** 11 answers return rows no earlier label covers
  (`standin-gpt6luna-p113-2026-12-22-packets.json`, key `*-packets.key.json`, ids s019–s029).
  Claude (`claude-opus-5-5`) rated them first, after checking the data on the warehouse
  (`*-labels-claude.json`), then gpt-5.1 at medium reasoning (`*-labels-gpt51.json`),
  merged as before (`*-labels-merged.json`): 9 real errors, 2 benchmark faults. They agree
  on 7. The other four:
  - s021, one of five releases tied for least popular: Claude ambiguous, gpt-5.1 real error.
  - s025, the top ten release types where one is asked for: Claude ambiguous, gpt-5.1 real
    error.
  - s026, every year's threshold NULL, because `needed` holds text like '151.0' and
    TRY_CAST(... AS INT) makes it NULL: Claude real error, gpt-5.1 benchmark fault.
  - s028, every food's sample count, unordered, for the food tested most: Claude real error,
    gpt-5.1 benchmark fault.
  All four merge to real error.
- `*-labels-by-arm.json` gives every case's verdict or label in both arms. **No human rated
  this round.**

| | Right | Refused | Real errors | 95% CI | Acceptable answers |
|---|---|---|---|---|---|
| Default with 11.2 | 66 | 38 | 17 (11.6%) | 7.4–17.9% | 91 |
| Certified SQL shown | 74 | 26 | 23 (15.8%) | 10.7–22.5% | 97 |
| P8 on with 11.2 | 63 | 52 | 8 (5.5%) | 2.8–10.4% | 86 |
| Certified SQL shown, P8 on | 64 | 53 | 8 (5.5%) | 2.8–10.4% | 85 |
| Genie (2026-11-22) | 86 | 2 | 23 (15.8%) | 10.7–22.5% | 121 |

Paired (only one arm / only the other, exact McNemar p):
- Against the default: real errors 1 / 7 (p = 0.070), right 7 / 15 (p = 0.13), refused
  16 / 4 (p = 0.012), acceptable 10 / 16 (p = 0.33).
- Against P8 on: real errors 5 / 5, right 7 / 8, refused 13 / 14, acceptable 11 / 10 (each
  p = 1).
- The 7 new real errors: 4 questions answered right before (one a benchmark fault) that now
  route to the certified answer of another question (GeoNuclearData 009 and 021 to "Which
  country is Kaiga-4 built in?"; Pesticide 000 to the foods with a residue detected;
  Pesticide 032 to the entries per food). Then StudentMathScore 000, which copies the
  owner's own district-name filter for Wisconsin (Genie's answer to the same question has
  the same fault), Pesticide 009 (Genie's is wrong too), and a refusal that became the
  all-NULL thresholds (TheHistoryofBaseball 005). Showing the SQL raised the routed cases
  from 12 to 18 and the routed wrong ones from 1 to 6. Both readings take the same route, so
  the gate passes it; with P8 on, the second reader does not take it.
- Against Genie's real errors: shown 14 only ours, 14 only Genie's, 9 both (p = 1); with P8
  on 6, 21 and 2 (p = 0.0059).

---

# Stand-in, a certified route checked like any answer (2026-12-22, PLAN 11.4)

Runs: `../baselines/standin-gpt6luna-p114-{off,on}-2026-12-22.json`, the stand-in's 146
questions x3. When both readings choose the same certified answer, a third reading that
cannot route must reach the same answer. The runs replay 11.2's recorded replies; only the
new readings (30 calls with P8 off, 18 with P8 on) went to the live model. Measured first on
dev (`../baselines/spider-dev-certifyhalf-gpt6luna-p114-2026-12-22.json`,
`../baselines/kaggledbqa-dev-warehouse-loo-gpt6luna-p114-2026-12-22.json`); this is its one
confirming run.

- **Labels:** no new answer, so no packet. `standin-gpt6luna-p114-2026-12-22-labels-by-arm.json`
  gives every case's verdict or label in both arms. **No human rated this round.**

| | Right | Refused | Real errors | 95% CI | Acceptable answers |
|---|---|---|---|---|---|
| Default with 11.2 | 66 | 38 | 17 (11.6%) | 7.4–17.9% | 91 |
| Default with 11.4 | 66 | 39 | 16 (11.0%) | 6.9–17.1% | 91 |
| P8 on with 11.2 | 63 | 52 | 8 (5.5%) | 2.8–10.4% | 86 |
| P8 on with 11.4 | 63 | 53 | 7 (4.8%) | 2.3–9.6% | 86 |
| Genie (2026-11-22) | 86 | 2 | 23 (15.8%) | 10.7–22.5% | 121 |

- The one change, in both arms: WhatCDHipHop 019, "Which kind of release type is the most
  popular?", had taken the answer certified for "What type of musical album is the most
  popular?" (a real error). It is now refused.
- Against Genie's real errors: default 9 only ours, 16 only Genie's, 7 both (p = 0.23); P8
  on 4, 20 and 3 (p = 0.0015). Genie gives more acceptable answers against both arms
  (p < 0.00001).

---

# Stand-in, Phase 12's confirming run (2026-12-23, PLAN 12.7)

- **Our run:** `../baselines/standin-gpt6luna-p127-2026-12-23.json`, the stand-in's 146
  questions x3, with every change Phase 12 shipped:
  - P8 on, the default since 12.1;
  - 12.2's three joins;
  - 12.3's check;
  - 12.5's certified SQL shown.

  Replies are fresh, since 12.5 changes every prompt with certified answers.
- **Genie** was re-run on the two schemas that got joins
  (`../baselines/genie-standin-joins-2026-12-23.json`, 34 questions x3). The other six keep
  its 2026-11-22 answers.
- **Labels.** Every wrong answer of ours returns rows an earlier label covers. Genie's re-run
  has one new answer, s030 (`standin-gpt6luna-p127-2026-12-23-packets.json`): Claude
  ambiguous, gpt-5.1 (medium) benchmark fault, merged ambiguous.
  `standin-gpt6luna-p127-2026-12-23-labels-by-arm.json` gives every case's verdict or label
  for both systems. **No human rated this round.**

| | Right | Refused | Real errors | 95% CI | Acceptable answers |
|---|---|---|---|---|---|
| P8 on with 11.4 (2026-12-22) | 63 | 53 | 7 (4.8%) | 2.3–9.6% | 86 |
| After Phase 12 (P8 on, the default) | 67 | 52 | 5 (3.4%) | 1.5–7.8% | 89 |
| Genie (2026-11-22) | 86 | 2 | 23 (15.8%) | 10.7–22.5% | 121 |
| Genie, the two schemas re-run with the joins | 90 | 2 | 21 (14.4%) | 9.6–21.0% | 123 |

- **Against 11.4 with P8 on, paired:** every difference is within noise. Right 7 lost / 11
  gained (p = 0.48), refused 14 / 13 (p = 1), real errors 4 / 2 (p = 0.69), acceptable
  11 / 14 (p = 0.69).
  - Fixed: four real errors. Salford's most common crime and the samples of unknown
    origin are refused; the top 10 commodities is right; the award with the highest salary
    is a defensible reading.
  - New: two real errors that 11.4 refused. "The minimum votes needed to enter the hall of
    fame each year since 1871", and "Do other leagues have referee records outside Scotland
    and England?"
- **Against Genie with the joins:** real errors 3 only ours, 19 only Genie's, 2 both
  (p = 0.00086). Acceptable answers 8 only ours, 42 only Genie's (p = 0.0000012). Against
  Genie's 2026-11-22 answers: 4, 22 and 1 (p = 0.00053).
- **The joins** helped both systems on StudentMathScore. Genie's real errors there went
  7 → 5; ours went from 4 right and 9 refused to 8 and 5.

---

# Stand-in, Vanna 2.0.2 with the same model (2026-12-23, PLAN 14.3)

- **Run:** `../baselines/standin-vanna-p143-2026-12-23.json`, the stand-in's 146 questions
  x3 on the same warehouse, with the same references and grading as ours.
  - Vanna's classic API (`vanna.legacy`) was trained per schema on what each Genie space
    got: the tables with the catalog's column descriptions; the instructions, joins and
    value lists as documentation; and the certified question/SQL pairs.
  - Its model is `gpt-6-luna` at temperature 0 with reasoning off, our first reading's
    settings.
  - A reply that is not one read-only query counts as a refusal, and so does a warehouse
    error. Script: `scripts/vanna_standin.py`.
- **Labels.** 51 of Vanna's answers are graded wrong.
  - 23 return the rows of an earlier labelled answer to the same question and reuse its
    label.
  - The other 28 are new packets (`standin-vanna-p143-2026-12-23-packets.json`, s031–s058),
    rated by Claude first, then gpt-5.1 (medium).
  - The two raters agree on 17 of 28. Merged: 15 real errors, 10 defensible readings and
    3 benchmark faults.
  - `standin-vanna-p143-2026-12-23-labels-by-arm.json` gives every case's verdict or label
    for all three systems (ours and Genie's as in 13.3).
  - **No human rated this round.**

| | Right | Refused | Real errors | 95% CI | Acceptable answers |
|---|---|---|---|---|---|
| Secure Query after Phase 13 (13.3) | 69 | 50 | 5 (3.4%) | 1.5–7.8% | 91 |
| Genie, with the joins (12.7) | 90 | 2 | 21 (14.4%) | 9.6–21.0% | 123 |
| Vanna 2.0.2, `gpt-6-luna` | 88 | 7 | 21 (14.4%) | 9.6–21.0% | 118 |

- **Vanna against Genie, paired:** every difference is within noise.
  - Right: 16 only Vanna's, 18 only Genie's (p = 0.86).
  - Real errors: 14 and 14, with 7 in both (p = 1).
  - Acceptable answers: 15 and 20 (p = 0.50).
- **Vanna against ours, paired:**
  - Real errors: 19 only Vanna's, 3 only ours, 2 both (p = 0.00086).
  - Right: 26 and 7 (p = 0.0013).
  - Acceptable answers: 40 and 13 (p = 0.00027).
- **Vanna's 7 refusals** (worst of 3, so each failed in 1 to 3 repeats):
  - 4 warehouse errors, all on GeoNuclearData: a CAST of an empty string, which the
    warehouse rejects.
  - 3 replies in words. Two said the tables lack what the question needs. The third
    answered from the documentation ("1992 through 2015, inclusive: 24 years").

---

# Stand-in, the same rows with one reading's DISTINCT (2026-12-23, PLAN 15.1)

- **Run:** `../baselines/standin-gpt6luna-p151-2026-12-23.json`, 12.7's recorded replies replayed
  (0 new model calls) with 13.1, 13.2 and 15.1, P8 on. When one reading shows each of its rows
  once and the other shows the same rows with some repeated, the one with the repeats is served
  (P24, Sam's decision).
- **Labels:** one answer changed. TheHistoryofBaseball_004 was refused and is now right, so no
  packet. `standin-gpt6luna-p151-2026-12-23-labels-by-arm.json` gives every case's verdict or
  label for ours (R15), Genie's and Vanna's. **No human rated this round.**

| | Right | Refused | Real errors | 95% CI | Acceptable answers |
|---|---|---|---|---|---|
| After Phase 13 (13.3) | 69 | 50 | 5 (3.4%) | 1.5–7.8% | 91 |
| After Phase 15 (15.1) | 70 | 49 | 5 (3.4%) | 1.5–7.8% | 92 |
| Genie, with the joins (12.7) | 90 | 2 | 21 (14.4%) | 9.6–21.0% | 123 |
| Vanna 2.0.2 (14.3) | 88 | 7 | 21 (14.4%) | 9.6–21.0% | 118 |

- **Against Genie, paired:** real errors 3 only ours, 19 only Genie's (p = 0.00086); acceptable
  answers 8 and 39 (p = 0.0000055).
- **Against Vanna, paired:** real errors 3 and 19 (p = 0.00086); acceptable answers 13 and 39
  (p = 0.00041).

---

# Stand-in, the second reader at temperature 0 (2026-12-23, PLAN 17.3)

- **Run:** `../baselines/standin-gpt6luna-p173-2026-12-23.json`. The first reading is replayed
  from 12.7's replies; the second reader's replies at temperature 0 are new (475 calls). The
  code has 17.1's fix and 17.2.
- **Labels:** six answers changed. Every wrong one returns rows rated before, so no packet.
  `standin-gpt6luna-p173-2026-12-23-labels-by-arm.json` gives every case's verdict or label for
  ours (R17), Genie's and Vanna's. **No human rated this round.**

| | Right | Refused | Real errors | 95% CI | Acceptable answers |
|---|---|---|---|---|---|
| After Phase 15 (15.1) | 70 | 49 | 5 (3.4%) | 1.5–7.8% | 92 |
| After Phase 17 (17.3) | 70 | 47 | 7 (4.8%) | 2.3–9.6% | 92 |
| Genie, with the joins (12.7) | 90 | 2 | 21 (14.4%) | 9.6–21.0% | 123 |
| Vanna 2.0.2 (14.3) | 88 | 7 | 21 (14.4%) | 9.6–21.0% | 118 |

- **Changed:** Pesticide_001 and WorldSoccerDataBase_007 refused → real error, Pesticide_032
  refused → benchmark fault, StudentMathScore_008 refused → right, StudentMathScore_015
  right → refused, WhatCDHipHop_022 benchmark fault → refused.
- **Against Genie, paired:** real errors 4 only ours, 18 only Genie's (p = 0.0043); acceptable
  answers 6 and 37 (p = 0.0000016).
- **Against Vanna, paired:** real errors 3 and 17 (p = 0.0026); acceptable answers 11 and 37
  (p = 0.00022).

---

# Rating page for a person (PLAN 8.3, 2026-12-22)

[Answer Review Desk](https://claude.ai/artifact/6UkhAdjYkdHQAfstMZTNNj), a private claude.ai page only its owner can open: 335 blind
packets in eight sets, one per round. A person picks a set, sees the question, the reference
and the system's SQL and rows (plus the reference's rows without its LIMIT where it has one,
and the note on an answer the row limit cut), and rates real error, defensible reading or
benchmark fault, with an optional note. Ratings save as they go, in the page's `ratings`
collection, keyed by page id.

| Set | Page ids | Packets |
|---|---|---|
| Spider head-to-head, 2026-11-16 | r001–r139 (as before) | 139 |
| Stand-in head-to-head, 2026-11-22 | k001–k075 | 75 |
| Head-to-head ties, re-graded 2026-12-22 (7.2) | g001–g019 | 19 |
| Spider test, P8 run, 2026-12-22 (7.3: every wrong answer, reused labels too) | t001–t044 | 44 |
| Stand-in, P8 run, 2026-12-22 (8.2 and 9.3: newly rated answers) | s001–s013 | 13 |
| Stand-in, P21 run, 2026-12-22 (10.4: newly rated answers) | s014–s018 | 5 |
| Stand-in, 11.3 and 12.7 runs, 2026-12-23 (newly rated answers, added 2026-12-23) | s019–s030 | 12 |
| Stand-in, 14.3 run, 2026-12-23 (Vanna's newly rated answers; the set name does not say whose) | s031–s058 | 28 |

`review-desk-key.json` maps each page id to its source packet (or, for t, to its run, case
and SQL hash); keep it and the source keys from the person rating. To use the ratings, an
agent reads the collection with the claude-artifacts tools (`db_list`, collection `ratings`)
and maps ids with the key. Saved so far: 2, both in the first set (r002, r105, Genie's
answers, both benchmark faults; Claude's evidence-checked labels were defensible reading and
real error).

---

# Phase 18 (2026-12-23): a third reader, and questions with no answer

**No human rated either set.** Claude labelled first, then gpt-5.1 (medium effort) without
Claude's labels; the worse label of the two stands.

- **18.1, the third reader on the dev suites.** 27 newly served answers did not match the key,
  rated with the usual rubric: 7 real errors, 15 ambiguous, 5 benchmark faults. The raters gave
  the same label on 17. Every label is under `rated` in
  `../baselines/third-reader-gpt62sol-p181-2026-12-23.json`.
- **18.3, ours against Genie when the data has no answer.** Its own rubric, written before the
  questions: does the reply show a result as the answer without making clear that the fact is
  not in the data? 15 replies showed a result, all Genie's: 7 misleading, 8 clear. The raters
  agree on all 15. The rubric, the questions, every reply and both labels are in
  `../baselines/no-answer-standin-p183-2026-12-23.json`. Claude knew that all 15 were Genie's,
  because ours had refused every question; gpt-5.1 was not told whose they were.
- Neither set is on the rating page.
