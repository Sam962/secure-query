# Status

**Updated:** 2026-12-30 · Tasks and rules: [PLAN.md](PLAN.md)

**In one line:** the product misleads far less often than Databricks Genie, and answers fewer
questions right. It has **not** passed its own test against Genie, because it refuses too much.

## The test that counts: FAA data, rated by a person

123 questions on real FAA data, three tries each, the worst try counts. The pass mark was set
before either product was asked. Run 2026-12-25; Sam rated the answers without being told which
product gave them.

| | Ours | Genie |
|---|---|---|
| Right | 68 | **88** |
| Misleading | **1** | 26 |
| Wrong but clear | 2 | 9 |
| No answer | 52 | 0 |

**Result: does not pass.** We are clearly safer; Genie is clearly more useful. Of our 141 refused
tries, both models' last query was right in 41 and exactly one was right in 57.

It was not a blind test: Claude helped write the guide, and had read the questions and keys.

**After the fixes of 2026-12-29** (same 123 questions, one try, local data, a catalog that declares
keys and periods): right 92, misleading 2, no answer 25, not rated 4. These questions have now been
used for tuning, so this is **not proof**. Proof needs new questions.

## Other tests against Genie

| Test | Ours | Genie | Rated by |
|---|---|---|---|
| Retail, 82 questions, worst of 3 (2026-12-25): acceptable | 40 | **64** | two models |
| … misleading | **4** | 16 | two models |
| KaggleDBQA, 146 questions (2026-12-23): right | 70 | **90** | answer key |
| … real errors | **7** | 21 | two models |
| 92 questions the data cannot answer (2026-12-23): misleading | **0** | 7 | two models |

The retail test did not pass either, for the same reason. The open-source tool Vanna, on the same 146
questions, was level with Genie: 88 right, 21 real errors.

## Our own benchmarks

- **Spider dev**, 803 questions, recorded replies (2026-12-30): 662 right, 80 wrong, the rest refused.
  One question flips by chance from run to run (a tie, see below).
- **Spider test**, 400 questions (2026-12-22): 75.0% right, real wrong 0.75% (95% CI 0.3–2.2%), rated by
  models. The goal is an upper bound of 2%.
- **Double counting:** no total counted a row twice in any random-query run of the join checker.
- **Tests:** 987 pass, on the latest libraries and on the production versions.

## What works (in code and tests)

- Model SQL never runs as written: it is checked against an approved catalog, written again by the
  kernel, and run read-only.
- Two models each write a query. If the results differ, the product refuses and says what differs.
- Totals over joins that repeat rows are refused. The owner's rules are enforced: one formula per
  metric, no adding levels across days, where the data ends, and which columns name one row.
- Every answer and refusal leaves a trace and a signed Evidence Bundle; audit files are hash-chained.
- Sign-in by token, proxy header or OIDC. Production refuses to start with unsafe settings.
- DuckDB, Postgres (tests only) and Databricks, where a query runs as the person asking.

## Not done, or not proven

- **Accuracy:** the FAA and retail tests are not passed.
- **No customer data yet:** there is no named owner, approved warehouse catalog or real user.
- **A tie inside a nested query** ("the rarest breed", when two tie) can change the answer between runs.
  Ties in the final list are noted; nested ones are not.
- **Databricks end to end** has not been run since the fixes; the warehouse would not start on 2026-12-29.
- **Never run for real:** the Docker image, OIDC with a real provider, sign-in inside a Databricks App.
- **The new CI** (two version sets and type checks) has not run on GitHub.

## Changes since the frozen tests (committed 2026-12-30)

- **Refusals:** a table can declare its `key` and `period`; two answers in another form (code or name,
  share or per cent) can agree on evidence from the data (`planner/agree.py`).
- **Bug fixes from the code audit:** the agreement check, the audit chain, signatures, review expiry,
  per-domain production checks, `/metrics` closed in production without a token, and a warehouse outage
  reported as an outage (503).
- **Clean-up:** the old query-plan pipeline was removed, large functions split, settings gathered in
  `settings.py`, unused code and files deleted. Recorded answers did not change.
- **Formats:** the execute audit record lost `plan_id`, `plan_json` and `explanation` (always empty);
  `/ask/execute` takes only the reviewed `sql`, not `plan` or `metric_id`.

## Where the evidence is

Every run, rating and patch behind the numbers up to 2026-12-25, with the full diary and plan, is in git
under the tag **`evidence-2026-12`**:

```bash
git show evidence-2026-12:docs/STATUS.md                 # the full diary
git ls-tree -r --name-only evidence-2026-12 docs/baselines docs/adjudication
git show evidence-2026-12:docs/baselines/<file>
```

The FAA files are in `data/faa/`, on Sam's machine only, not in git.
