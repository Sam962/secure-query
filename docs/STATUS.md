# Status

**Updated:** 2026-12-25 · Tasks: [PLAN.md](PLAN.md)

## What works (verified in code and tests)

- Trust kernel: model SQL → allowlist validate → regenerate → read-only execute → audit + trace.
- A query may hold only the constructs and functions on a list (19.2f), so COLUMNS(), `#n`,
  STRUCT(*), VERSION AS OF, files, secrets and AI functions are refused. So are whole-row
  references, fan-out through a CTE and derived-side Cartesian joins
  (`tests/test_sql_validate.py`, `tests/test_adversarial.py`).
- A trace record for every ask, confirm, refuse and execute (`data/trace.jsonl`); the
  question is stored only as a hash.
- A signed Evidence Bundle on every response, shown in the UI as "Why this was allowed".
  The bundle lists the checks that ran (`SQL_PATH_CHECKS`; the SQL path is the only path).
- Business rules the owner declares and the kernel enforces: one formula per metric, levels
  never added up across days, and where the data ends (19.2, `kernel/rules.py`).
- Joins: the checker works out which ones repeat rows from keys, groups and equalities, and
  refuses a total over them (19.2b, `kernel/grain.py`).
- Self-consistency gate: the question is planned twice; different answers refuse, and the
  refusal names what the two readings disagree on (17.2).
- A filter on a value that is not stored refuses (`no_stored_value`) and shows close stored values.
- A ranked or thresholded answer shows the number it was ranked by, whatever the model wrote.
- Correlated subqueries (`WHERE NOT EXISTS (... = outer.id)`) validate; outer references get
  the same catalog and PII checks as local columns.
- Any model on an OpenAI-compatible endpoint: the client drops or swaps a parameter the
  model rejects (`planner/llm.py`).
- Auth modes `dev` / `token` / `header` / `jwt` (OIDC); production forbids `dev` and refuses
  to start without a 32-character `SECURE_QUERY_REVIEW_SECRET` or with an unapproved catalog.
- Signed reviews expire; Evidence Bundles can be Ed25519-signed and verified with a public
  key; trace and audit files are hash-chained; per-person rate limit and `/metrics`.
- Databricks: execution as the end user (`SECURE_QUERY_DATABRICKS_AUTH=user`); the UC
  catalog draft reads real foreign keys; sensitive-looking column names default to high PII.
- Genie Conversation API client and head-to-head scorecard, run live on the stand-in and seven
  Spider databases.

## Not production on company data

- No named domain owner ([OWNERSHIP.md](OWNERSHIP.md) is a template).
- No approved warehouse catalog. Chinook is the demo.
- Live Genie numbers exist only for public data: the stand-in domain (KaggleDBQA,
  2026-11-22) and seven Spider databases. No partner domain exists (PLAN 3.1).
- The live Databricks smoke has passed once, on the stand-in workspace (2026-12-22), with
  the developer's token as the end user's; never with a real user's token.
- Every wrong-rate here was rated by models; no person has rated one.

## Latest measured (SQL path)

**Default model: `gpt-6-luna`, reasoning off** (since 2026-11-11). Spider test 400, gate on,
3 repeats, re-run with today's code on 2026-12-22 (PLAN 7.3, arm A): **77.8% right;
adjudicated real wrong 3.0% (12/400, 95% CI 1.7–5.2%)**; refused 12.3%. With `gpt-6.1-terra`
as the second reader (PLAN P8, the default since 12.1; same first readings): **75.0% right; real
wrong 0.75% (3/400, 95% CI 0.3–2.2%)**; refused 17.3%. The drop is significant (exact McNemar
p = 0.004) and B's upper bound is one real error short of the 2% goal. Earlier runs of the
default, re-graded on 2026-12-22: 2026-11-12, 76.5% right and 13 real errors (3.25%);
2026-11-13, 14 (3.5%). The raters were models (gpt-5 or gpt-5.1, and Claude); no human rated
these rounds. Answers scored right were audited for the first time on 2026-11-14
(changelog): the raters flag between 1 and 11 of 60, so the wrong-rate may be understated
until a person rates them. Files: `docs/baselines/spider-test400-gpt6luna-*` and
`docs/adjudication/`. The default is above the 2% goal, as the previous model was.

Previous default, `gpt-4.1-mini`:

Spider test 400, gate + tie-break (2026-10-11): **78.8% right; adjudicated real wrong
2.75% (11/400, 95% CI 1.5–4.9%)**; flip rate 5.5%. Files: `docs/baselines/` and
`docs/adjudication/`. BIRD is a stress test, not a target.

Table-confidence refusal (PLAN 1.4, 2026-11-11, no LLM): on a 22-table catalog (Chinook +
Northwind) at threshold 0.55 it would refuse **17 of 53 answerable questions (32.1%)**:
Chinook 11 of 25, Northwind 6 of 28. That is above the 5% rule, so the gate is **off by
default** (`SECURE_QUERY_LINK_CONFIDENCE=0`). It has its own refusal code,
`low_link_confidence`. Whether it prevents wrong answers is still unmeasured.

DPC-lite (PLAN 1.5, 2026-11-11, gpt-4.1-mini, SQL path with the gate): **0 `unstable_probe`
refusals** on Chinook dev (134 cases) and Northwind dev (10 cases). It never changed an
outcome, so `planner/dpc_lite.py` was deleted; gate fingerprints now come from the
two-readings check only. Same runs, not adjudicated: Chinook dev 119/134 right, 7 wrong
(5%), 7 abstained, 1 harness error; Northwind dev 7/10 right, 3 wrong.

## Changelog

- **2026-12-25 — The business test against Genie (19.3): it does not pass.** 82 retail questions,
  three tries each, the worst counts, rule set before. Acceptable on every try: ours 40, Genie 64
  (p = 0.000003). Right by the key: 22 against 29 (p = 0.039). Misleading: 4 against 16 (p = 0.004).
  Ours is the safer and Genie the more useful; the gap is our refusals, 29 questions on every try.
  Rated by two models, no person. File: `docs/baselines/business-test-retail-p193-2026-12-25.json`.
- **2026-12-25 — A Databricks timeout is reported on time.** A statement past the limit was
  cancelled on the asker's thread, which waited for a lock the connector holds between retries, up
  to 15 minutes. Cancel and clean-up now run in the background. Found on a live question that hung
  for over six minutes; the cause is read from the stack and the connector's code, and a test
  reproduces it. 1,043 tests pass. Opening a connection still has no limit.
- **2026-12-23 — PLAN 19.2f: four ways around the catalog found and closed. `main` has them until
  this branch is merged.** A model-written query could read a table outside the catalog by giving a
  WITH query its name, a column outside it in HAVING, and on DuckDB a restricted column with
  `SELECT * LIKE '%mail%'`; and every function the parser knows was allowed, `secret` and
  `ai_classify` among them. No recorded reply has one of these shapes. The checker now resolves a
  name where it stands, and a query may hold only listed constructs and functions.
  - The same cause gave wrong answers in rare shapes, now right or refused: a total over a subquery
    named like a table (16,263.56 for 2,328.60), QUALIFY with a LIMIT on Postgres, `id IN (SELECT id
    FROM t)` where t has no id.
  - Checked: 4,047 attacks, none gets through (38 before). Taking a table or column out of the
    catalog refuses every query that read it (31,240 cases; 25 failed before). DuckDB's own plans
    read no column the checker had not named (2,541 queries). 80,000 random queries, no row counted
    twice. All 3,820 real queries served before still are. No verdict changed by the code on 1,014
    replayed questions, no model call. 33 of 36 sabotages fail a named test; the other three change
    no result, or now have a test. 1,042 passed.
- **2026-12-23 — PLAN 19.3: set-up of the business test begun, not run.** The 25 retail tables are
  in the workspace and match the source on all 244 columns. Our catalog and the Genie space are
  written from one source, and the space is created. The questions are unopened and there is no
  result yet. What is left is listed under 19.3.
- **2026-12-23 — PLAN 19.2e: a long list is no longer refused because its two readings sort it
  differently.** The gate compared the first 1,000 rows of each. It now compares whole lists, and
  one longer than the row limit by what it holds. On the warehouse, 87,788 rows written two ways
  agree; the same list without one store does not. No verdict changed on 1,014 replayed questions,
  no model call; 937 tests pass.
- **2026-12-23 — PLAN 19.2d: a table may be joined to itself on one column.** Products bought
  together and two employees with one manager were refused; they are served now, and any total
  over such pairs is still refused. 84,000 random queries, no row counted twice; no verdict
  changed on 1,014 replayed questions, no model call; 935 tests pass.
- **2026-12-23 — PLAN 19.2c: a large total is no longer refused because its cents moved.** A
  warehouse adds floating-point amounts in another order on every run: on 12.6 million real sales
  rows the same 2.7 billion total came back with other cents, and the gate took that for two
  answers. Two orders of adding looked like two answers in 28 of 30 tries for the total, 14 to 17
  of 30 for sales by store or month, and in none now. Order numbers one apart still differ. No
  verdict changed on 1,014 replayed questions, no model call; 934 tests pass. No earlier suite had
  totals this large.
- **2026-12-23 — PLAN 19.2: three business rules the owner declares and the model can't break.**
  - **One formula per number.** The model writes `METRIC(return_rate)` and the kernel puts the owner's
    formula there. A question that uses the metric's name is answered with it or refused.
  - **Levels.** A stock or a balance is never added up across days. The total on one day, at the end
    of each month, an average and a highest level work. The rule follows a level through subqueries,
    windows and unions.
  - **Where the data ends.** "Last month" counts back from the day the owner gives. A query that
    reads the clock is refused.
  - A catalog that declares none gets the same prompt and the same checks as before.
  - **Check.**
    - Random queries: 390,000 seeds gave 9,691 served level totals, and none added a customer's level
      on two days. The rule refuses some totals that would have been right by luck (`WHERE level = 3`).
    - Breaking any one of 32 lines in the new code fails a named test.
    - Replayed with no model call: Spider dev, KaggleDBQA dev and the stand-in, 1,014 questions, no
      verdict changed.
    - Live, through `POST /ask`: 22 business questions I wrote on the made-up bike-share schema, with my
      own reference SQL. 20 right, 2 refused, none wrong. One refusal was the long and wide tables
      below; asked again after the change it is right. The other was my data: one amount has two decimals and the other one, DuckDB
      rounds their union, and the gate caught the 0.04 difference.
  - **What the live check changed.** The prompt now says how to total a level at the end of each period.
    `METRIC(id) FILTER (...)` works. The one repair is told everything that is wrong at once. The gate
    takes "2021 beside 2022" and "2021 above 2022" as the same answer when every number matches, and
    serves the fuller reading wherever its extra columns stand. Asked again, the two month-end and
    quarter-end questions needed no repair. 58 calls in all.
  - **Limits.** A formula reads one table. The checker takes the owner's word that the table has one row
    for each day and item. My schema and questions are easier than a real company's.
- **2026-12-23 — PLAN 19.2b: the checker works out which joins repeat rows. More correct queries served, and wrong totals the old one let through refused.**
  - **Why.** Of 59 correct everyday business queries I wrote over a made-up bike-share schema, the
    checker refused 24: quantity times price, rows joined first and totalled after, the latest day
    of each station joined back, this year against last. It knew a few shapes that repeat no rows
    and refused the rest. No benchmark question had shown it.
  - **Now** it works from facts: a key fixes its row, a group key its group, an equality each side
    by the other. A total is right when the row it adds fixes the whole joined row
    (`kernel/grain.py`, in place of the separate join and fan-out checks). What does not follow
    from the facts is still refused.
  - **Old holes, closed.** The old checker served totals that count a value twice: joins inside
    parentheses, which skipped every join check; a window total, a correlated total or `ROLLUP`
    subtotals added up again; a customer's number kept as a group key beside their orders and then
    summed; `EXPLODE` or `UNNEST` in the SELECT.
  - **Check.**

    | | Old checker | New |
    |---|---|---|
    | 59 correct business queries served | 35 | 58 |
    | 10 wrong-number queries served | 0 | 0 |
    | 20,000 random queries: served | 5,646 | 8,439 |
    | … of those, a row counted twice | 80 | 0 |

    315,000 more random queries: 131,875 served, no row counted twice. Breaking any one of 23 rules
    in the new module fails a named test. Replayed with no model call: KaggleDBQA dev is unchanged,
    the stand-in gains one right answer, and Spider dev has one more wrong by the key (it counts
    countries where the question asks for speakers). One more Spider case changed because an
    approved query's `LIMIT 1` cuts a tie, which DuckDB breaks differently from run to run.
  - **Still refused though correct:** a month cut from a date joined to a stored month-start column.
  - **Speed:** about 5 ms a query; past a size limit, what is left counts as unknown.
  - DuckDB 2.0.0's optimizer returns wrong rows for a few of the random queries (a `LIMIT` over a
    left join, a first row by `ROW_NUMBER`), so the random test runs with it off.
- 2026-12-23: **Sign-in works the way Databricks Apps sends it (PLAN 19.1).** Apps forwards the
  caller's token in `X-Forwarded-Access-Token`; we read only `X-Databricks-Access-Token`, so inside
  an App every question was refused. All three endpoints now read both, and the platform's wins.
  Without a token a question is still refused. No test covered this header before; one now does on
  each endpoint. Checked through the API, not yet inside a real App.
- **2026-12-23 — PLAN 18.3: when the data has no answer, Genie misleads on 7 of 92 questions and ours on none (p = 0.016).**
  - **Why.** Every head-to-head so far asked only questions the data can answer, so a refusal
    could only cost us. This is the other half.
  - **The questions.** `gpt-6.3-astra` wrote 12 for each of the 8 stand-in databases from their
    tables and columns: what a person who works with the data would ask, but no column holds.
    Claude and gpt-5.1 checked all 96 before any run; gpt-5.1 called 4 partly answerable, and
    they were dropped. The method and the rule were committed, and the rubric written, before
    the questions existed.
  - **Result**, one try each on the same warehouse:

    | 92 questions with no answer in the data | Refused | Showed a result, made the gap clear | Misleading answer |
    |---|---|---|---|
    | Ours, the shipped default | 92 | 0 | 0 (95% CI 0–4.0%) |
    | Genie | 77 | 8 | 7 (7.6%, 3.7–14.9%) |

  - **What Genie's 7 are.** Four are a zero from searching a text column for a word: "What
    percentage of crimes were reported through the online police reporting system?" gets "0% …
    no crimes were reported using the online system". The other three put another fact in place
    of the missing one: World Series MVP awards counted as championships, the sample's date
    given as the harvest date, and the data's year given as the first payment date. Checked in
    the data: "World Series MVP" is the only award that matched, and no crime outcome mentions
    CCTV, DNA or online reporting.
  - **What it does not show.** Genie handled 85 of the 92 honestly. One try each, and one model
    wrote the questions; they ask for facts that are clearly absent. The near misses, where
    another column looks close, are 18.2's, and Genie was not asked those: there ours put
    another column in place of the missing one in 6 of 250, as Claude reads them. Two models
    rated the replies (they agree on all 15 that show a result), and no person has.
  - **Time to reply:** median 0.9 s for ours, 7.2 s for Genie.
  - **File:** `docs/baselines/no-answer-standin-p183-2026-12-23.json`, with the prompts, every
    question, both replies and both ratings.

- **2026-12-23 — PLAN 18.4: a computed column has a heading a person can read.**
  - **Before.** A model often writes `SELECT COUNT(*)` without naming the column, and the answer
    came back under the parser's stand-in, `_col_0`: 23 of our 99 answers on the stand-in, 8 of
    50 on KaggleDBQA dev and 204 of 739 on Spider dev. No eval saw it, because they compare
    values and not headings.
  - **Now** the kernel names it after what it computes: `count`, `avg_age`, `sum_fire_size`. A
    ratio or a CASE is headed `result`, because naming it after one of its parts would mislead.
    A name the query or the catalog already uses is never taken, so no reference in the query
    can change meaning (`_name_outputs` in `kernel/sql_validate.py`).
  - **Check.** Replayed with no model call: no verdict and no row changes on Spider dev,
    KaggleDBQA dev and the stand-in (1,014 questions), and no `_col_` heading is left. Asked over
    HTTP with the live models. 8 new test cases; both guards fail if the name may collide. 790
    passed.

- **2026-12-23 — PLAN 18.1 and 18.2: a third reader for the questions two readings disagree on. Measured, not shipped.**
  - **The idea.** Genie's lead in right answers is mostly our refusals, and most of those are two
    readings that disagree where one is right. `gpt-6.2-sol` read those questions, blind to the
    other two queries; an answer it shared with either reading was served.
  - **Result.** Three tries, worst try counts, the first two readings replayed:

    | | Off (shipped) | On | Paired p (right, wrong) |
    |---|---|---|---|
    | Spider dev (803) | 662 right, 77 wrong, 64 refused | 680, 102, 21 | 0.00004, 0.00000006 |
    | KaggleDBQA dev (65) | 43, 7, 15 | 49, 10, 6 | 0.031, 0.25 |

  - **It fails the rule set before the runs, on two of three bars:** Spider dev gains more wrong
    answers than Phase 12's bar allows, and 25 of the 52 newly served answers match the key
    (48%; 80% needed). So no stand-in run was made and the code is not in the product.
  - **What the other 27 are.** Rated as the head-to-heads are: 7 real errors, 20 acceptable. So
    45 of the 52 (87%) would serve a person and 7 (13%) would mislead. Our answers on the
    stand-in are at 7 of 99, Genie's at 21 of 144 (15%). Those are other questions, so this is
    only a guide: the third reader buys answers at about Genie's error rate.
  - **Questions with no answer (18.2).** 250 made from Spider dev: 150 with a column the answer
    needs taken out of the catalog, 100 asked of another database. The shipped default answers
    12, with the third reader 15, and 22 if it may also overrule a first reading that declined
    (p = 0.002, which fails). All 100 asked of another database are refused by the default. Of
    its 12 answers, 6 are right by another route and 6 use another column in place of the
    missing one, as Claude reads them (not rated).
  - **Files:** `docs/baselines/third-reader-gpt62sol-p181-2026-12-23.{json,patch}`. The patch has
    the code and 3 tests, off unless `SECURE_QUERY_TIE_MODEL` is set.

- **2026-12-23 — PLAN 17.3: the second reader at temperature 0 (P26, Sam's decision). Shipped by its rule; no gain shown.**
  - **What changed.** When the gate's second reader is another model (`gpt-6.1-terra` by
    default), it reads at temperature 0 instead of 0.7. A model that reads twice itself keeps
    0.7.
  - **Dev.** Three tries each, a question's verdict is its worst try, and the first reading is
    replayed, so only the second reader's replies are new:

    | | 0.7 | 0 | Paired p (right, wrong) | Per ask, 0.7 → 0 |
    |---|---|---|---|---|
    | Spider dev (803) | 659 right, 78 wrong, 66 refused | 662, 76, 65 | 0.55, 0.69 | right 83.1 → 83.4%, wrong 9.0 → 8.8%, refused 7.9 → 7.8% |
    | KaggleDBQA dev (65) | 41, 7, 17 | 43, 7, 15 | 0.63, 1 | right 67.7 → 69.2%, wrong 10.3 → 10.3%, refused 22.1 → 20.5% |

    With 17.1's fix the shipped code gives Spider dev 662, 77 and 64 (dev_0783, see 17.1), and
    the same on KaggleDBQA dev.
  - **The stand-in**, the one run the rule allows:

    | | Right | Refused | Real errors | Acceptable answers |
    |---|---|---|---|---|
    | 0.7 (15.1) | 70 | 49 | 5 (3.4%, 1.5–7.8%) | 92 |
    | 0 | 70 | 47 | 7 (4.8%, 2.3–9.6%) | 92 |

    - The two more real errors are within noise (p = 0.5). Per ask the two are the same: 53.0%
      right, 16.4% wrong, 30.6% refused.
    - They are Pesticide_001 and WorldSoccerDataBase_007. At 0.7 all three tries refused each of
      them; at 0 both models make the same mistake in two tries of three. P26 named this
      risk, and the dev suites did not show it.
    - **Against Genie, paired:** real errors 4 only ours, 18 only Genie's (p = 0.0043; 3 and 19
      before); right answers 7 and 27 (p = 0.00082); acceptable answers 6 and 37
      (p = 0.0000016).
    - **Against Vanna, paired:** real errors 3 and 17 (p = 0.0026); right answers 6 and 24
      (p = 0.0014); acceptable answers 11 and 37 (p = 0.00022).
    - Every wrong answer returns rows rated before, so there was nothing new to rate.
  - **No steadier either.** Questions with the same verdict in all three tries: Spider dev
    773 → 778 (p = 0.36), KaggleDBQA dev 59 → 60 (p = 1), the stand-in 128 → 125 (p = 0.45).
    So the runs do not bear out P26's reason, that sampling only adds noise to the check.
  - **Why it ships.** The rule was set before the runs: dev decides, and the stand-in only
    confirms. Going back to 0.7 because its stand-in run shows two fewer real errors would
    be choosing by the holdout. `check_twin` in `planner/llm.py` holds the one condition that
    undoes it, if Sam prefers 0.7.
  - **Model calls:** 2,897 on dev and 475 on the stand-in. The question to Sam said about 2,600
    for dev.
  - **Files:**
    - `docs/baselines/{spider-dev-certifyhalf,kaggledbqa-dev-warehouse-loo,standin}-gpt6luna-p173-2026-12-23.json`;
    - `docs/baselines/second-reader-temperature-p173-2026-12-23.json`, every arm's verdict in
      each try;
    - `docs/adjudication/standin-gpt6luna-p173-2026-12-23-labels-by-arm.json`.

- **2026-12-23 — PLAN 17.2: a refusal names what its two readings disagree on (P27, Sam's decision).**
  - **What changed.** The refusal used to ask for "the exact measure, filters or time period".
    It now says what to settle. Two live ones, from Spider dev:
    - "Only one reading includes singer rows that have no song."
    - "One reading requires that GovernmentForm is 'Republic'; the other requires that
      GovernmentForm contains 'republic'."
    When only one reading produced a query, the refusal says that instead of "different
    answers".
  - **How.** The kernel reads the sentences off the two validated queries, with no model call:
    at most two, the most telling first (unmatched rows, filters, columns, ranking, row limit,
    duplicates, grouping, tables). No rows are shown.
    - Plain SELECTs over catalog tables only. A UNION, an EXCEPT, a CTE or a derived table
      gets the old wording.
    - The caller's row filters are left out of the comparison, so a policy never shows.
    - The trace and the signed Evidence Bundle keep the kinds only (`readings_differ_on`,
      signed when set, so earlier bundles still verify). The words can quote the question.
  - **Coverage on recorded disagreements:** 38 of 42 on Spider dev and 12 of 12 on KaggleDBQA
    dev. Not named: dev_0563, dev_0645 and dev_0646 (EXCEPT) and dev_0744 (a derived table).
    The sentences were read against their queries. Graded results do not change: a refusal
    stays a refusal.
  - **Checked for false statements**, since a person acts on them. On 229 other pairs of Spider
    dev readings, 202 get a sentence, the same one from either side, and a query never
    differs from itself. Drafts that said something untrue were fixed and tested: a column
    both readings show called missing from one, `NOT ILIKE` described as "contains", and a
    condition inside a CASE taken for a filter.
  - **A correction.** P27's entry said the columns shown differ in 29 of the 42. It is 25.
  - **Tests:** `test_explain.py`, `test_service.py` (the words, the trace, the bundle and the
    row filter) and `test_evidence.py`. They fail on the old code.
  - **Not known:** whether people then answer in one try. No person has used it.

- **2026-12-23 — PLAN 17.1: two rewrites changed what a query means. Fixed.**
  - **`NOT LIKE` ran without its NOT.** "Does not contain" returned the rows that do contain.
    The rewrite that makes LIKE ignore letter case rebuilt the node from its two operands,
    and the installed sqlglot (30.41.0) keeps the NOT of `x NOT LIKE 'p'` in a third
    argument. `NOT x LIKE 'p'` was not affected.
    - **The gate could not see it.** Both readings pass through the same rewrite, so they
      agreed, and the wrong answer was served with a signed Evidence Bundle.
    - **Seen live** through `ask()` with both models on Spider dev databases, before and after
      the fix:

      | Question | Old code | Fixed | Direct count |
      |---|---|---|---|
      | Countries whose name does not contain "Islands" | 15 | 224 | 224 |
      | Cities whose name does not contain "San" | 145 | 3,934 | 3,934 |
      | Singers whose name does not include "Jo" | 2 | 4 | 4 |

    - **Reach.** 33 of 28,167 recorded Spider dev replies write it (questions about countries
      that are not a republic), and none of KaggleDBQA dev's 2,516 or the stand-in's 3,124.
      No reference query of KaggleDBQA (146) or Spider dev does. So the numbers against Genie
      and Vanna stand. Those suites could not have shown this bug. Spider test was not
      scanned.
    - **Since when.** The rewrite dates from 2026-10-07. When sqlglot began to keep the NOT
      there was not checked.
    - **One recorded answer gets worse.** dev_0783 (Spider dev) was refused because the bug
      had inverted one of its two readings. Both now say "does not contain 'Republic'", the
      reference means "is not 'Republic'", and the answer is served and graded wrong.
  - **`FETCH FIRST n ROWS ONLY` lost its n.** Up to the kernel's row cap came back. It is now
    the LIMIT it means; `WITH TIES` and `PERCENT` are refused. No recorded reply writes it.
  - **How the other rewrites were checked.** Each SQL shape ran twice: as written, directly on
    the database, and through `ask()` with the model's reply mocked.
    - DuckDB, 182 shapes: 173 returned the same rows, 7 were refused, 2 are not valid there.
    - Databricks, 152 shapes: 112 the same, 13 refused, 25 not valid there. Two differ, and
      neither is a fault: LIKE ignores letter case by design, and an interval prints in
      another format.
  - **Tests:** `tests/test_meaning.py` keeps 75 shapes on the Chinook data. Three fail on the
    old code, all from these two bugs. Also `test_sql_values.py`, `test_sql_validate.py` and
    `test_warehouse_convert.py`.

- **2026-12-23 — PLAN 16.1: an answer whose LIMIT cuts through a tie says so (P25, Sam's decision).**
  - **What changed.** Some answers sort with their own ORDER BY ... LIMIT n and return n
    rows. Those now run one more statement: the same query with its sort values added as
    columns and 100 more rows. When rows past the cut rank the same as the last row
    shown, the answer says how many: "Tie at the limit: 11 more rows rank the same as the
    last row shown and were left out" ("100 or more" at the bound). The trace and the
    signed Evidence Bundle carry the count (`tied_past_limit`, signed only when set, so
    earlier bundles still verify). The rows, the served SQL and graded results do not
    change.
  - **Not the mechanism in the question to Sam.** That said the same statement would fetch
    an extra row. It would have put added columns and a larger LIMIT into the SQL people
    see, and into every runner that executes it, and one extra row cannot give a count.
    - The kernel writes the second statement from the validated query: same tables,
      filters and row filters, and no column the query did not already use.
    - It runs as the caller and is audited; only the count leaves it.
    - On the warehouse it took 164–189 ms, against 162–442 ms for the answers.
  - **Skipped:** a LIMIT the kernel imposed (the answer is already marked truncated),
    DISTINCT and set operations (added columns would change their rows), and a tie inside a
    subquery (dev_0955's kind).
  - **Measured on the answers 15.1's runs served**, through the same function:
    - Spider dev: 135 of 737 answers ran the check (18%). 35 now say so: 28 graded right,
      7 wrong, one at the bound.
    - The stand-in, on the warehouse: 45 of 97 ran the check, and 3 say so (rated right,
      benchmark fault and ambiguous). None of the 5 real errors is a tie, so the
      head-to-head counts stand.
  - **Tests:**
    - `tests/test_sql_validate.py`: counts on the Chinook data (1, 0, 14, the bound).
      Nothing runs for the kernel's LIMIT, a query without a sort, DISTINCT, or fewer rows
      than the LIMIT. Databricks' `1 NULLS LAST` tie-breakers are dropped.
    - `tests/test_service.py`: the answer, the trace and the bundle give the count, and
      the rows do not change.
    - `tests/test_evidence.py`: signed when set; earlier bundles still verify.
    - All four fail on the old code; 699 passed.
    - Reviewing the change found that SQL sqlglot cannot read back would have made the
      check, and so the answer, fail. Such SQL is now not checked and the answer stands
      (tested).
  - **Live check** through `ask()` with both models.
    - Spider dev on DuckDB: dev_0027 (1 more year with 3 concerts) and dev_0165 (2 more
      models with the same horsepower) show the line. dev_0018 ran the check, found no
      tie and shows nothing.
    - The warehouse: GeoNuclearData_005 and _013 each show "1 more row" (two reactors of
      1,660 MW). The check ran on Databricks with the kernel's `1 NULLS LAST` dropped, and
      each bundle verifies.
    - The live planner refused the four flight_2 questions this time, and
      TheHistoryofBaseball_010's two readings disagreed.

- **2026-12-23 — PLAN 15.1: the same rows, one reading with DISTINCT (P24, Sam's decision).**
  - **What changed.** Sam chose the rule on 2026-12-23. One reading's answer may show each of
    its rows once while the other's shows the same rows with some repeated (one wrote
    DISTINCT, the other did not). Those readings now agree, and the one with the repeats is
    served. When both repeat rows, differently, they still disagree.
  - **Measured by replaying the shipped arms** (0 new model calls):

    | | Before (13.2, 13.3) | With 15.1 |
    |---|---|---|
    | Spider dev certify-half | 655 right, 77 wrong, 71 refused | 658, 79, 66 |
    | KaggleDBQA dev | 41 right, 7 wrong, 17 refused | unchanged |
    | Stand-in | 69 right, 50 refused, 5 real errors, 91 acceptable | 70, 49, 5, 92 |

    - **Spider dev:** the five questions 14.2 found are now answered: four right and one
      wrong. The wrong one, dev_0171, serves 252 rows where the reference keeps DISTINCT's 26.
    - **A sixth change is not the code's.** dev_0955's certified SQL takes the least common
      breed with LIMIT 1, and two breeds tie. The same SQL gave the other answer in 6 of 40
      runs.
    - **The stand-in:** TheHistoryofBaseball_004 is answered, right. No answer needed a new
      rating.
    - **Against Genie:** real errors 3 only ours, 19 only Genie's (p = 0.00086); acceptable
      answers 8 and 39 (p = 0.0000055). **Against Vanna:** real errors 3 and 19; acceptable
      answers 13 and 39 (p = 0.00041).
  - **Tests:** `tests/test_sql_validate.py`. The reading with the repeats is served from
    either side; readings that both repeat rows, differently, or show other rows are still
    refused. The test fails on the old code; 695 passed.
  - **Live check** through `ask()` with both models, Spider dev on DuckDB, the five questions.
    - First run: dev_0171 and dev_0768 were answered by the first reading. The other three
      refused, because the second reader (temperature 0.7) wrote other queries that time.
    - Second run of those three: each served the second reading's rows with the repeats
      (6, 33 and 33 rows, the recorded answers graded right), written by `gpt-6.1-terra`.

- **2026-12-23 — PLAN 14.4: a refusal that shows the readings records which ones.**
  - **Found reviewing 14.2.** With `SECURE_QUERY_OFFER_READINGS` on, a refusal shows two
    queries' first rows. Its trace line and Evidence Bundle still said only that it refused,
    so the audit trail did not show what the person had seen.
  - **Now** both name the readings shown (`offered_readings`, their sql hashes). Each hash
    joins to the audit row of the gate's run of that query, which names the person and the
    row count.
    - The bundle signs the list only when set, so earlier bundles still verify.
    - Each reading in the response carries its `sql_hash`.
    - Off (the default), nothing changes but an empty list in each trace line.
  - **Tests:** the refusal's trace, its evidence and the audit rows agree
    (`tests/test_service.py`); the list is signed and an earlier bundle verifies
    (`tests/test_evidence.py`). Both fail on the old code; 694 passed.
  - **Live check** through `ask()` with `gpt-6-luna` and `gpt-6.1-terra`, Spider dev on
    DuckDB. Four disagreements offered readings (one offered a single reading). For each,
    the trace and the bundle named them, the bundle verified, and every hash had its audit
    row. The answered question's bundle verified with the empty list.

- **2026-12-23 — PLAN 14.1: `gpt-6.1-terra` as the planner, measured. No gain.**
  - **What ran.** Fresh runs of both dev suites with the two models swapped: `gpt-6.1-terra`
    plans and `gpt-6-luna` reads second. Code at e7c60d8, unchanged.
    - Against 13.2's replays, both differences were within noise, so each suite also got a
      fresh run of the default the same day.
    - The OpenAI credits ran out during the first Spider dev attempt. It was resumed on its
      cache, so no reply was paid for twice and no failed call was kept.
  - **Results:**

    | | Spider dev certify-half (803) | KaggleDBQA dev on the warehouse (65) |
    |---|---|---|
    | Default, replayed (13.2) | 655 right, 77 wrong, 71 refused | 41 right, 7 wrong, 17 refused |
    | Default, fresh | 655, 79, 69 | 45, 8, 12 |
    | `gpt-6.1-terra` planning, fresh | 650, 83, 70 | 45, 8, 12 |

    - **Terra against the fresh default, paired:** Spider dev right 7 only terra's and 12
      only the default's (p = 0.36), wrong 7 and 3 (p = 0.34). KaggleDBQA dev right 1 and 1,
      wrong 1 and 1 (p = 1).
    - **The fresh default against its replay:** Spider dev right 6 and 6 (p = 1). KaggleDBQA
      dev gained 4 right answers (p = 0.125), the same 4 terra gained against the replay. So
      that gain came from fresh replies, not from the planner.
    - Terra routes fewer questions to their certified answer (127 of 156 against 142), and
      writes SQL for the rest. The covered questions stay right: 143 in every arm.
  - **The default planner stays `gpt-6-luna`.** Switching is Sam's decision.
  - **Files:**
    - `docs/baselines/spider-dev-certifyhalf-{gpt61terra-planner,gpt6luna}-p141-2026-12-23.json`;
    - `docs/baselines/kaggledbqa-dev-warehouse-loo-{gpt61terra-planner,gpt6luna}-p141-2026-12-23.json`.

- **2026-12-23 — PLAN 14.3: Vanna on the stand-in, with the same model (P22).**
  - **What ran.** Vanna 2.0.2, the latest release, in its own environment (not a product
    dependency): the stand-in's 146 questions x3 on the warehouse.
    - It used Vanna's classic text-to-SQL API (`vanna.legacy`, ChromaDB store), the one
      trained on tables, documentation and question/SQL pairs. 2.0's agent API instead lets
      the model run SQL through a tool, with no schema in its default prompt.
    - It was trained per schema on what each Genie space got: the tables, with the warehouse's
      column types and the catalog's descriptions; the instructions, joins and value lists as
      documentation; and the certified question/SQL pairs.
    - Model `gpt-6-luna`, temperature 0, reasoning off: our first reading's settings, so only
      the method differs. One `generate_sql` call per question and repeat: 438 calls.
    - Graded like ours: the same warehouse, references and worst-of-3 rule. A reply that is
      not one read-only query counts as a refusal, and so does a warehouse error.
  - **Results:**

    | | Right | Refused | Real errors | Per answer given | Acceptable |
    |---|---|---|---|---|---|
    | Secure Query (13.3) | 69 | 50 | 5 (3.4%, 95% CI 1.5–7.8%) | 5.2% | 91 |
    | Genie, with the joins (12.7) | 90 | 2 | 21 (14.4%, 9.6–21.0%) | 14.6% | 123 |
    | Vanna 2.0.2, `gpt-6-luna` | 88 | 7 | 21 (14.4%, 9.6–21.0%) | 15.1% | 118 |

    - **Vanna against Genie, paired:** every difference is within noise. Right 16 only
      Vanna's and 18 only Genie's (p = 0.86); real errors 14 and 14 (p = 1); acceptable
      15 and 20 (p = 0.50).
    - **Vanna against ours:** real errors 19 only Vanna's, 3 only ours (p = 0.00086). Right
      26 and 7 (p = 0.0013); acceptable 40 and 13 (p = 0.00027).
    - **Vanna's 7 refusals** (worst of 3): 4 warehouse errors on GeoNuclearData, a CAST of an
      empty string; 3 replies in words. Two said the tables lack what the question needs; the
      third answered from the documentation.
  - **What it shows:**
    - On this stand-in, open-source Vanna with the same knowledge and our first reading's
      model matches Genie within noise on every count. Both mislead on about one question in
      seven.
    - Our lead is fewer real errors, not more answers. On the 50 questions we refuse, Vanna
      gives 24 right answers, 13 defensible readings or benchmark faults and 11 real errors.
      Genie's counts there are, by chance, the same.
    - So each real error our refusals avoid costs about three acceptable answers. With P23
      on (14.2), 28 of those refusals show both readings, and the right answer is among them
      in 23.
  - **Ratings.**
    - 23 of Vanna's 51 wrong answers return rows an earlier label covers.
    - The other 28 (s031–s058) were rated by Claude, then gpt-5.1 (medium). The raters agree
      on 17 of 28. Merged: 15 real errors, 10 defensible readings, 3 benchmark faults.
    - They are on the rating page as an eighth set, "Stand-in, 14.3 run"; the name does not
      say whose. No person rated.
  - **Files:**
    - `scripts/vanna_standin.py`, in three steps: prepare, generate, grade;
    - `docs/baselines/standin-vanna-p143-2026-12-23.json`, the graded cases and what Vanna
      was trained on;
    - `docs/adjudication/standin-vanna-p143-2026-12-23-*`.

- **2026-12-23 — PLAN 14.2: when two readings disagree, show both (P23; off by default).**
  - **What changed.** With `SECURE_QUERY_OFFER_READINGS=1`, an `unstable_answer` refusal carries
    the readings that disagreed (`readings` in the response). Each has:
    - its SQL and the model that wrote it;
    - its first 5 rows, from the run the gate compared;
    - a review signed with the refusal's trace id.
  - **Running a pick.** The person runs one through `/ask/execute`. Its trace line and
    Evidence Bundle name the refusal it was chosen from (`chosen_from`) and the model.
    - A pick cannot be sent as an ordinary review, nor credited to another refusal.
    - Off (the default), nothing changes: `readings` is empty.
  - The UI shows the readings under the refusal, each with "Run this reading".
  - `/ask/review` shows the readings' rows too, because the UI only reviews. The gate's own
    runs read them as the caller, so nothing new is read.
  - Evidence Bundles sign `chosen_from` only when it is set, so bundles signed earlier still
    verify.
  - **Measured on the recorded runs**, per question: is the right answer among the readings
    shown?

    | Run | Disagreements | Right one shown | First's | Second's | Neither | One reading shown |
    |---|---|---|---|---|---|---|
    | Spider dev (13.2) | 55 | 46 | 33 | 13 | 9 | 7 |
    | KaggleDBQA dev (13.2) | 13 | 11 | 5 | 6 | 2 | 0 |
    | Stand-in (13.3) | 28 | 23 | 10 | 13 | 5 | 3 |

    - No disagreement had both readings right, so each answer depends on the person's pick.
    - If every pick were right, the stand-in would reach 92 right (Genie 90). That is a
      ceiling, not a measurement.
  - **Live check** through `ask()` and `execute_reviewed()`: Spider dev on DuckDB,
    `gpt-6-luna` with `gpt-6.1-terra`.
    - 4 of 7 questions disagreed and offered readings. One offered a single reading, because
      the second reading wrote no query.
    - Running the reading the harness grades right gave its rows, and the evidence and the
      trace named the refusal and the model.
  - **Found on the way:** 5 of Spider dev's 55 disagreements differ only in duplicate rows,
    because one reading has `DISTINCT`. The reading with the duplicates is graded right in 4.
    KaggleDBQA dev has 0 of 13 and the stand-in 1 of 28. Parking lot P24.
  - **Tests:**
    - `tests/test_service.py`: off, then on, then a pick; the pick sent as an ordinary review,
      and credited to another refusal.
    - `tests/test_api.py`: `/ask/review`, then `/ask/execute`.
    - `tests/test_evidence.py`: `chosen_from` signed, and an earlier bundle.
    - All three fail on the old code; 693 passed.

- **2026-12-23 — PLAN 13.3: the stand-in replayed with 13.1 and 13.2.**
  - **What ran.** 12.7's recorded replies (146 questions x3 on the warehouse, P8 on),
    replayed with both changes: 0 new model calls.
  - **Results:**

    | | Right | Refused | Real errors | Acceptable |
    |---|---|---|---|---|
    | After Phase 12 (12.7) | 67 | 52 | 5 | 89 |
    | After Phase 13 | 69 | 50 | 5 (3.4%, 95% CI 1.5–7.8%) | 91 |
    | Genie, with the joins | 90 | 2 | 21 (14.4%) | 123 |

  - **The two gains** are both 13.2's, both on StudentMathScore, and in both the first
    reading is the wider one:
    - "Which state spent the most revenue towards schools and whats the state average
      score": the state with its revenue and score; the other reading had the state and
      score.
    - "What are the student scores on the NAEP math exam for 8th graders in North Carolina
      and South Carolina?": each state beside its score; the other reading had the scores
      alone.
  - 13.1 changes nothing here. No answer needs a new rating: every wrong answer is as in
    12.7.
  - **Against Genie:**
    - Real errors: 3 only ours, 19 only Genie's (p = 0.00086). Per answer given, 5 of 96
      (5.2%) against 21 of 144 (14.6%).
    - Acceptable answers: 8 only ours, 40 only Genie's (p = 0.0000033).
  - Files: `docs/baselines/standin-gpt6luna-p133-2026-12-23.json` and
    `docs/adjudication/standin-gpt6luna-p133-2026-12-23-labels-by-arm.json`.

- **2026-12-23 — PLAN 13.2: one answer shows the other's rows with more columns.**
  - **The gap.** P19 (6.2) lets two readings agree when the second adds trailing columns. On
    Spider dev, five refusals returned the same rows with columns elsewhere: every column of
    the cartoons beside their titles, the student's name beside the grade, a `note` beside the
    deaths and injuries.
  - **The change.** Two answers agree when each column of the narrower one holds the same
    values as a column of the wider one, and the wider one cut to those columns has the same
    rows, as many times each.
    - The wider answer is served, so nothing either reading shows is dropped. When it is the
      second reading's, the trace and the Evidence Bundle name the second reader's model.
    - One value is too little to tell (a count of 2 and an id of 2), so the narrower answer
      needs two.
    - An answer cut at the probe's 1,000 rows is compared on the rows the probe read, as the
      fingerprint compares it.
  - **Replayed** with 13.1 (recorded replies, P8 on, 0 new model calls):
    - Spider dev certify-half: right 650 → 655 (5 gained / 0 lost, p = 0.0625), wrong 77 → 77
      (1 / 1), refused 76 → 71.
    - Four of the five gains are the rule's. One is "the id and type code of the template used
      for the most documents": the first reading left out the type code the question names,
      and the second, served, has it. Serving the first reading would have made it wrong.
    - The fifth, `dog_kennels`, is chance. Two breeds tie for fewest dogs, so the same SQL
      gives two answers across runs, and this replay drew the reference's in all three
      repeats.
    - The new wrong answer: "How many friends does each student have?" Both readings count
      students with no friends; the reference counts only students in the friends table.
  - **KaggleDBQA dev** on the warehouse: 41 / 7 / 17, and no repeat changes. None of its
    disagreements differ only in columns.
  - **Live through `ask()`** on DuckDB with both models: "What is the grade of each high
    schooler?" was served from `gpt-6.1-terra`'s reading with names and grades, and the
    evidence names that model. Three other dev questions were answered.
  - **Tests.** In `tests/test_sql_validate.py`: the wider reading served from either side;
    another row is another answer; one value is too little. In `tests/test_service.py`: the
    served query and the model the evidence names. Both fail on the old code.
  - **Found along the way, not changed.** P19's trailing-columns rule compares by position,
    so a count of 2 agrees with a reading whose first column is an id of 2. It predates this
    change and was measured when it shipped.

- **2026-12-23 — PLAN 13.1: the same query up to its names is the same answer.**
  - **The gap.** The gate treats identical SQL as one answer, because a result longer than
    its 1,000-row probe comes back as a different sample on each run. Two readings that write
    the same query with other aliases got no such pass. On Spider dev, "the total number of
    tours for each ranking date" (1,504 dates) was refused in one of three repeats, with the
    sum named `_col_1` by one reading and `total_tours` by the other.
  - **The change.** Two compiled queries are compared with their table aliases, output
    aliases and the ORDER BY's references to them replaced by positions. Anything else that
    differs is another query, compared by its rows as before.
  - **Found and fixed with it.** 11.4's third reading ran whenever the two queries matched;
    it is meant for a certified answer both readings chose. A free reading that writes the
    approved query under another name is the independent check 11.4 asks for. The first
    replay showed it: 8 new model calls on Spider dev, and a test failed. It now runs when
    both readings routed to the same certified answer.
  - **Replayed** (recorded replies, P8 on, 0 new model calls):
    - Spider dev certify-half: right 648 → 650 (2 gained / 0 lost), wrong 77 → 77, refused
      78 → 76;
    - KaggleDBQA dev on the warehouse: 41 / 7 / 17 unchanged.
  - **Live through `ask()`** on DuckDB with both models: the two tours questions are
    answered. Both times the live readings wrote identical SQL. In 13.2's live check,
    "the death and injury situations caused by the ship with tonnage 't'" passed by this
    rule.
  - **Tests.** Five cases in `tests/test_sql_validate.py`: other names, an ORDER BY on the
    renamed column and a join with swapped aliases agree; another order or filter does not.
    The three that agree fail on the old code.

- **2026-12-23 — PLAN 12.7: Phase 12's confirming run on the stand-in.**
  - **What ran.** The 146 questions x3 on the warehouse, with every change that shipped: P8
    on (12.1), the joins (12.2), the pattern and number check (12.3), and the certified SQL
    shown (12.5). Replies are fresh: 12.5 changes every prompt with certified answers.
    Genie was re-run on the two schemas that got joins (34 questions x3); the other six
    keep its 2026-11-22 answers.
  - **Ratings.** Every wrong answer of ours returns rows an earlier label covers. Genie's
    re-run has one new answer, rated by Claude (ambiguous), then gpt-5.1 (benchmark fault),
    and merged as ambiguous.
  - **Results:**

    | | Right | Refused | Real errors | Acceptable |
    |---|---|---|---|---|
    | P8 on with 11.4 | 63 | 53 | 7 (4.8%) | 86 |
    | After Phase 12 | 67 | 52 | 5 (3.4%, 95% CI 1.5–7.8%) | 89 |
    | Genie, with the joins | 90 | 2 | 21 (14.4%, 9.6–21.0%) | 123 |

  - **Against 11.4 with P8 on**, paired, every difference is within noise: right 7 / 11
    (p = 0.48), real errors 4 / 2 (p = 0.69), acceptable 11 / 14 (p = 0.69). Four real
    errors are fixed. Two new ones were refused in 11.4, and earlier ratings had already
    labelled their rows real errors.
  - **Against Genie with the joins:**
    - Real errors: 3 only ours, 19 only Genie's, 2 both (p = 0.00086). Per answer given,
      5 of 94 (5.3%) against 21 of 144 (14.6%).
    - Genie still gives more acceptable answers: 42 only Genie's, 8 only ours
      (p = 0.0000012). It answers 144 of 146; we answer 94.
  - **The joins** helped both systems. On StudentMathScore, Genie's real errors went 7 → 5,
    and ours went from 4 right and 9 refused to 8 and 5.
  - **Files:** `docs/baselines/standin-gpt6luna-p127-2026-12-23.json`,
    `docs/baselines/genie-standin-joins-2026-12-23.json`,
    `docs/adjudication/standin-gpt6luna-p127-2026-12-23-*` (README section).

- **2026-12-23 — PLAN 12.6: P21, the closest reading, stated; measured, not shipped (Sam left
  it to judgment).**
  - **The change.** When the data lacks a measure or a definition the question needs (a rate
    with no denominator, a quality no column records), the reply may answer the closest
    question the data does answer and name it in `reading`.
    - New since 10.3: keep every filter the question names, and refuse if one cannot be
      expressed. 10.3's new wrong answers had dropped filters.
    - The reading goes with the answer ("The data answers a close question, not the one
      asked: …") and into eval records.
    - The code and its tests are in
      `docs/baselines/kaggledbqa-dev-warehouse-loo-gpt6luna-p126-2026-12-23.patch`.
  - **KaggleDBQA dev on the warehouse** (fresh replies, P8 on, with 12.2, 12.3 and 12.5):
    right 41 → 43 (5 / 3, p = 0.73), wrong 7 → 5 (0 more / 2 fewer, p = 0.5), refused
    17 → 17.
    - The model refused less (4 → 1), but the two readings disagreed more (13 → 15). When the
      data lacks part of a question, the two models pick different close questions.
    - 67 of 399 readings stated a reading; 6 answers carry one. Three are right, and three
      are wrong by exact match that were wrong without P21 too. These now say what they
      answer: "Which neighborhood has the highest crime rate?" → "Which neighborhood has
      the most recorded crimes?"; "What type of musical album is the most popular?" →
      "Which release type has the most total downloads?"
  - **Not shipped.** Its rule asks that refusals fall on KaggleDBQA dev, and they did not.
    Spider dev was not run: the rule had already failed, and in 10.3 Spider's questions
    seldom asked for what the data lacks.
  - **What it shows.** Stating the reading makes a defensible answer to a loose question
    honest. With two different models reading, though, it does not turn refusals into
    answers.

- **2026-12-23 — PLAN 12.5: each certified answer's SQL shown, now with 11.4's check (11.3
  retried, Sam's decision).**
  - **The change.** The planner's catalog lists each certified answer's SQL, on one line,
    under its question, as Genie's space gets the owner's example SQL ("otherwise their SQL
    shows how the owner queries these tables").
  - **Why again.** 11.3 did this and was not shipped. On the stand-in with P8 off, real
    errors rose 17 → 23, four of them routes to another question's certified answer. A
    route both readings take is now checked (11.4), and P8 is on.
  - **Spider dev certify-half** (fresh replies, P8 on, with 12.3): right 635 → 648
    (21 gained / 8 lost, p = 0.024), wrong 86 → 77 (16 fewer / 7 more, p = 0.093), refused
    82 → 78.
  - **KaggleDBQA dev on the warehouse** (fresh, P8 on, with 12.2 and 12.3): right 39 → 41
    (6 / 4, p = 0.75), wrong 6 → 7 (2 / 3, p = 1), refused 20 → 17. Three answers are newly
    wrong, all in one schema:
    - "Which neighborhood has the highest crime rate?" took the certified "location with
      the most crimes", and the confirming reading agreed; the gold uses the neighborhood
      code.
    - "Which neighborhood/area has the highest burglary rate?" is a free reading with the
      neighborhood code; this gold uses the location. The two golds read the same word two
      ways.
    - "Which streets have the highest rates of crime?" ranks every location, not only
      streets.
  - **Live through `ask()`** on the warehouse (a GeoNuclearData dev question, nine certified
    answers, P8 on): both readers' prompts carried the nine SQL lines, and the answer
    matched the reference.
  - Its stand-in check is 12.7's single confirming run.
  - **Files:** `kernel/catalog.py`, a test (each certified SQL is shown on one line),
    `docs/baselines/{kaggledbqa-dev-warehouse-loo,spider-dev-certifyhalf}-gpt6luna-p125-2026-12-23.json`.

- **2026-12-23 — PLAN 12.4: a route that fails its check, planned again; measured, not
  shipped.**
  - **The change.** When the third reading disagrees with a certified route both readings
    took (11.4), the question would be planned again with no certified answers, two
    readings and the gate as usual, instead of refused. The code and its tests are in
    `docs/baselines/spider-dev-certifyhalf-gpt6luna-p124-2026-12-23.patch`.
  - **KaggleDBQA dev on the warehouse** (replayed, P8 on, with 12.3): no change, because no
    route failed its check. All 7 confirming readings agreed.
    - With P8 on, the second reader seldom takes the first reader's route. The wrong
      routes 11.4 refused with P8 off are now refused earlier, when the two readings
      disagree.
    - The task's premise, that free readings answer 2 of 11.4's 5 refused routes right,
      was measured with P8 off.
  - **Spider dev certify-half** (replayed, P8 on; 26 calls to the live model): 5 refused
    questions became wrong by exact match and none became right (p = 0.0625, so the block
    rule does not apply).
    - Read against the data, not adjudicated. Three are car_1 questions whose gold
      compares numbers stored as text ('100' sorts before '46'); the new answers cast them
      to numbers. One counts shops with no employees for "each shop". One returns the full
      name as one column.
    - Three of the five change answer between repeats.
  - **Not shipped.** Neither dev suite shows a gain, five more answers are graded wrong, and
    on the stand-in it could touch one question: WhatCDHipHop_019, the only route 11.4
    refused there.
  - The KaggleDBQA dev runs of 12.5 and 12.6 were made with this code underneath. Replayed
    without it, they make no live call and change no verdict, so they stand.

- **2026-12-23 — PLAN 12.3: a LIKE pattern or a number that no row meets.**
  - **The gap.** The no-stored-value check covered string equality only. A pattern or a
    number that matches nothing returned a confident empty answer:
    `ILIKE '%Fairfax County%'` against 'FAIRFAX CO SCHS', or `yr_data = 2017` where 17 is
    stored.
  - **The check.** `col LIKE/ILIKE 'pattern'` on a text column, or `col = number` on a
    numeric one, is looked up with the person's row filters (`LIMIT 1`). If no row meets
    it, the reply gets the literal's repair round ("value: no row has T.c ILIKE '…'. Check
    the column, the spelling and how values are coded."). If the corrected reply still has
    one, the question is refused (`no_stored_value`): "No row has T.c ILIKE '…', so I won't
    answer with a guess."
    - Only conjuncts of a WHERE are checked. Under OR, NOT, CASE or a set operation, a
      filter that matches nothing need not empty the answer.
    - Close stored values are shown for string equality only. A lookup of values holding
      the pattern's words finds nothing when the pattern itself matched nothing.
  - **Cost.** One lookup per such filter and question, shared by both readings.
  - **KaggleDBQA dev on the warehouse** (replayed, P8 on, with 12.2): wrong 7 → 6, refused
    19 → 20, right 39 unchanged; 6 repair calls went to the live model.
    - "No Child Left Behind funding in 2017" (`yr_data` stores 17) was wrong in all 3
      repeats. Now 2 are right after the repair, and the third is refused: it moved the
      year to another column.
    - The question that misspells Fairfax was refused by the gate and now is refused by the
      check.
  - **Spider dev certify-half** (replayed, P8 on): wrong 87 → 86 (`'%Korea %'` is
    refused), nothing else changed; 6 repair calls went to the live model.
  - **Not measured.** Spider dev skips the 75 questions whose gold answer is empty, so a
    right empty answer that the check refuses cannot show there. A count of zero over such
    a filter would show; none changed.
  - **Test.** Four new tests (seven cases): the filters reported, the ones that empty
    nothing (OR, NOT, an IN-subquery under OR, NOT EXISTS, CASE, UNION), the repair then
    refusal, and the corrected number. All seven fail on the old code.
  - **Live through `ask()`** on the warehouse (StudentMathScore, P8 on):
    - The Fairfax question was refused after the repair round: "No row has
      FINREV_FED_17.school_district ILIKE '%Faifaix County%', so I won't answer with a
      guess."
    - The 2017 question was answered (14111898) after the repair dropped the year filter.
      Both readings agreed; the table holds 2017 only.
  - **Files:** `planner/sql_values.py` (`unmatched_filters`), `planner/sql_plan.py`, tests,
    `docs/baselines/{kaggledbqa-dev-warehouse-loo,spider-dev-certifyhalf}-gpt6luna-p123-2026-12-23.json`
    and Spider's P8-on baseline `spider-dev-certifyhalf-gpt6luna-p8on-2026-12-23.json`
    (right 635, wrong 87, refused 81; 655 / 102 / 46 with P8 off).

- **2026-12-23 — PLAN 12.2: the stand-in's joins (Sam approved them as its owner).**
  - **The change.** The stand-in build (`scripts/kaggledbqa_warehouse.py`) skipped the
    catalog draft's join discovery; it now runs it as the product's draft does. Across the
    eight schemas the draft proposes three joins, and both systems now have them:
    - StudentMathScore had none, and now has two: `FINREV_FED_17.state_code` →
      `FINREV_FED_KEY_17.State_Code` and `FINREV_FED_KEY_17.State` →
      `NDECoreExcel_Math_Grade8.state`.
    - TheHistoryofBaseball goes from 4 to 5: `player_award.player_id` → `player.player_id`.
  - **Where.** The two catalogs (`data/h2h/kaggledbqa/`, git-ignored; copies of the old
    ones in `data/h2h/kaggledbqa-before-12.2/`). Genie's two spaces got the same join specs,
    and nothing else in them changed.
  - **KaggleDBQA dev on the warehouse**, leave-one-out, x3, P8 on: right 38 → 39, wrong
    5 → 7, refused 22 → 19 (wrong added 2, p = 0.5; right gained 2, lost 1, p = 1). Only
    the two schemas' 15 questions changed prompt; the rest replayed.
    - The baseline, 38/5/22, is also the first dev run with P8 on.
    - Both new wrong answers use a join that did not exist, and the gold looks weaker than
      the answer. "How many Wisconsin school districts receive federal funding?": the gold
      counts districts with "Wisconsin" in their name (3), ours counts Wisconsin's districts
      with federal revenue (424). "The average NAEP math score in federally-funded states":
      ours keeps the filter (281.9), the gold averages every state (282.1). Graded by exact
      match, not rated; both were refused before.
    - The answers gained: "Which federally-funded state performs worst on the NAEP math
      exam?" (StudentMathScore) takes the new join. A baseball question's answer did not
      change; its second reading now agrees, so it is no longer refused.
    - The right answer lost (StudentMathScore k01, "when was the average score data last
      collected?") is noise from the prompt change: `gpt-6-luna` twice replied that no year
      column exists, though `year` is listed.
  - **Files:** `docs/baselines/kaggledbqa-dev-warehouse-loo-gpt6luna-{p8on,p122}-2026-12-23.json`.
    The stand-in itself is re-run once, at the end of Phase 12 (12.7).

- **2026-12-23 — PLAN 12.1: P8 on by default (Sam's decision).**
  - **The change.** On OpenAI's own API, `gpt-6-luna`'s second reading now comes from
    `gpt-6.1-terra`. Another model or endpoint keeps reading with its own model, which may
    be the only one it serves. `SECURE_QUERY_CHECK_MODEL` overrides both; `gpt-6-luna`
    reads twice with one model, as every number before this entry did unless it says P8 on.
  - **The evidence** is P8's (PLAN): on the stand-in with 11.4, real errors 16 → 7
    (Genie's 23, p = 0.0015), right 66 → 63, refused 39 → 53. On Spider test 400 (7.3),
    real errors 12 → 3.
  - **Test.** The default pairing, another endpoint, a local provider, and the override; it
    fails on the old code.
  - **Live through `ask()`** on Chinook with the setting unset: each question called
    `gpt-6.1-terra` and `gpt-6-luna` and was answered.

- **2026-12-22 — PLAN 11.4: a certified route is checked like any answer.** The gate took
  two readings that chose the same certified answer as the same query, so nothing checked
  that the certified question is this one. 11.3 found the hole: both readings agreed on
  Kaiga-4's answer for Chinon-A3. With today's prompt, 5 of the 14 wrong answers on
  KaggleDBQA dev on the warehouse (other questions certified) are such routes.
  - **The check.** In that case, one more reading is made with the second reader's client.
    Its prompt has no certified answers, so it cannot route. It is shown the approved query
    as an example ("Use the approved one unchanged only if it answers this question
    exactly") and must reach the same answer; otherwise the question is refused
    (`unstable_answer`). If it shows fewer columns than the approved query, the approved
    answer, cut to those leading columns, must have the same distinct rows.
  - **Cost.** One extra model call, on such questions only; every other question is
    untouched.
  - **Tests.** A confirmed route; a confirming reading with another answer is refused; no
    third reading when the other reading wrote its own query; a narrower confirming reading,
    agreeing and not; rows with values that cannot be hashed compared as a set. On the old
    code four of these six fail. The no-third-reading case and the agreeing narrower one
    pass there too: the old code made no third reading and passed every route. Without the
    leading-columns rule, the agreeing narrower one fails.
  - **Dev, replaying the recorded runs** (only the new call goes to the model):
    - KaggleDBQA dev on the warehouse: 44 / 14 / 7 → 44 / 9 / 12 (right / wrong /
      refused). The 5 routes to another question's answer are refused (5 / 0, p = 0.0625);
      no right answer is lost.
    - Spider dev `--certify-half on`, first version: 659 / 103 / 41 → 653 / 102 / 48 (right
      6 / 0, p = 0.031). In two of the six, the confirming reading showed fewer columns (the
      first names, not the first names and ages). With the leading-columns rule: 655 / 102 /
      46 (right 4 / 0, p = 0.125).
    - Three of those four are car_1 questions whose certified query compares numbers stored
      as text; the references share the flaw. On the data:
      - the highest mpg comes back as the string 'null', not 43.1;
      - the lowest horsepower as amc at '100', not volkswagen at 46;
      - the largest for 3 cylinders as 97, not 110.
      The fourth confirming reading joined another table and chose other columns. One wrong
      route is now refused (wta_1).
    - Pooled: wrong answers 6 / 0 (p = 0.031), right answers 4 / 0 (p = 0.125).
  - **Live through `ask()` on the warehouse** (the catalog without the question's own
    answer):
    - "Which state has the most wildfires?", asked twice. On the first try both readings
      routed to a year question's answer; the confirming reading wrote `GROUP BY STATE`, so
      the question is refused instead of answered with a year. On the second try only one
      reading routed, and the gate refused the disagreement as before.
    - "Which year had the largest number of fires?": both readings routed to "Which year has
      the most wildfires?", and the confirming reading agreed. It is served as "Certified
      answer k01" (2006).
  - **The stand-in, once** (11.2's replies replayed; 30 and 18 new calls):
    - Default: real errors 17 → 16, refused 38 → 39, right 66, acceptable 91.
    - P8 on: 8 → 7, 52 → 53, 63, 86.
    The one change in both arms: "Which kind of release type is the most popular?" had taken
    the answer certified for "What type of musical album is the most popular?"; it is now
    refused. Against Genie's 23 real errors: default p = 0.23, P8 on p = 0.0015.

- **2026-12-22 — PLAN 11.3: the certified SQL shown to the planner; measured, not shipped.**
  Genie's space gets the stand-in's certified pairs as example SQL. The planner saw only
  their questions. The variant shows each certified answer's SQL on one line under its
  question (`docs/baselines/standin-gpt6luna-p113-2026-12-22.prompt.patch`, with a test).
  - **KaggleDBQA dev on the warehouse.** `scripts/kaggledbqa_warehouse_dev.py
    --leave-one-out` gives each of the 65 dev questions the schema's other certified answers.
    65 ×3, P8 off. Right / wrong / refused:
    - no certified answers (11.2's run): 41 / 9 / 15;
    - the questions listed (today): 44 / 14 / 7;
    - SQL shown: 46 / 11 / 8;
    - SQL shown with a stricter routing rule ("only when that SQL answers this question
      exactly, showing, measuring and filtering what it asks"): 42 / 10 / 13.
    The listed questions refuse less than no certified answers (9 / 1, p = 0.022). Five of
    their wrong answers route to another question's certified answer: "Which state has the
    most wildfires?" to the year's, "Where was the last…" to "When was the last…". Shown,
    the SQL drops the clearest of these. No pair differs significantly.
  - **Spider dev, `--certify-half on`** (156 certified, 803 test questions, ×3, values and
    joins). Right / wrong / refused:
    - listed: 659 / 103 / 41;
    - shown: 673 / 99 / 31 (right 14 / 28, p = 0.044; wrong 15 / 11, p = 0.56);
    - stricter rule: 673 / 101 / 29.
    The gain is on the 647 questions with no certified wording: right 511 → 524, wrong 98
    → 93. The three runs overlapped and hit OpenAI's rate limit (HTTP 429). Each was rerun
    from its own recorded replies, so only the lost calls went live and no question errored.
  - **Live through `ask()` on the warehouse** (catalog without the question's own answer).
    "Which state has the most wildfires?" writes its own `GROUP BY STATE` (CA, 189,550, as
    the reference); listed-only had routed it to the year's answer. "Top 5 analyzing labs"
    gives CA1, NY1, WA1, FL1, MI1, as the reference; listed-only had refused it.
  - **The stand-in, once (146 ×3, both arms, fresh replies).** 11 answers no earlier label
    covers were rated: Claude first after checking the data, then gpt-5.1; merged 9 real
    errors and 2 benchmark faults.
    - Default: right 66 → 74, refused 38 → 26 (16 / 4, p = 0.012), real errors 17 → 23
      (1 / 7, p = 0.070), acceptable 91 → 97 (p = 0.33).
    - P8 on: 63 → 64, 52 → 53, 8 → 8, 86 → 85 (each p = 1).
    Four of the 7 new real errors had been answered acceptably and now route to the certified
    answer of another question, e.g. "Which country is Chinon-A3 in?" and "…Kursk-1…" to
    "Which country is Kaiga-4 built in?". Routed cases went from 12 to 18, routed wrong ones
    from 1 to 6. Both readings take the same route, so the gate passes it; P8's second reader
    does not take it. The dev suites have no question that matches a certified question's
    wording but names a different value. So the dev gain did not carry over, and the default
    would make as many real errors as Genie (23). Details:
    `docs/adjudication/README.md`.
  - **Not shipped:** the code is unchanged. What it shows: a route both readings take is
    not checked by the gate. A dev check needs questions that match a certified question's
    wording but name another value.

- **2026-12-22 — PLAN 11.2: a table qualified with the catalog's tenant id is that table.**
  The catalog summary the model reads starts with `tenant=<id>`. On Databricks the model
  often writes that id as the schema (`kaggledbqa_Pesticide.sampledata15`). The validator
  refused it as an unknown table, and its message never said to drop the qualifier. Found in
  the stand-in's trace (24 questions in four schemas lost a reading to it). The stand-in is a
  holdout, so it was measured on dev questions first.
  - **A dev suite on the warehouse.** `scripts/kaggledbqa_warehouse_dev.py` turns the
    stand-in schemas' certified fewshot questions (KaggleDBQA dev, 65 questions) into a suite:
    the certified SQL, already converted and verified, is the reference, and the catalog has
    no certified answers. One live run, 3 repeats, P8 off: 41 right / 8 wrong / 16 refused.
    309 of the 699 replies (in 309 of 390 readings) qualify a table with the tenant id. 295
    of those readings recovered by a regeneration (one extra model call each), and 14 were
    refused (`unstable_answer` 9, `no_stored_value` 3, `validation_failed` 2). The DuckDB dev
    suites never do this.
  - **The fix.** The validator now accepts that one qualifier: the catalog's own tenant id,
    any case, with no catalog part. It drops the qualifier before every check, so the
    allowlist, the row filters and the configured schema apply as for a bare name. Any other
    schema or a three-part name is still refused. Tests: the qualified name validates and
    compiles without it; another schema and a three-part name are refused; the row-filter
    escape probes gain `chinook.Customer`. Both fail on the old code.
  - **Dev, the same replies replayed.** The run needs 395 replies, down from 699 (−43%; 5 new
    prompts answered live). Right / wrong / refused 41 / 8 / 16 → 41 / 9 / 15, each paired
    exact p = 1. No reading is refused for a qualifier now. The new wrong answer had been
    refused: "How much federal funding did Faifaix County, VA schools receive in all forms?"
    now sums `t_fed_rev` where the district is like '%Fairfax%' and `State_Code = 51`. No
    row matches, so it returns NULL against the reference's 126,916.
  - **The stand-in, once (146 ×3, both arms).** It replays 8.2's replies; 54 (P8 off) and 2
    (P8 on) prompts the fix newly reaches went to the live model.
    - Default: 930 replies instead of 1,579 (−41%). Right 66 → 66, refused 41 → 38, real
      errors 15 → 17 (0 / 2, p = 0.5), acceptable answers 90 → 91 (p = 1).
    - P8 on: 930 instead of 1,300 (−28%). Right 62 → 63, refused 55 → 52, real errors 7 → 8
      (p = 1), acceptable 84 → 86 (p = 0.5).
    - Every wrong answer returns rows an earlier label covers, so there are no new packets.
      The two new real errors are two questions that had been refused (GreaterManchesterCrime
      002, WorldSoccerDataBase 003). They return the rows Genie's own wrong answers return;
      with P8 on, the second is refused.
    - One right answer became a refusal (TheHistoryofBaseball 023, default arm). A second
      reading's first draft, refused before for its qualifier and regenerated into a query
      that agreed, now runs as written. It counts awards per player, disagrees, and the gate
      refuses that repeat.
    - Against Genie's 23 real errors: 17 by default (p = 0.33) and 8 with P8 on (p = 0.0041).
      Acceptable answers 91 and 86 to Genie's 121.
  - Checked live through `ask()` on the warehouse with `gpt-6-luna`, on two dev questions.
    Both readings' drafts qualify their tables and now pass on the first attempt; the
    executed SQL has no qualifier. "Provide the list of products with pesticide residues
    detected": 19 products, right. "How many Wisconsin school districts receive federal
    funding?": 424, the rows the recorded runs return. Exact match grades that wrong against
    a reference that counts district names containing 'Wisconsin'.
  - What still refuses on the warehouse dev run with the fix is the planner's own refusals
    (82 readings, 16 questions: a rate with no denominator, an undefined "most effective" or
    "most popular", a word that is a stored value) and the gate (9 readings, 6 questions).
    No validator or warehouse failures are left. Each gate refusal checked is a real
    disagreement: a count against a sum of downloads; a regeneration that hard-coded a state
    code and added a filter; a measure shown by one reading only, which the gate refuses on
    purpose because the answer shown must be confirmed in full. The rest are a reading with
    no query.
  - Files: `docs/baselines/kaggledbqa-dev-warehouse-gpt6luna-p11-{before,after}-2026-12-22.json`,
    `docs/baselines/standin-gpt6luna-p11-{off,on}-2026-12-22.json`, and
    `docs/adjudication/standin-gpt6luna-p11-2026-12-22-labels-by-arm.json`. The replies are
    in `data/kaggledbqa/runs/` (`dbxdev-p11-cache-*`, `standin-p11-cache-*`). pytest 668
    passed.

- **2026-12-22 — PLAN 11.1: second review fixes.** A second code review (high) of Phases
  9 and 10 reported five issues. Each was reproduced on DuckDB before any change.
  - **Non-text columns catalogued as text.** The missing-value rewrite (`LOWER(TRIM(col))`
    before a cast) failed on a column catalogued as text but stored as TIME or TIMESTAMPTZ.
    The catalog builders write types they do not know as text. So `CAST(taken AS DATE)` on a
    TIMESTAMPTZ column raised a binder error where it ran before. The rewrite now reads the
    column as text first (`LOWER(TRIM(CAST(col AS TEXT)))`); the ELSE branch keeps the
    column's own type.
  - **TRY_CAST on comparisons that are not keys.** In a JOIN's ON, a comparison the
    validator takes for no key (`CAST(level AS DOUBLE) = s.threshold`, or two columns of one
    table) became TRY_CAST, so text that is not a number dropped rows. Now only an integer
    cast compared with another table's column becomes TRY_CAST; the validator approves that
    only on a join key.
  - **A text one side read as a number merged keys.** This happened with a cast,
    `CAST(e.ref AS INT) = a.id` with both stored as text, and with none, `e.account_id =
    a.id`, a number against a text one side. DuckDB, SQLite and Databricks read the text as
    a number. When the one side holds '1' and '01', both forms count one event twice. The
    validator now compares each side as the engine will (as cast, else as stored). It
    refuses text read as a number on the one side (`sql.join_cast`, "write the number side
    as text"). The uncast case predates Phase 9.
  - **An integer key cast to 32-bit INT counted as the key.** It can wrap where overflow is
    not an error (Databricks with ANSI mode off). DuckDB and the stand-in's warehouse raise
    CAST_OVERFLOW instead. An integer column now counts as the key only as text or BIGINT.
  - **Not changed: an integer one side written as text.** `CAST(a.id AS VARCHAR) =
    e.account_id` misses text written '1.0', '01' or ' 1'. Reading that text as a number
    instead matches '01', but it is not better everywhere: DuckDB reads '1.5' as 2, a wrong
    match where text matches nothing, and Databricks fails on '1.0' either way. Spider dev
    has six keys stored as a number on one side and as text on the other. All six keep the
    text on the many side, and it holds plain integers (one value is ''). KaggleDBQA has no
    such keys.

  Tests and replays:
  - Each change has a test that fails on the old code (8 cases) and passes on the new.
  - Replays with every reply recorded (no model call, 0 missing): Spider dev 400 ×3,
    KaggleDBQA dev 85 ×3, and the stand-in 146 ×3 in both arms. No verdict, outcome,
    fingerprint or refusal changes. The SQL differs only by the text cast, in 23, 3, 8 and
    9 cases.
  - Checked live through `ask()` with `gpt-6-luna`:
    - Spider car_1 average horsepower: 105.0825, as the reference.
    - Shifts per date on a TIMESTAMPTZ column catalogued as text: 2 and 1. Before the fix,
      a binder error.
    - Total paid per account, where the one side's text keys are '1' and '01'. Both readings
      first wrote the uncast join. The old validator approved it, and it answers 15 for both
      accounts. Now it is refused, rewritten with the number as text, and answered 15 for
      'harbor' alone, which is right.
  - Also checked, no defect: the two-readings gate. Of the 34 distinct dev questions it
    refused on disagreement, 16 differ in row count, 9 in values, and 9 have one reading with
    no query. None differ only in how a value is typed.
  - pytest 666 passed.

- **2026-12-22 — PLAN 10.4 completed: the second rater, and P21 with P8 on.** Sam added
  OpenAI credits, so both waiting runs ran.
  - gpt-5.1 (medium reasoning) rated s014–s018: real error for s017 and s018, benchmark
    fault for the other three. Merged as before (real error if either rater says so), the
    labels are Claude's: 3 real errors, 2 defensible readings. P21's counts are final: real
    errors 16, acceptable answers 101.
  - P21 with P8 on (first readings replayed from the P21 arm's recording, second readings
    fresh from gpt-6.1-terra, no failed call; `docs/baselines/standin-gpt6luna-p21-p8on-2026-12-22.json`):
    74 right, 40 refused, real errors 11 (7.5%, 95% CI 4.3–13.0%), acceptable answers 95.
    Every wrong answer returns rows an earlier label covers.
  - Against Genie's 23 real errors: 7 only ours, 19 only Genie's, 4 both (p = 0.029), the
    first arm under 23 with significance that also answers more than the default. Against P8
    alone (62 / 55 / 7 / 84): right 3 / 15 (p = 0.0075), refused 21 / 6 (p = 0.0059), real
    errors 1 / 5 (p = 0.22). Against P21 alone, P8 trades 5 real errors (6 / 1, p = 0.125)
    for 11 more refusals (7 / 18, p = 0.043).
  - Genie still gives more acceptable answers against every arm (121 to our 95 with both
    switches, p = 0.0001): it answers 144 of 146.

- **2026-12-22 — PLAN 10.5: pull request text for Phases 9 and 10; Phase 10 done.** No pull
  request is open for Phase 9 (the last merged is #19, Phase 8), so one text covers both. It
  is ready for Sam to open (HANDOVER: Sam opens and merges). P8 and P21 stay off; the text
  gives the evidence for each.

- **2026-12-22 — PLAN 10.4: confirming run on the stand-in, with P21 as a third arm.**
  - 10.1's code replays 9.3's recorded replies for both arms (P8 off and on) without a miss,
    and changes no verdict, SQL text or outcome in any of the 146 questions: 10.1's fixes do
    not touch an answer there. 10.2 shipped nothing. So the default and P8 numbers stay 9.3's.
  - P21's prompt variant (`docs/baselines/standin-gpt6luna-p21-2026-12-22.prompt.patch`, not
    shipped), fresh replies, P8 off: 76 right, 29 refused, 41 graded wrong. 36 of the wrong
    answers return rows an earlier label covers; 5 are new (s014–s018), rated by Claude after
    checking the data: 3 real errors (an election rate per ballot, not per player; "the most
    popular release on houston" without the houston tag; a season for "which year") and 2
    defensible readings (MAX salary per award, six awards tied; 10-degree latitude bands).
  - Real errors 16 (11.0%, 95% CI 6.9–17.1%; at most 18 when the second rater runs),
    acceptable answers 101 (at least 99), against the default's 15 and 90 and Genie's 23 and
    121. Paired with the default: right 3 / 13 (p = 0.021), refused 17 / 5 (p = 0.017),
    acceptable 5 / 16 (p = 0.027), real errors 2 / 3 (p = 1; at most 2 / 5, p = 0.45).
    Against Genie: real errors 8 only ours, 15 only Genie's, 8 both (p = 0.21); acceptable
    answers still Genie's (28 only Genie, 8 only ours, p = 0.0012).
  - On the stand-in P21 adds 10 right answers for 1 to 3 more real errors, a better trade
    than KaggleDBQA dev showed (10.3: about as many new wrong answers as right). Each is one
    fresh sample.
  - Not run: the second rater (gpt-5.1) for s014–s018, and the P21 arm with P8 on. The
    OpenAI account ran out of credits during that arm: every gpt-6.1-terra call answered
    HTTP 429 "You have no credits remaining", so its 146 results were discarded. Every
    other run of Phase 10 had no failed model call.
  - Files: `docs/baselines/standin-gpt6luna-p21-2026-12-22.json` (+ `.prompt.patch`),
    `docs/adjudication/standin-gpt6luna-p21-2026-12-22-{packets,packets.key,labels-claude,
    labels-by-arm}.json`, the five packets on the rating page (a sixth set, s014–s018) and in
    `review-desk-key.json`.

- **2026-12-22 — PLAN 10.3: P21 measured on the dev suites, not shipped.** The variant
  changes only the planner prompt: when the catalog lacks something the question needs (a
  rate with no denominator, a quality no column records), answer the closest question it
  does answer and state it in a `reading` field; refuse only when nothing listed relates
  to the question. The code still reads only `sql`, so the reading is not shown. Fresh runs
  (a prompt change alters every request), each paired with a fresh run of the same code
  without it; right / wrong / refused, then cases right or wrong in only one arm:
  - KaggleDBQA dev: 43 / 18 / 24 to 50 / 23 / 12. Right 2 / 9 (p = 0.065), wrong 3 / 8
    (p = 0.23). Measured again on top of 10.2's prompt rule: 44 / 18 / 23 to 52 / 24 / 9,
    right 2 / 10 (p = 0.039), wrong 2 / 8 (p = 0.11). 135 of 542 replies stated a reading.
  - Spider dev (with 10.2's rule in both arms): 326 / 54 / 20 to 328 / 55 / 17, right 8 /
    10 (p = 0.82), wrong 2 / 3 (p = 1). Spider's questions seldom ask for what the data
    lacks.
  - With P8 on (gpt-6.1-terra as the second reader, 10.2's rule in both arms), KaggleDBQA
    dev 41 / 12 / 32 to 43 / 16 / 26: right 6 / 8 (p = 0.79), wrong 0 / 4 (p = 0.125). P8's
    own effect in the same runs, 44 / 18 / 23 to 41 / 12 / 32 (wrong 6 / 0, p = 0.031),
    repeats 9.1: fewer wrong answers, more refusals.
  - The 8 new wrong answers (P21 alone, read against the data, not adjudicated) are mostly
    not close readings. Three answer "the most crimes at a location" for a street, a
    neighborhood (the table has a neighborhood code) or one street's rate (that one returns
    the street's name). "The top 20 instrumental albums since 2000" drops 'instrumental';
    "the top 20 pop albums" looks for 'pop' in album names, not the tag that stores it;
    "what type of album is the most popular" answers 'album'. One adds a "Manchester" filter
    to a table that is all Greater Manchester; one counts another table's rows for "entries
    of each food".
  - Six of the 9 new right answers take the reading the references take: the most recorded
    burglaries for a burglary rate, the most tests for the "most used" pesticides, the
    method used most often for the "most effective". The other three were refused before
    for other reasons (a decline over "in Manchester", two pairs of readings that
    disagreed).
  Recorded in P21; 10.4 runs it on the stand-in, where the gap to Genie is measured.

- **2026-12-22 — PLAN 10.2: a word the planner says the data lacks, stored as a value:
  measured, rejected.** Two designs; neither meets the bar (refusals fall, wrong answers do
  not rise), so the code is unchanged.
  - The planned design: when the planner declines, one bounded lookup per table for words of
    the question stored as a whole value of a text column, then one more try with the column
    named. Replayed on KaggleDBQA dev (recorded replies, so only the change differs) it made
    44 / 14 / 27 (right / wrong / refused) into 45 / 18 / 22: one more right answer
    (`USWildFires_001`) and four more wrong ones. Everyday words are stored values ('in' is a
    state code, 'to' a commodity code, 'the' a tag, 'type' an artist), and one hit per
    column kept 'the' where 'pop' was stored: `WhatCDHipHop_003` filtered on "what", "are"
    and "the"; `Pesticide_012` and `_013` listed every sample's state with no sample id.
    Spider dev unchanged.
  - In its place, one prompt rule: a word of the question may be a value stored in a text
    column; every value written is checked against the data. A prompt change alters every
    request, so it was measured fresh, beside a fresh rerun of the unchanged code. That rerun
    alone moved 8 KaggleDBQA dev cases from the recorded run (44 / 14 / 27 to 43 / 18 / 24).
    With the rule: 44 / 18 / 23 against that rerun (only-one-side right 3 / 4, wrong 2 / 2,
    p = 1), and Spider dev 326 / 54 / 20 against the recorded 326 / 56 / 18 (p = 1 /
    0.625). The question it was for, "What are the top 20 pop albums?", was still refused,
    and "the top 20 instrumental albums since 2000" was answered once by searching album
    names for "instrumental" instead of the tag.

- **2026-12-22 — PLAN 10.1: review fixes for Phase 9.** A code review of Phase 9 (high
  effort) reported five issues. Each was reproduced first; four were real, and each now has a
  test that fails on the old code and passes on the new:
  - A text key on a join's one side read as an integer counted as that key, though it merges
    keys ('01' and '1'; DuckDB rounds '1.5' to 2), so a many-side row could join two and a
    SUM count it twice. It is now the key only on the many side; on the one side the model
    is told to write the number side as text (`sql.join_cast`).
  - On Postgres `CAST(… AS VARCHAR(1))`, `CHAR` (CHAR(1) there) and `BIT` counted as the key,
    as did Databricks `INT8` (TINYINT). Only whole integers and unbounded text do now.
  - A filter in a JOIN's ON (`CAST(level AS DOUBLE) = 12`) became TRY_CAST, so text that is
    not a number dropped rows instead of failing. Only a key comparison does now.
  - Value grounding rewrote the missing-value markers ('n/a' into a stored 'N/A'), so a
    marker failed the cast again. The markers are now added after grounding.
  - Not reproduced: the fan-out check trusting a rounding cast; the join check refuses it
    first.
  Found while fixing the last one, and fixed: grounding replaces a literal everywhere it
  occurs, so 'rock' compared with two columns, stored as written in one, was rewritten in
  both. Dev replays (every reply recorded, no model call): Spider dev 326 / 56 / 18 and
  KaggleDBQA 44 / 14 / 27, the same SQL and outcomes case for case. Live through `ask()`
  with `gpt-6-luna`: the `employee_hire_evaluation` bonus question still answers ("Louis
  Deacon"; the model cast the many side's text key to INT, which stays allowed). pytest 659
  passed.

- **2026-12-22 — PLAN 9.4: pull request text for Phase 9; Phase 9 done.** Phase 8 reached
  `main` by pull request #19 (first written here as no pull request yet, with one text for
  both phases). The text for 9.1–9.3 is ready for Sam to open (HANDOVER: Sam opens and
  merges). Checking it against the 9.1 traces corrected 9.2's entry: 58 of 66
  database rejections on Spider dev and 13 of 17 on KaggleDBQA were a marker, not 63 and 17.

- **2026-12-22 — PLAN 9.3: the confirming runs replayed with 9.1 and 9.2.** The model replies
  that 7.3 and 8.2 recorded, replayed with today's code (no model call), both arms each:
  - **Spider test 400: no answer changes** in either arm (311 / 40 / 49 by default, 300 / 31 /
    69 with P8). Nine queries now carry the marker check and return the same rows; test_0996
    returns another sample of its capped 10,000 rows, as it does on every run. Real errors stay
    12 and 3.
  - **The stand-in, on the warehouse:** 5 questions refused in 8.2 are answered in both arms;
    the warehouse had rejected `CAST(Capacity AS DOUBLE)` or `CAST(concen AS DOUBLE)` on a
    stored ''. Three are right (GeoNuclearData 000, 018, 020). "What nuclear station has the
    largest capacity?" names Taishan-1 (1660 MW, tied with Taishan-2) where the reference sorts
    the text and names Shin-Kori-1 (998): benchmark fault for both raters. "The top 10
    commodities that have the highest residue" ranks by the largest single residue where the
    reference sums them: Claude defensible reading, gpt-5.1 real error, merged real error.
    Default 63 / 46 / 14 → **66 right / 41 refused / 15 real errors** (10.3%, 95% 6.3–16.3%),
    acceptable answers 86 → 90; P8 on 59 / 60 / 6 → **62 / 55 / 7** (4.8%, 2.3–9.6%), acceptable
    80 → 84. Against Genie's 23 real errors: default only ours 10, only Genie's 18, both 5 (p =
    0.19); P8 on 5, 21 and 2 (p = 0.0025). P8 on against off: real errors 15 → 7 (p = 0.022),
    refusals 41 → 55 (p = 0.004).
  Model ratings; no person has rated these. The two new packets are on the rating page (s012,
  s013; 290 packets now). Files: `docs/baselines/standin-gpt6luna-p9-{off,on}-2026-12-22.json`,
  `docs/adjudication/standin-gpt6luna-p9-2026-12-22-*`.

- **2026-12-22 — PLAN 9.2: a missing-value marker is read as missing.** 58 of the 66
  database rejections on Spider dev and 13 of the 17 on KaggleDBQA (9.1's replay; first
  written here as 63 and 17, corrected in 9.4) are one error: a text column that holds
  numbers also stores 'null' or '' (car_1 `Horsepower` and `MPG`, wta_1 `player_id`,
  KaggleDBQA `concen`, `birth_year`, `death_year`), and the cast to a number stops at the
  first one (for wta_1, the database's own cast when a text key meets a number key). The
  rest: 5 dates written 19800930, 3 lists mixing numbers and text, 4 '1,046'. The person was
  told "Could not produce a valid query",
  which no rewording fixes. The rewrites now read a marker ('', 'null', 'none', 'nan',
  'n/a', 'na', trimmed, any case) as NULL before a cast of a text column to a number or a
  date, so it is left out as a missing number is; other text that is not a number ('1,046',
  a date in another format) still fails and the question is still refused. In a join's ON
  the cast becomes TRY_CAST: text that is not a number equals no number key. The model's own
  TRY_CAST and casts of other columns are left alone, and no statement is added. Paired, the
  same replies replayed: **Spider dev 326 / 47 / 27 → 326 / 56 / 18**; **KaggleDBQA 43 / 13 /
  29 → 44 / 14 / 27** (Pesticide_000 now right). All 10 answers the grader now calls wrong
  are right on the data. The references run on SQLite, which compares these columns as text,
  where 'null' sorts above every digit and counts as 0 in arithmetic:
  - "cars with horsepower over 150": the reference counts 281 of 406 cars (a text
    comparison); the data has 49 (two wordings);
  - "the car with the highest mpg": the reference's citroen has MPG 'null'; the highest is
    mazda's 46.6;
  - "the largest horsepower among 4-cylinder cars": the reference's ford has 'null'; the
    largest is 115 (two wordings);
  - "the maximum mpg" of a group: the reference answers the text 'null'; the data 43.1 (two
    wordings);
  - "the average horsepower before 1980": the reference counts its two 'null's as 0
    (111.13); we leave them out (111.84);
  - "the average lifespan of a player" (KaggleDBQA): the reference reads '' as year 0 and
    answers −943 years; we answer 68.1;
  - wta_1 471, "total ranking points for each player": we total per player, the reference
    per first name.
  On dev these are explained, not rated; 9.3 rates what changes in the confirming runs. Not
  handled: a comparison across types written without a cast (wta_1 460 still fails on a ''
  key). Checked live through `ask()` with `gpt-6-luna` on the Spider car_1 copy: 49 and
  111.84, where both questions were refused.

- **2026-12-22 — PLAN 9.1: a join key compared through a cast is that key.** Replaying the
  latest dev runs with each rejected query's message kept (Spider dev 400 ×3 of 6.2;
  KaggleDBQA fewshot with docs of 5.7, P8 off; both reproduce their recorded verdicts case
  for case) shows why "Could not produce a valid query" refusals happen. On Spider dev 88 of
  the 2,400 readings ended without a valid query (66 rejected by the database), and 15 of
  the 31 refused questions were refused for it; on KaggleDBQA 18 of 510 (17 by the
  database), 4 of 29. Two causes are not about the question. One: when a key is stored as
  a number in one table and as text in the other (Spider copies type each column by its
  values), DuckDB needs a cast, and the validator took only bare columns in a join, so
  `CAST(e.Employee_ID AS TEXT) = v.Employee_ID` was refused (8 questions; the other cause is
  9.2). Now a cast of an integer or text key column to an integer or text type counts as
  that key in the join and fan-out checks; the database's own comparison of the two types
  would merge no more keys. A cast of a float or a date key is not that key (it can join
  other rows), and the fan-out check still applies through the cast. Paired, the same
  replies replayed: **Spider dev 322 / 47 / 31 → 326 / 47 / 27** (right / wrong / refused;
  four refusals right, none wrong: concert_singer 24 and 25, employee_hire_evaluation 279
  and 280; exact McNemar p = 0.125); KaggleDBQA no change, P8 off (43 / 13 / 29) or on (40 /
  11 / 34). The two other cast-join questions (wta_1 460 and 471) now pass the validator and
  fail at the database on keys stored as '' (9.2). Checked live through `ask()` with
  `gpt-6-luna` on the Spider `employee_hire_evaluation` copy: both wordings of the bonus
  question are answered ("Louis Deacon") with the cast join, where they were refused.

- **2026-12-22 — PLAN 8.4: pull request text for Phase 8; Phase 8 done.** Phase 7 reached
  `main` by pull request #18. The text for 8.1–8.3 is ready for Sam to open (HANDOVER: Sam
  opens and merges).

- **2026-12-22 — PLAN 8.3: one rating page for a person.** The page of 2026-11-16
  ([Answer Review Desk](https://claude.ai/artifact/6UkhAdjYkdHQAfstMZTNNj), private to its owner) now holds every open blind packet
  behind the headline numbers, 288 in five sets (Spider head-to-head; the stand-in
  head-to-head; the 7.2 tie re-grade; every wrong answer of the 7.3 Spider test run; the 8.2
  stand-in run's new ones), picked from a list that shows how many are rated. Packets show
  the reference's rows without its LIMIT and the row-limit note where they apply. The first
  139 keep their ids, so the 2 ratings already saved stay (r002 and r105, Genie's answers,
  both rated benchmark fault; the model labels were defensible reading and real error). Key:
  `docs/adjudication/review-desk-key.json`. Checked by running the page's script on a stub
  page with the new packets.

- **2026-12-22 — PLAN 8.2: the stand-in head-to-head with P8 on.** The stand-in's 146
  questions x3 on Databricks with fresh model replies: today's default (A) and `gpt-6.1-terra`
  as the second reader (B, replaying A's first readings), against Genie's answers of
  2026-11-22. A wrong answer reuses a label when it returns the same rows as one labelled
  before for the same question; 11 new ones rated by Claude and gpt-5.1 (agree 9 of 11,
  merged as before). Real errors: A 14 (9.6%, 95% 5.8-15.5%), B 6 (4.1%, 1.9-8.7%), Genie 23
  (15.8%, 10.7-22.5%). Paired, B removes 9 and adds 1 (p = 0.022); right answers 63 -> 59
  (p = 0.22); refusals 46 -> 60 (p = 0.004). Against Genie's real errors: A 9 only ours, 18
  only Genie's (p = 0.12, not significant); B 4 and 21 (p = 0.0009). Acceptable answers
  (right, defensible or benchmark fault): A 86, B 80, Genie 121. Today's default made more
  real errors than the run of 2026-11-22 (14 vs 10; it answered 100 questions, that run 94).
  Of the 7 it made on questions that run refused, 5 were refused in some repeats and let
  through in another: a case counts wrong if any repeat is, so the sampled second reading
  makes the count move from run to run. B refused those 5 in every repeat. Model ratings,
  not human. Files: `docs/baselines/standin-gpt6luna-p8-{off,on}-2026-12-22.json`,
  `docs/adjudication/standin-gpt6luna-p8-2026-12-22-*`.

- **2026-12-22 — PLAN 8.1: an answer cut by the row limit says so.** The engine marked an
  answer truncated only when its own fetch limit cut it. The kernel's LIMIT (catalog
  `max_limit`) stops the query first, so an answer cut there said "Rows returned: 1000" and
  nothing more (Chinook demo: 1,000 of 3,503 tracks). Now the kernel records a LIMIT it
  imposed (`CompiledQuery.row_cap`) and the engine marks an answer that reaches it truncated:
  "Rows returned: 1000 (truncated)", and in the audit row. A LIMIT the question asked for is
  not marked. Adjudication packets now carry the same fact. Re-rated the one rated answer it
  touches (Spider test_0996, 7.3: right SQL, 10,000 of at least 11,633 names): Claude benchmark
  fault, gpt-5.1 real error, merged real error. So Spider test 400 stays at 12 real errors
  (default) and 3 (P8 on); counting an announced cut as no error, 11 and 2. P10's product
  question (cut, refuse or page through) stays Sam's.

- **2026-12-22 — PLAN 7.5: pull request text for Phase 7.** `main` already had Phase 6 (a
  fast-forward to `c1166bc`), so the text covers 7.1–7.4. Sam opens the pull request.

- **2026-12-22 — PLAN 7.3: P8's confirming run on Spider test 400.** Same 400 questions (seed
  0), ×3, `gpt-6-luna`, `--values --joins`. Arm A is today's default (the second reading by
  `gpt-6-luna` at temperature 0.7). Arm B sets `SECURE_QUERY_CHECK_MODEL=gpt-6.1-terra` and
  replays A's recorded first readings, so only the second reader differs (1,265 replies
  replayed, 1,224 live). By exact match: A 311 right / 40 wrong / 49 refused, B 300 / 31 / 69.
  Paired: right only A 16, only B 5 (p = 0.027); wrong only A 11, only B 2 (p = 0.023).
  Rated: 33 of the 44 distinct wrong answers reuse a label from an earlier round on the same
  rows; gpt-5.1 at medium and Claude rated the other 11 and agree on all 11; real_error if
  either says so. **A 12 real errors (3.0%, 95% 1.7–5.2%), B 3 (0.75%, 0.3–2.2%)**. The 9 B
  removes are all real errors in A, and B adds none (exact McNemar p = 0.004). Answer rate
  (right answers): A 77.8%, B 75.0%. Against the bar, B clears 70% and its upper bound, 2.2%,
  is one real error short of ≤ 2% (2 in 400); A misses on wrong-rate. Two of B's three are
  real errors only through the merge: the developer rated the same answers benchmark faults
  in October (a reference that compares text; the 10,000-row cap, which no answer discloses,
  P10). Removed by B: a join that can never return a row, a sort on single rentals instead of
  totals, a wrong column counted (two), distinct citing papers for citations, conferences
  for papers, a role filter not asked for, an inner join dropping a group, DISTINCT merging
  rows. Cost: about 1.2 right answers for each real error removed (11 net for 9); the
  number of model calls is the same. **Recommendation: turn P8 on.** It is the only measured
  change that brings Spider test near the bar; Sam decides (PLAN P8). Model ratings; no person
  rated these. Files: `docs/baselines/spider-test400-gpt6luna-p8-{off,on}-2026-12-22.json`,
  `docs/adjudication/spider-test-gpt6luna-p8-2026-12-22-*`.

- **2026-12-22 — PLAN 7.4: the catalog draft from Unity Catalog and the drift check, run
  live.** On the stand-in workspace, all eight schemas: the draft and its drift check take 5–8
  s together, and the check is clean against each approved catalog. A catalog column renamed
  to one the warehouse lacks is reported `BREAKING`, exit 1. One fix: tables Databricks loads
  from files carry `_rescued_data` (input that did not fit the schema); the draft offered it
  as a column and every drift check listed it as new. It is now skipped. The draft's joins
  differ from the stand-in catalogs, which hold KaggleDBQA's declared keys. StudentMathScore
  gains two (state code, state name) that its head-to-head catalog lacked; we refused 10 of
  its 15 questions there. TheHistoryofBaseball gets 1 of 4: 1, 5 and 1 player ids in
  `hall_of_fame`, `salary` and `player_award_vote` are not in `player`, so the "every value
  stored" test fails. WhatCDHipHop gets 0 of 1: `tags.id` → `torrents.id` holds in the data,
  but `id` = `id` is never linked by name, by design. An owner's review adds such joins. Not
  run: the Docker image (Docker is not installed here) and OIDC (no identity provider).

- **2026-12-22 — PLAN 7.2: the head-to-head answers the 6.1 re-grade newly flagged, rated.**
  16 answers, 19 blind packets (three Genie cases answered two ways), in
  `docs/adjudication/genie-h2h-regrade-2026-12-22-*` (method in its README). gpt-5-2025-08-07
  is retired; `gpt-5.1-2025-11-13` at medium reasoning replaces it (it agrees with gpt-5 on 61
  of gpt-5's 75 stand-in packets, error vs not) and Claude is the second rater, not blind;
  real_error if either says so. Models only; no person has rated these. New real errors: ours
  1 of 4, Genie's 7 of 12. **Stand-in head-to-head, real errors of 146: ours 10 (6.8%, 95%
  3.8–12.1%), Genie 23 (15.8%, 10.7–22.5%)**; paired by question, only ours 8, only Genie's
  21, both 2: exact McNemar p = 0.024. With gpt-5.1 alone rating all 94 packets: 7 vs 28 (p =
  0.0002). Per answer given, 10 of 94 (10.6%, 5.9–18.5%) vs 23 of 144 (16.0%, 10.9–22.8%):
  the intervals overlap, so much of the lead comes from refusing (52 vs 2). Genie gives 121
  acceptable answers to our 84. Spider head-to-head: none of the 4 new packets is a real
  error, so 16 vs 28 stands. `scripts/adjudicate.py rate` takes `--reasoning-effort`.

- **2026-12-22 — PLAN 7.1: NULLs sort last on every engine (P9).** Databricks puts NULLs
  first in an ascending sort, so "the lowest X" could answer a row with no X. The rewrites of
  model-written SQL now mark such a sort `NULLS LAST`, the order DuckDB uses in both
  directions; a query that asks for `NULLS FIRST` keeps it, and certified answers still run
  as approved. On the warehouse, "the lowest `PSH`" (WorldSoccerDataBase) answered NULL and
  now 1.03. Nothing changes on DuckDB, where every dev suite runs. The stand-in's 146
  questions replayed from their recorded SQL: same outcome 146 of 146, same statements; only
  1 of their 107 queries sorts ascending, on a count, so this set could not show the gain.

- **2026-12-22 — PLAN 6.2: a second reading that shows more columns no longer counts as a
  disagreement (P19).** The gate compared each reading at its own width, so when the second
  reading showed a column the first did not (the ranking measure the first left to the
  kernel, or a detail) the fingerprints could not match even when the rows did. When they
  differ, the gate now also compares the first reading's columns with the second's first as
  many; the answer shown is still confirmed column for column, and the rows are the ones the
  gate already ran (no statement added). Measured paired, the same model replies in both arms
  (right / wrong / refused):
  - Spider dev 400 ×3, recorded live with the change (2,492 replies) and replayed without
    it: 321 / 47 / 32 → **322 / 47 / 31**. One question gained (`dev_0496_battle_death`:
    one reading showed `killed, injured`, the other the same rows and `note`; both right).
    The replayed run with the change equals the live one on all 400.
  - KaggleDBQA fewshot with docs, replayed from `data/kaggledbqa/runs/p8-cache.jsonl`: no
    change with P8 off (43 / 13 / 29); with P8 on 39 / 11 / 35 → 40 / 11 / 34
    (GeoNuclearData 000, the case 5.8 found).
  Wrong answers: no change anywhere. The fallback changed 3 of 1,710 asks (400 ×3, and 85 ×3
  in each P8 arm), each a refusal turned into an answer graded right. Small, as expected:
  the gate's other refusals are real disagreements.

- **2026-12-22 — PLAN 6.1: the grader checks a LIMIT tie on the reference's own sort values
  (P20).** The old rule compared the numbers each row shows. When the reference showed none,
  any real rows passed; a tied row that showed a different id or grade failed. Now the
  reference re-runs without LIMIT with its ORDER BY values selected, and an answer is a valid
  tie when its rows are distinct reference rows carrying the top N's values. With no ORDER BY
  every row ties; when the values cannot be selected (DISTINCT, a star, a set operation) the
  old rule stands but accepts no tie it cannot check. One reference in all suites has a
  second ORDER BY term (a date by year, month, day), and it needs all of them. Every
  recorded run re-graded, right / wrong / refused (the old rule reproduces every stored
  verdict of the November and December runs; "Claude's reading" is a model's, not a person's):
  - **Spider dev 803** (2026-11-22): 629 / 105 / 69 → 632 / 101 / 70. Four real ties the
    old rule failed on a shown id or grade (three templates at 2 documents, four grades at 4
    students, two students at 3 enrollments); one now counts as refused, as its other two
    attempts were. Spider dev 400 ×3 (P16): no change.
  - **Spider test 400**: 307 / 40 / 53 → 306 / 41 / 53 (2026-11-12) and 310 / 38 / 52 →
    309 / 39 / 52 (2026-11-13). `test_0296` is a real tie (five customers at 2 orders) that
    the conservative merge rated a real error, so real errors become 13 of 400 (3.25%, 95% CI
    1.9–5.5%) and **14 of 400 (3.5%, 2.1–5.8%)**. `test_2009`/`2010` were right only through
    the hole: the reference sorts a text column as text ('714' above '1307') and the answer
    sorted numbers and named the real best seller. Claude's reading: a reference fault.
  - **KaggleDBQA** (2026-11-21): test with docs 74 / 43 / 65 → 68 / 49 / 65, without 69 / 34 /
    79 → 67 / 36 / 79; fewshot with docs 42 / 14 / 29 → 41 / 15 / 29, without no change. All
    were right only through the hole. Real errors in Claude's reading: streets named Salford
    where the question names the area (GreaterManchesterCrime_002); the award of the single
    highest salary, picked alphabetically among that player's awards (TheHistoryofBaseball_010);
    the most popular release type where the question asks for a tag, passed because a tag
    "album" exists (fewshot WhatCDHipHop_005). Defensible: distinct samples or players where
    the reference counts rows (Pesticide_020, TheHistoryofBaseball_021), a rate where the
    question says likelihood (_020), summed downloads where the reference orders by one
    arbitrary row per artist (WhatCDHipHop_012). The 5.8 replays change no answer; the
    three readings 5.8 found through the hole now grade wrong.
  - **Chinook dev and Northwind**: no change in the recorded live runs (the mock refuses
    every LIMIT question).
  - **Stand-in head-to-head** (146, re-run on the warehouse, both systems): Secure Query 66 /
    27 / 53 → 65 / 29 / 52, Genie 96 / 48 / 2 → 86 / 58 / 2. Ours: Pesticide_020 above and
    TheHistoryofBaseball_010 (one attempt of three, refused before). Genie's ten were all right
    only through the hole. Real errors in Claude's reading: Hamaoka-6, a planned plant that
    shares older reactors' coordinates, as the first BWR built; crimes on streets named
    Salford; only districts with Wisconsin in the name; "houston" in titles instead of the
    tag; one attempt ranked by downloads instead of releases. Not errors: MAGNOX where the
    reference's top model is blank (114 plants), the lowest average concentration where the
    reference's lowest sum puts a country with no measurement first, a likelihood rate,
    distinct players, albums for "CDs". If that holds, real errors are **10 vs Genie 21**
    (rated 9 vs 16) and acceptable answers 84 vs 123. Nobody else has rated the 12 new ones.
  - **Spider head-to-head** (532): Secure Query 416 / 65 / 51 → 414 / 67 / 51, Genie 458 /
    74 / 0 → 456 / 76 / 0: the same two `aan_1` questions in both, where both count distinct
    papers and the reference counts author-list rows. Real errors unchanged in Claude's reading.
  The recorded files are left as they were run; these figures replace theirs where cited.

- **2026-12-22 — PLAN 5.4–5.6 on Databricks.** The stand-in's 146 questions (KaggleDBQA
  test, eight schemas), replaying the SQL Secure Query wrote on 2026-11-22, on the warehouse
  with its query result cache off (both versions run the same statements) after one warm-up
  pass. 5.4 code (commit `57ca2c0`) vs now: same outcome **146 of 146**; statements 664 →
  192 (**−71%**; lookups 340 → 84, gate runs 216 → 108, final runs 108 → 0), 4.55 → 1.32
  a question; warehouse time 170 s → 52 s (**−69%**; a question p50 0.77 → 0.25 s, p90
  2.50 → 0.85 s); the time a question spends outside the model, mean 0.70 → 0.38 s (p90
  1.40 → 0.86 s). The model's two calls are not in these times.

- **2026-12-22 — PLAN 5.9: the live smoke passes; P9 confirmed on the warehouse.** With
  the replaced token, `scripts/databricks_smoke.py` passed against a workspace for the first
  time (read-only, stand-in schema `kaggledbqa_geonucleardata`, the developer's token as
  the end user's): allowlist validation, execution as that user and an Evidence Bundle that
  verifies (`ok rows=1`). P9 on the warehouse (DBSQL 2026.49), in
  `kaggledbqa_worldsoccerdatabase.football_data` (179,571 rows, `PSH` NULL in 119,261, as
  in the local copy): `ORDER BY PSH LIMIT 1` returns NULL; with `NULLS LAST` it returns
  1.03, the row DuckDB returns; `ORDER BY PSH DESC LIMIT 1` returns 36.0. So "the lowest X"
  over a column with NULLs answers NULL on Databricks unless the query filters NULLs out or
  orders them explicitly. None of our recorded stand-in answers hit it (the offline check
  below). Whether the kernel should make NULL order explicit is P9, Sam's decision.

- **2026-12-22 — PLAN 5.8, live: what a disagreement holds.** One live run of KaggleDBQA
  fewshot with docs (85 questions ×3, `gpt-6-luna`, values and joins on; result match, not
  adjudicated; `data/kaggledbqa/runs/p8-off.json`). With the product's second reading (the
  same model at temperature 0.7), 7 questions were refused because the readings disagreed
  (each question's last refused repeat). Reading 1 was right in 1, the second reading in 2
  (one wrote no query), at least one of them in 3, both in none. So here the refusal mostly
  stops a wrong answer (reading 1 wrong in 6 of 7), and showing both readings (P6) would
  offer a right answer in 3 of 7, each time beside a wrong one. With `gpt-6.1-terra` as the
  second reader (the 5.7 run): 13 disagreements, reading 1 right in 6, terra in 2, at least
  one in 7. The harness prints 2 / 2 / 3 and 7 / 4 / 7: three of those readings pass only
  through a grader hole (P20) and are not ties. Fixed on the way: `either_right` skipped a
  disagreement whose second reading wrote no query, where the first may still be right
  (test added). Two findings, both in the parking lot: two identical answers refused because
  only one reading showed the measure as a column (P19), and the grader hole (P20). The
  earlier offline count (reading 1 right in 23 of 48) stands: the 19 of those 23 that the
  run reports keep are exact matches, not ties.

- **2026-12-22 — PLAN 5.7, second half: P8 on KaggleDBQA fewshot with docs.** Live, 85
  questions ×3, `gpt-6-luna`, values and joins on, result match, not adjudicated
  (`data/kaggledbqa/runs/p8-off.json`, `p8-on.json`). Without P8 the run gives 43 / 13 / 29
  right / wrong / refused, against 42 / 14 / 29 on 2026-11-21. The two runs share one reply
  cache (`--llm-cache`): the second replayed 259 recorded replies and asked the model 255
  times, one `gpt-6.1-terra` reply per repeat, so the comparison is P8 alone. Without →
  with: right 43 → 39 (4 lost, none gained, **exact McNemar p = 0.125**), wrong 13 → 11 (4
  removed, 2 added, **p = 0.69**), refused 29 → 35; 10 of 85 questions changed. The same
  direction as Spider dev, at 2 right answers lost for each wrong one removed (1.5 there),
  and not significant at this size. Replaying both runs offline gives every verdict again.
  P8 stays off; turning it on is Sam's decision (P8).

- **2026-12-22 — PLAN 5.4–5.6 on KaggleDBQA fewshot with docs.** The suite the plan named
  for the cost baseline, run on DuckDB with the SQL its 2026-11-21 run recorded (85
  questions): 2.07 model calls a question of about 3,900 characters each (about 1,000
  tokens). 5.4 code vs now: same outcome **85 of 85**, statements 232 → 72 (**−69%**;
  lookups 64 → 16, gate runs 112 → 56, final runs 56 → 0), 2.73 → 0.85 a question. The
  prompt-cache share was not measured (it needs a live model), so prompt order is unchanged.

- **2026-12-22 — PLAN 5.9 blocked; P9 checked offline.** `scripts/databricks_smoke.py`
  (read-only, stand-in schema `kaggledbqa_geonucleardata`) fails: the workspace rejects the
  token in `.env` ("Invalid access token"), as does every Databricks call. The P9 check was
  done offline instead. Of 716 recorded stand-in attempts (both systems, 2026-11-22), 6 end
  in an ascending `ORDER BY … LIMIT`. Each was re-run on the local DuckDB copy under DuckDB's
  NULL ordering and under Databricks' (NULLs first ascending). Secure Query's three (one
  question, three repeats) give the same row both ways, and so do two of Genie's. Genie's
  third (Pesticide 033) changes its first row, and that answer was already graded wrong. So
  P9 changed no recorded answer of ours. The warehouse check stays open for 3.3.

- **2026-12-22 — PLAN 5.8, code: a disagreement keeps both readings.** An `unstable_answer`
  refusal now carries the second reading's query (`PlannerResult.second_blocked`), and the
  eval harness scores it like the first: `second_right`, `second_wrong` and `either_right`
  under `by_refusal_code`, and `second_blocked` / `second_sql` per case in `evals.run
  --json`. Until a live run, only reading 1 is known. In the recorded dev-side runs (Spider
  dev P16, KaggleDBQA fewshot and test with docs; each case's last refused repeat, result
  match, not adjudicated), **reading 1 was right in 23 of 48 disagreements** and wrong in
  25; Spider test 400 (2026-11-13), 6 right and 10 wrong; the stand-in head-to-head, 7 right,
  7 wrong and 4 unscored of 18 refused questions. So a refusal on disagreement costs a right
  answer about half the time. Showing both readings (P6) would offer a right answer in at
  least 23 of the 48 and at most all of them. How often only the second reading is right
  needs the live run, which waits for an OpenAI key.

- **2026-12-22 — PLAN 5.7, first half: P8 measured as a paired test.** The recorded Spider
  dev 400 runs of 2026-11-14 (gpt-6-luna, 3 repeats, harness verdicts by result match, not
  adjudicated), with and without `gpt-6.1-terra` as the second reader, compared case by case
  with `compare_runs.py`: right 300 → 281 (27 lost, 8 gained, **exact McNemar p = 0.0019**),
  wrong 42 → 29 (14 removed, 1 added, **p = 0.00098**), refused 58 → 90. Both changes are
  real at this size. It costs about 1.5 right answers for each wrong answer it removes (19
  net right for 13 net wrong): precision among answers rises from 87.7% to 90.6% and the
  answer rate falls from 85.5% to 77.5%. For scale, two runs with identical settings (Spider
  dev certify-half, 803 questions, 2026-11-22) differ on 22 cases (2.7%; p = 0.42 and 0.11);
  P8 changed 50 of 400 (12.5%). The second half, KaggleDBQA fewshot with docs, needs a live
  model, and the OpenAI key has expired.

- **2026-12-22 — PLAN 5.6: the answer is the run the gate checked.** `ask()` keeps reading
  1's gate run (same options as the old final run, now with the question hash in its audit
  row) and `_finish` answers from it instead of running the SQL again. `/ask/execute` and
  clients without a second reader still execute in `_finish`. Against 5.5: Chinook dev,
  same outcome 134 of 134, statements 285 → 168 (−41%); Spider dev, same outcome 399 of
  400 plus the capped sample, 870 → 498 (−43%). **5.5 and 5.6 together, against 5.4:
  statements per question 4.14 → 1.25 on Chinook dev (−70%) and 4.03 → 1.25 on Spider dev
  (−69%)**; DuckDB warehouse time per question 38 → 15 ms and 37 → 15 ms. A capped answer
  with no total order is now the sample the gate compared, where the shown answer used to
  be a fresh sample. The Databricks saving, where every statement is a round trip, is not
  measured (the token is rejected).

- **2026-12-22 — PLAN 5.5: each distinct query runs once per question.** The two readings
  share one memo in `plan_sql_question` (`_OncePerQuery`): a value lookup or an answer query
  already run, or running, for this question is not sent again, and a failure is shared the
  same way. Measured with `scripts/cost_profile.py` against the 5.4 code: Chinook dev, same
  outcome **134 of 134**, statements 555 → 285 (**−49%**; lookups 204 → 51, gate runs 234 →
  117). Spider dev (the 400 P16 questions), same outcome 399 of 400, statements 1,610 → 870
  (**−46%**; lookups 494 → 126, gate runs 744 → 372). The one difference is not the change:
  a 1,504-row answer with no ORDER BY is capped at 1,000 rows, and each run returns a
  different 1,000 (20 runs, 20 fingerprints). The profiler now counts such capped samples
  apart. The mock eval on Chinook dev gives the same verdicts on all 134 cases. Each answer
  still runs once more in `_finish` (5.6).

- **2026-12-22 — PLAN 5.4: cost per question measured.** `scripts/cost_profile.py` runs a
  suite through `ask()` with the model's replies fixed in advance (each case's reference SQL,
  or with `--recorded` the SQL a past run executed) and counts model calls, prompt size and
  warehouse statements by kind, with p50 and p90. DuckDB, both readings given the same reply:
  Chinook dev (134 questions, reference SQL) makes 2.0 model calls of about 7,100 characters
  each (about 1,800 tokens) and runs **4.14 statements a question** (1.52 value lookups, 1.75
  gate runs, 0.87 final runs; p50 3, p90 7). Spider dev (the 400 questions of the P16 run,
  replaying its SQL) makes 2.04 calls of about 2,900 characters and runs 4.03 statements
  (1.24 lookups, 1.86 gate, 0.93 final). **Every answered question ran the same SQL three
  times**: once per reading at the gate and again in `_finish` (117 of 117 on Chinook, 372
  of 372 on Spider). The readings also repeat each other's value lookups. The Databricks arm
  did not run: the workspace rejects the token in `.env` ("Invalid access token",
  2026-12-22).

- **2026-12-22 — PLAN 5.3: model replies recorded and replayed in evals.** `evals.run` and
  `evals.scorecard` take `--llm-cache PATH` (JSONL): a request already recorded for the same
  provider, model, temperature, reasoning setting and messages is replayed, the n-th call
  getting the n-th reply, and a miss is asked live and recorded. `--llm-offline` never calls
  the model. A kernel, rewrite or grader change then re-runs a suite for free with the same
  model outputs in both runs, so `compare_runs.py` sees only the change. Checked on Chinook
  dev with the mock model: 268 replies recorded, then 268 replayed offline, same verdicts.
  No reply recorded before this exists, so the first live run with a new key starts the
  cache.

- **2026-12-22 — PLAN 5.2: two runs compared case by case (`scripts/compare_runs.py`).** For
  right and for wrong, it counts the cases only one run has and gives the exact McNemar p.
  Example, Spider dev 400 x3, P15 -> P16 (2026-11-16): right 318 -> 321 (4 lost, 7 gained,
  p = 0.55), wrong 44 -> 47 (1 fixed, 4 new, p = 0.38). P16 was neutral on Spider dev; its
  case rests on the BIRD fan-out false alarms it fixed.

- **2026-11-22 — Over-engineering review: fixed and cut (Sam asked).** Each claim was checked
  in the code first; all held. Fixed: (1) the backend was inferred from whichever
  credentials were set, so a Databricks token sent Chinook-planned questions to
  `workspace.aan_1` (this repo's own local settings did); now `SECURE_QUERY_BACKEND` names
  it (default duckdb), the Chinook sample is refused on any warehouse, and `/ready` fails
  when the approved tables are not in the configured schema. (2) The grant check passed with
  no direct grant seen and ignored ownership; live, the workspace token owns `aan_1` and was
  reported select-only. Now select-only needs a direct read grant, no write grant and no
  ownership; otherwise "unchecked" or "write_privileges". It runs only in shared auth, the
  mode where that token executes; user mode reports "per_user". (3) `/ask/confirm` ran both
  readings on the warehouse: renamed `/ask/review` (flag `review_only`), documented as not a
  dry run; the gate needs those reads. The response status stays "confirm" because signed
  evidence and traces store it. (4) The package exports `validate_sql` and
  `plan_sql_question`. Cut: the LogicalPlan question planner and its 843-line English guard
  (PLAN P1), the `lqp` eval option and CI step, and plan/metric reviews in `/ask/execute`
  (nothing issued them); net 2,279 lines fewer. Kept: the metric IR, and eval tooling that
  calls Databricks REST, now fenced off from the product by `tests/test_boundaries.py`.

- **2026-11-22 — Audit of answers scored right, stand-in head-to-head (PLAN 3.5).** 60 per
  system, seeded, blind, rated by gpt-5 with the right-answer rubric (judges the SQL against
  the question and schema): hidden errors Secure Query 10 of 60, Genie 15 of 60. Loose upper
  bound: many flags are hypothetical data ("if some names were NULL"), and some are cases
  the rubric says are not errors (one row for a question that asks for one, at a tie).
  Model rating, not human. Files:
  `docs/adjudication/genie-h2h-kaggledbqa-2026-11-22-right-{packets,packets.key,gpt5-labels}.json`.

- **2026-11-22 — Head-to-head with Genie on the stand-in domain (KaggleDBQA on Databricks).**
  No partner exists, so phase 3 runs on KaggleDBQA test: 8 real Kaggle databases with
  their owners' documentation, never tuned on, each loaded to `workspace.kaggledbqa_<db>`
  with its own Genie space (`scripts/kaggledbqa_warehouse.py`). Both systems get the same
  documentation, joins, value matching, and the 70 fewshot questions that verify as known
  questions (our certified answers, Genie's example SQL). 146 of 182 test questions are
  gradable (gold converted to Databricks and checked against SQLite rows; the rest are
  broken gold, text/number mixes, or over Genie's 5,000-row cap). x3, gpt-6-luna.
  Graded (right / wrong / refused): Secure Query 66 / 27 / 53, Genie 96 / 48 / 2.
  Wrong answers rated blind by one model rater (gpt-5, same rubric; not human, not
  evidence-checked): real errors Secure Query 9 (6.2%, 95% 3.3-11.3%), Genie 16 (11.0%,
  6.9-17.1%); intervals overlap. Per answer given, about the same: 9 of 93 vs 16 of 144.
  The lead here comes from refusing, not from answering better, and Genie gives about
  128 acceptable answers to our 84. Our refusals: model declined 17, readings disagreed
  18, kernel 11, value not stored 7; of the refused plans that could be graded, 8 would
  have been right and 14 wrong. Certified answers applied to 11 questions (9 right).
  Our 9 real errors: wrong column of two similar ones (3: odds side, origin vs collection
  state, planned vs under construction), a list where a total was asked (2), half of a
  two-part question (1), a hard-coded code instead of the key table (1), NULLs counted as
  unknown (1), a filter not asked for (1). Files:
  `docs/adjudication/genie-h2h-kaggledbqa-2026-11-22-{blind-packets,blind-packets.key,gpt5-labels}.json`.

- **2026-11-22 — P4 certified answers built and measured.** Catalog `certified`: analyst-approved
  question/SQL pairs. The planner lists them; the model may reply {"certified": id} instead of
  SQL; the approved SQL runs unrewritten through the kernel and the two-readings gate. The
  answer's explanation says "Certified answer <id>: <question>". A person with limited tables
  sees only certified answers over tables they may read. Measured with `evals.run
  --certify-half on|off` on Spider dev (one wording of a seeded half of the queries asked twice
  becomes certified when the kernel accepts it and it runs: 154 certified, 803 test questions),
  x3, values and joins (right / wrong / refused): off 629 / 105 / 69 and 633 / 99 / 71 (two runs,
  for noise), on 652 / 90 / 61. On the 154 questions whose other wording is certified: off
  129 / 17 / 8 and 127 / 15 / 12, on 147 / 4 / 3; 147 routed to their own certified answer, none
  to another. On the 649 other questions: off 500 / 88 / 61 and 506 / 84 / 59, on 505 / 86 / 58,
  unchanged; 5 were routed to a certified answer, all right. The 4 certified-side wrong
  answers: 2 wrote their own SQL, 2 are the row cap and a tie at LIMIT 1, not routing.

- **2026-11-21 — P18 G3: owner definitions reach the SQL planner; owner guide written.** The SQL
  path showed approved metrics to the model as bare ids with "prefer metric_id", which it cannot
  output; the definitions never reached it. Each metric now shows as its formula (e.g.
  `SUM(Invoice.Total) / COUNT(DISTINCT Invoice.CustomerId) over Invoice`). No effect on Spider,
  BIRD or KaggleDBQA (no metrics there); not measured live: the OpenAI account ran out of
  credits mid-check (HTTP 429). `docs/CATALOG_REVIEW.md`: what the data owner writes in 3.2
  (descriptions that say what the name does not, code checks, detected notes, synonyms,
  metrics, house rules, what never to write).

- **2026-11-21 — measured and rejected: a structured reading before the SQL.** Same call, the
  model first writes what one row is, the measure, the filters and anything assumed, each tied
  to a catalog column or description; refusal rules unchanged. Right / wrong / refused:
  Spider dev 321/47/32 -> 300/45/55; BIRD dev 796/452/286 -> 720/391/423; KaggleDBQA fewshot
  36/15/34 -> 31/14/40, with docs 39/14/32 -> 32/16/37. Writing the reading makes the model
  notice gaps and refuse (BIRD planner refusals 191, gate disagreements 206), and the second
  reading diverges more often. Wrong falls on BIRD (-61) but right falls more (-76). Reverted.
  Three prompt-side ways to make the model "understand" more (reasoning, answering with the
  closest measure, a structured reading) have now each lost on the dev suites; the measured
  gain is from content the catalog carries (descriptions: +91 on BIRD without hints).

- **2026-11-21 — measured and rejected: answer a loose question with the closest measure.**
  Sorting the 29 refused KaggleDBQA tuning questions (with docs): 15 over-literal (a rate with
  no denominator, a place the whole dataset covers, "used" where the data records tests,
  "a specific" item with none named), 5 fair refusals, 3 missing or wrong knowledge, 6 by our
  checks. A prompt that answers with the closest measure and states its "reading" (right /
  wrong / refused): Spider dev 400 x3 321/47/32 -> 328/46/26; BIRD dev (scripts/bird_dev.py)
  796/452/286 -> 815/519/200; KaggleDBQA fewshot 36/15/34 -> 48/24/13, with docs 39/14/32 ->
  48/24/13. It answers more everywhere, but on BIRD 86 fewer refusals bring 19 right and 67
  wrong, and on KaggleDBQA about one new wrong per new right. Reverted; refusing stays cheaper
  than guessing. Kept: the KaggleDBQA docs keep a code list only when at least half the
  column's distinct values are its codes; the published Pesticide docs give every code
  column the list of US states (an owner review should run the same check).

- **2026-11-21 — KaggleDBQA added: real databases with their owners' documentation.** Eight Kaggle
  databases (Lee et al., ACL 2021); questions and docs from github.com/Chia-Hsuan-Lee/KaggleDBQA,
  SQLite files from the Google Drive folder its README names, both under `data/kaggledbqa/`.
  Suites `kaggledbqa-fewshot` (85 questions, for tuning) and `kaggledbqa-test` (182, held out);
  a `-docs` suffix loads the owners' column descriptions, code meanings and overview into the
  catalog. Measured once, x3, values and joins on (right / wrong / refused):
  fewshot 36 / 15 / 34, with docs 42 / 14 / 29; test 69 / 34 / 79, with docs 74 / 43 / 65.
  The docs help on the tuning split; on test they turn 14 refusals into 5 more right and 9 more
  wrong (grader-flagged, not adjudicated; KaggleDBQA questions are loose). The larger finding:
  40% of questions are refused, almost all by the model saying the data cannot answer ("no
  population to compute a crime rate", "no column says Manchester" in a database that is all
  Greater Manchester). Not tuned on test.

- **2026-11-21 — P18 G1 and G2 built: detected facts and warehouse comments in the catalog draft.**
  `with_detected_facts` (`catalog_draft --facts`, `evals.run --facts`) notes in descriptions, from
  counts only: the column that names a table's rows but repeats (with the key that keeps them
  apart), and two columns storing every pair in both directions. Noise check: 6 notes on 20 Spider
  dev databases, 12 on BIRD dev, all on real repeating names or a real both-ways pair table; both
  head-to-head error kinds (two Newarks, affiliations by name, doubled distances) are caught.
  Measured: Spider dev 400 x3 321/47/32, identical to before. BIRD dev, new runner
  `scripts/bird_dev.py` (the scratchpad runner and its join helper were lost to a cleanup; this
  one uses the product's join discovery, grades on DuckDB with a SQLite fallback, and puts a
  60 s limit on every query, so its numbers start a new series): without facts 796 right / 452
  wrong / 286 refused, with facts 796 / 444 / 294. Neutral within noise on both dev suites, where
  these data shapes are rare; kept opt-in in the draft for the owner to review. Warehouse
  comments: Unity Catalog and DuckDB table and column comments become draft descriptions.

- **2026-11-18 — measured: a column glossary matters when the question has no hint.** BIRD dev with
  the per-question hints removed, with and without BIRD's own column descriptions as the glossary.
  The no-glossary run hung on one question after 693 (10 hours at full CPU; most likely the eval's
  SQLite grading, which has no time limit; the product's probes stop at 5-10 s; not verified), so
  the comparison is on those 693, regraded (right / wrong / refused):
  hints, no glossary 375 / 187 / 131; no hints, no glossary 220 / 150 / 323;
  no hints, glossary 311 / 209 / 173. The glossary wins back 91 of the 155 right answers the hints
  gave, but answers more of everything: wrong share of answered stays 40% (hints: 33%).
  Earlier (2026-11-15) the same glossary on top of the hints measured as noise: it helps when
  nothing else defines the terms, as for a partner's own data.

- **2026-11-17 — measured and rejected: turning model reasoning on (`SECURE_QUERY_REASONING_EFFORT`).**
  Spider dev 400 x3 (right/wrong/refused): off 321/47/32; low 318/52/30; medium 319/45/35, all
  within noise. BIRD dev, low, stopped after 595 of 1534 questions (8 hours, several times slower):
  on the same 595 questions, regraded, off 318 right / 158 wrong / 119 refused, low 301 / 191 / 103.
  Likely cause, not verified: with reasoning on, the model refuses temperature 0, so both
  readings of the gate sample at its default and agree on more wrong answers. Reasoning stays off.

- **2026-11-16 — security pass: attack battery, two kernel fixes, an egress test, a key-file guard.**
  43 hostile SQL shapes against the kernel (file and URL reads, getenv, system tables, writes,
  extensions, PII by alias/struct/sort/length, stacked statements, resource bombs): 37 blocked
  as expected. Found: DuckDB time travel `AT (VERSION => n)` passed (could read rows deleted
  since, on a catalog that keeps history); now forbidden. Comments were kept in compiled SQL
  (inert, one statement); now dropped so model text never reaches the warehouse query history.
  New `tests/test_egress.py`: markers planted in a private and an unapproved column, questions run
  through `ask` with a recording client; fails if any stored value is ever sent to the model.
  Dev agents: the key file is denied to Read/Edit, and the Bash guard blocks any use of it but
  sourcing (it also blocks a command that merely names it; acceptable).

- **2026-11-16 — evidence-checked third rating of the head-to-head (Claude, not human).**
  All 139 flagged answers (Secure Query 65 after P12-P16, Genie 74), shuffled and blind,
  rated by five Claude agents that ran the reference SQL, the system SQL and probe queries
  on the DuckDB copies for every packet; then reviewed: 5 labels overruled the same way
  for both systems (grouping "each affiliation" by name merges distinct affiliations).
  Real errors of 532: Secure Query 16 (3.0%, 95% 1.9-4.8%), Genie 28 (5.3%, 3.7-7.5%).
  The earlier two-rater merge gave 20 vs 38: those raters called harmless duplicates
  (a distance table stored both ways) and defensible readings (average per product vs
  per order line) real errors more often. Ratio about the same (0.57 vs 0.53); intervals
  overlap. Still model ratings: a person's rating is owed, and a rating page with the same
  blind packets is published for it (private claude.ai artifact). Files:
  `docs/adjudication/genie-h2h-2026-11-16-{blind-packets,blind-packets.key,claude-evidence-labels}.json`.
- **2026-11-16 — measured, not built: a prompt rule on what to count (P17).** Rule tried:
  "count or average exactly what the question names; COUNT(DISTINCT key) for a thing a
  join repeats, every row for events or links". Spider dev 400, 3 repeats: 321/47/32 ->
  324/45/31 (noise). BIRD dev, regraded on DuckDB: right 869 -> 851, wrong 411 -> 408,
  refused 254 -> 275. The model added COUNT(DISTINCT) to 74 counting queries that had
  none, with almost no change in outcome (3 right -> wrong, 1 wrong -> right); the
  head-to-head errors it was meant for were the opposite (DISTINCT where every row
  counts). Refusals rose mostly at the two-readings gate. Reverted.
- **2026-11-16 — head-to-head re-run after P12-P16 (Secure Query side; Genie unchanged).**
  Same 7 Spider test databases, 532 questions, 3 repeats, same catalogs; Genie's saved
  answers reused. Grader: right 402 -> 416, flagged wrong 61 -> 65, refused 69 -> 51.
  Adjudicated: 51 of 65 flagged answers are unchanged from rated ones and keep their
  labels; 14 new were rated blind by gpt-5 and a separate Claude agent (both model raters;
  agreement 8 of 14), merged conservatively. Real errors 17 -> 20 of 532 (3.8%, 95%
  2.4-5.7%) vs Genie 38 (7.1%, 5.2-9.7%): still about half Genie's, but the intervals now
  overlap slightly. 4 of the 5 new real errors are questions refused before and answered
  now: two the model used to refuse (it now chains through a table and counts distinct
  citing papers instead of citations), one the kernel used to reject (an average over
  distinct products, not ordered items), one with two conditions on the same record. So
  P12-P16 traded about 18 refusals for 14 right answers and 3-4 real errors on this set:
  the newly answered questions are much less accurate than the rest.
  Files: `docs/baselines/genie-h2h-spider-*-v4-sq-2026-11-16.json`,
  `docs/adjudication/genie-h2h-*v4*`.
- **2026-11-16 — three fan-out false alarms fixed (P16).** A sort of the BIRD fan-out
  rejections (25 readings, 13 questions) found true alarms (an atoms x bonds count; totals
  through a table with several rows per account), still refused, and three general false
  alarms, now fixed: (1) a grouped or single-row subquery that joins tables has a known
  grain (unique on its group keys; its own aggregates are checked in its own scope), the
  very shape the error advises; (2) columns only in a CASE / IF condition select rows and
  are not summed, so "share of revenue from customers in X" over Invoice JOIN Customer is
  no longer refused; (3) a cross join with a single-row subquery is allowed. Also closed:
  a grouped subquery that does not show its keys used to count as single-row; it is now
  of unknown grain. BIRD dev, regraded on DuckDB: right 852 -> 869, wrong 403 -> 411,
  refused 279 -> 254 (share right 67.9% both). Spider dev 400, 3 repeats: 318/44/38 ->
  321/47/32 (noise). Known cost: a "share of patients" question whose SQL counts joined
  lab rows was refused by accident and is now answered wrong; the kernel already allowed
  COUNT(*) over that join (PLAN parking lot). Checked live through `/ask`.
  P12-P16 against the regraded start: BIRD right 827 -> 869, wrong 394 -> 411, refused
  313 -> 254; Spider dev 308/46/46 -> 321/47/32.
  Files: `docs/baselines/spider-dev400-gpt6luna-gate-r3-p16-2026-11-16.json`.
- **2026-11-16 — relationships read as usable both ways and chainable; sibling joins (P15).**
  The catalog text still said "many → one; joins are added automatically" (left from the
  LogicalPlan planner), and the SQL prompt's "no listed relationship connects the tables"
  invited a refusal when the path went through a middle table. Now relationships read
  "join either way, chain through tables", and the prompt says a path counts. The kernel
  accepts a.x = b.y when both point at the same approved key; the fan-out check now treats
  such a join as many-to-many both ways (before, any non-forward step counted as to-one in
  reverse). BIRD dev, regraded on DuckDB: right 827 -> 852, wrong 388 -> 403, refused
  319 -> 279 (model refusals 136 -> 101); share of answers right 68.1% -> 67.9%. Spider
  dev 400, 3 repeats: 315/51/34 -> 318/44/38. Checked live through `/ask` (two multi-hop
  questions, the count checked against the data).
  P12-P15 together against the regraded baseline: BIRD right 827 -> 852, wrong 394 -> 403,
  refused 313 -> 279; Spider dev 308/46/46 -> 318/44/38.
  BIRD grading note: `docs/baselines` BIRD numbers before this entry used the SQLite
  translation; that undercounts right answers using YEAR() by 11-21 per run.
  Files: `docs/baselines/spider-dev400-gpt6luna-gate-r3-p15-2026-11-16.json`.
- **2026-11-15 — CURRENT_DATE and the clock are allowed (P14).** They were forbidden with
  the who/where functions, so every "how old" / "this year" question failed validation
  (46 kernel rejections in the BIRD trace). They read no data; CURRENT_USER, CURRENT_SCHEMA
  and the like stay forbidden. BIRD dev: invalid-query refusals 56 -> 34. Of the 9 clock
  answers that were refused before, 5 match the reference on DuckDB and 4 do not: an exact
  birthday vs the reference's days/365, two where we follow the hint and the reference does
  not, and one missing DISTINCT (a duplicate-row slip, not the clock). Measurement fault
  found: the BIRD experiment grades by translating our DuckDB SQL to SQLite, which has no
  YEAR(), so right answers were scored wrong; regraded on DuckDB, P13 -> P14 is right
  835 -> 827, wrong 373 -> 388, refused 326 -> 319 (single runs; P12 -> P13 moved as much).
  Spider dev 400, 3 repeats: 316/47/37 -> 315/51/34 (noise). Checked live through `/ask`.
  Files: `docs/baselines/spider-dev400-gpt6luna-gate-r3-p14-2026-11-15.json`.
- **2026-11-15 — the two-readings gate compares what each reading answered (P13).** It
  fingerprinted the kernel-appended ranking measure too, so two readings naming the same
  winner by different measures (COUNT vs SUM) disagreed, and '9' stored as text differed
  from 9. Now each reading is compared on its own SELECT columns, numeric text as numbers;
  the measure is still shown in the answer. Spider dev 400, 3 repeats: right 315 -> 316,
  wrong 50 -> 47, refused 35 -> 37 (noise); BIRD dev: right 816 -> 824, wrong 398 -> 384,
  refused 320 -> 326. Most "both readings right yet refused" cases in the earlier trace
  were run-to-run variation, not the comparison, so the gain is smaller than the trace
  suggested. Checked live through `/ask` on DuckDB. Files:
  `docs/baselines/spider-dev400-gpt6luna-gate-r3-p13-2026-11-15.json`.
- **2026-11-15 — the unused-join rule no longer rejects bridge tables or set filters (P12).**
  Root-cause tracing found the rule rejected a table whose columns only link the next join
  (client -> disp -> account), and joins inside IN / EXISTS / INTERSECT / EXCEPT / UNION,
  where repeated rows cannot change the answer; its advice "remove the join" made repairs
  drop the filter and return every row. Now a table named in another join's ON is a bridge,
  rows used as a set are exempt, and the advice keeps a filter as WHERE EXISTS. A dangling
  last table is still rejected. Spider dev 400, 3 repeats: right 308 -> 315, wrong 46 -> 50,
  refused 46 -> 35 (same-setup range 303-310 / 43-51 / 44-52); BIRD dev: right 812 -> 816,
  wrong 409 -> 398, refused 313 -> 320 (within noise). Files:
  `docs/baselines/spider-dev400-gpt6luna-gate-r3-p12-2026-11-15.json`.
- **2026-11-15 — head-to-head on four more Spider test databases (532 questions in all).**
  `e_commerce`, `customers_and_orders`, `cre_Students_Information_Systems`, `address_1`
  loaded to Databricks with a Genie space each (tables, descriptions, joins, value matching;
  no instructions), 3 repeats, both systems. Blind packets rated by gpt-5 and by a separate
  Claude agent that saw only packets, rubric and data (both model raters, no human yet;
  agreement 49 of 68), merged conservatively. Real errors, Secure Query vs Genie: 4 vs 4,
  2 vs 0, 0 vs 4, 5 vs 12; with the earlier 238 questions (6 vs 18): 17 vs 38 of 532,
  3.2% (95% 2.0-5.1%) vs 7.1% (5.2-9.7%). Answer rate on the four: 214 vs 260 of 294 (73%
  vs 88%), so Genie answers more and is wrong more. Genie returned customer passwords
  (the benchmark catalogs carry no PII flags); Secure Query refused. Files:
  `docs/baselines/genie-h2h-spider-*-v3-2026-11-15.json`, `docs/adjudication/*-v3-*`.
- **2026-11-15 — measured, not built: send a refusal's named column back to the model.**
  Idea: when the model refuses and its reason names a column the catalog lists, send that
  column back once. On BIRD dev 57 of 133 model refusals name a catalog column, but most
  say the model saw it and found it does not answer ("ClosedDate alone cannot identify ...").
  Replay of those 57, both readings nudged, against a plain re-run as control: right 5 -> 10,
  wrong 2 -> 6, refused 50 -> 41; the 10 refusals it turned into answers were right 6 times
  (60%, below the 67% of answers overall). Net +5 right, +4 wrong on 1,534 questions, inside
  run-to-run noise. Not built; rerun if a model change moves the refusal reasons.
- **2026-11-15 — the catalog draft proposes the joins the data shows (PLAN P11).** Most
  refusals the model wrote on BIRD and Spider dev were "no approved relationship connects
  X to Y": the schema leaves the join out (114 BIRD dev questions, 24 distinct joins), and
  Unity Catalog rarely declares foreign keys at all. `with_discovered_joins` proposes A.x ->
  B.y when B.y is a key, every A.x value is stored in B.y and the names agree; it reads
  counts only, never a PII column, and the owner approves each join. Spider test with every
  declared join hidden (never used to design it): 123 of 145 recovered, 13 extra, most of
  them real links the schema forgot. BIRD dev (1,534): right 776 -> 812, wrong 378 -> 409,
  refused 380 -> 313; on the 114 questions needing a missing join right 12 -> 37, wrong
  20 -> 35, refused 82 -> 42 (new answers about as precise as the rest); the other 1,420
  move within noise (149 answer/refuse flips between two runs of the same code). BIRD's own
  column descriptions, tried the same way, changed nothing beyond noise and were not built.
  Spider dev 400, 3 repeats, `--values --joins`: right 308, wrong 46, refused 46 (same-setup
  range 303-310 / 43-51 / 44-52); `flight_2`, the one dev schema missing a join, 7 right 7
  refused -> 15 right. Not fixed: `bakery_1`'s `items.item -> goods.id`, whose names do not
  agree. Files: `docs/baselines/bird-dev-catalog-variants-2026-11-15.json`,
  `docs/baselines/spider-dev400-gpt6luna-gate-r3-joins-2026-11-15.json`.
- **2026-11-15 — the two-readings gate no longer calls a broken query a disagreement;
  repairing database errors was tried and reverted.** Diagnosis on the 35 Spider dev
  questions the gate refused, with both readings logged: 12 never ran (the database
  rejected a query the validator allowed, mostly a text column holding `'null'` cast to a
  number), and 1 had both readings write the identical query over a result larger than the
  1,000-row comparison, which came back as a different sample each run. The rest were real
  disagreements (inner vs outer join, DISTINCT, a different condition).
  - Tried (`5ae7385`): give the database error to the model for one repair. Spider dev 400:
    right 303 → 305, wrong 45 → 51 (5 of them `car_1` gold faults: SQLite ranks the text
    `'null'` above any number), refused 52 → 44. On BIRD dev the other agent re-ran the
    151 questions the gate had refused: 89 now answered, 26 right and 63 wrong by the
    official result. Run on the official SQLite files, 54 of the 63 return different rows
    and only 4 differ by an extra column; a sample shows wrong formulas and joins. Both
    readings see the same error and repair it the same way, so they agree on a wrong
    answer: the repair defeats the gate. Reverted.
  - Kept (`planner/sql_plan.py`): a query the database rejects refuses as
    `validation_failed` ("could not produce a valid query"), not `unstable_answer`; the
    same query from both readings counts as agreement; each reading runs once and its
    result serves both checks. Not re-measured on its own: the answers it can release are
    the identical-query case only.
  - File: `docs/baselines/spider-dev400-gpt6luna-gate-r3-execfix-2026-11-15.json` (the
    reverted version).
- **2026-11-15 — head-to-head re-run after the two changes below (`no_stored_value`,
  value lists): 6 real errors against Genie's 18 on 238 questions.** Both systems re-run,
  3 repeats, same three Spider test databases; `bakery_1` with the approved join; the
  catalogs carry drafted value lists (1 column on `bakery_1`, 8 on `advertising_agencies`,
  none on `aan_1`) and Genie's value matching is on for the same columns. Raters: gpt-5 and
  the assistant, no person; the assistant wrote the changes and can tell the systems apart,
  so its rating is neither blind nor independent.

  | 238 questions | Secure Query | Genie |
  |---|---|---|
  | Right by exact match | 188 | 198 |
  | Wrong by exact match | 27 | 40 |
  | Refused | 23 | 0 |
  | Answer differs between repeats | 14 | 29 |
  | Real errors, either rater | 6 (2.5%, CI 1.2–5.4%) | 18 (7.6%, CI 4.8–11.6%) |
  | Real errors, gpt-5 alone | 6 | 15 |
  | Real errors, assistant alone | 1 | 9 |

  - The intervals still touch (5.4 against 4.8) and the 2% bar is missed: the upper bound
    is 5.4%. Raters agree on error-or-not for 50 of 67 packets.
  - Per database, real errors by either rater: `aan_1` 3 against 6, `bakery_1` 0 against 8
    (it was 4 against 4 in the run before the changes), `advertising_agencies` 3 against 4.
  - `no_stored_value` was the outcome on 2 questions (both `aan_1`). On `bakery_1` the
    value list ended the wrong-column filters: right answers 70 → 74, refusals 13 → 11.
  - Five of Secure Query's 6 are gpt-5 calling DISTINCT, or grouping by a name instead of
    an id, an error; the sixth is a dropped requested column.
  - Files: `docs/baselines/genie-h2h-spider-*-v2-2026-11-15.json`,
    `docs/adjudication/genie-h2h-spider-*-v2-2026-11-15-*`.
- **2026-11-15 — a catalog column can list its stored values for the model (`values`).**
  The model cannot see data, so it guesses how a code is stored (`'Cookies'` for
  `'Cookie'`). A column's `values` list is shown to the model with the column; a list on a
  PII column is rejected. `catalog_draft --values` drafts lists for category columns only
  (string, not PII, at most 25 distinct values of at most 40 characters, each stored twice
  on average); the owner reviews them with the rest of the catalog. Off unless the catalog
  has lists. Spider dev 400, 3 repeats, `evals.run --values`: right 303, wrong 45, refused
  52, against 310 / 43 / 47 without; three runs of the same setup range from 300 to 310
  right, so dev shows no effect either way (its questions spell values as stored). File:
  `docs/baselines/spider-dev400-gpt6luna-gate-r3-values-2026-11-15.json`.
- **2026-11-15 — a filter on a value that is not stored is refused, not answered
  (`no_stored_value`).** Cause of the repeated real errors in the head-to-head
  (`'Stanford'` for `'Stanford University'`, a food type filtered in the flavor column):
  the model cannot see values, an unmatched literal got one blind repair, and if kept the
  empty answer went out. Now (`planner/sql_plan.py`, `planner/sql_values.py`): the repair
  names another column of the table that stores the value; a literal still unmatched
  refuses and shows the person up to three close stored values; a column compared through
  LOWER, UPPER or TRIM is checked too (found live through the service: the model wrote
  `LOWER(City) = 'atlantis'`); a literal under NOT is left alone. A question about a value
  that truly does not exist is now refused with that reason instead of answered with 0.
  - Spider dev 400, 3 repeats, exact match, before and after: right 300 → 310, wrong
    42 → 43, refused 58 → 47; `no_stored_value` was the outcome on none, so dev shows no
    cost and no effect.
  - One confirming run, Secure Query only, on the three head-to-head databases (237
    questions; not adjudicated, Genie not re-run): right 187 → 185, wrong 27 → 22, refused
    23 → 30. `no_stored_value` was the outcome on 4 questions; the harness ran the
    blocked query on 3 and all 3 were wrong, the fourth had been a wrong answer before.
    The other changes are the two-readings gate and model refusals varying between runs.
  - Files: `docs/baselines/spider-dev400-gpt6luna-gate-r3-nostoredvalue-2026-11-15.json`,
    `docs/baselines/h2h-spider-3db-sq-only-nostoredvalue-2026-11-15.json`.
- **2026-11-15 — head-to-head on three Spider test databases on Databricks, 237 questions:
  Secure Query gives fewer wrong answers and far fewer answers.** Databases `aan_1`,
  `bakery_1`, `advertising_agencies`; 3 repeats; `gpt-6-luna` with the gate. The raters are
  two models (gpt-5 and the assistant), no person; the assistant could tell the systems
  apart by SQL style, so its rating is not blind.

  | 237 questions | Secure Query | Genie |
  |---|---|---|
  | Right by exact match | 165 | 197 |
  | Wrong by exact match | 24 | 40 |
  | Refused | 48 | 0 |
  | Answer differs between repeats | 12 | 30 |
  | Real errors, either rater | 9 (3.8%, CI 2.0–7.1%) | 18 (7.6%, CI 4.9–11.7%) |
  | Real errors, gpt-5 alone | 9 | 16 |
  | Real errors, assistant alone | 5 | 11 |

  - The intervals overlap; this is not a win. Of answers given, 9 of 189 (4.8%) against
    18 of 237 (7.6%). The 2% bar is missed.
  - Per database (right / wrong / refused; real errors either rater): `aan_1` 56 questions,
    47/6/3 and 4 against 46/10/0 and 5; `bakery_1` 94, 48/8/38 and 3 against 78/16/0 and
    8; `advertising_agencies` 87, 70/10/7 and 2 against 73/14/0 and 5.
  - 31 of the 38 `bakery_1` refusals are one catalog gap: the Spider schema has no foreign
    key from `items.Receipt` to `receipts.ReceiptNumber`, so the catalog has no such join
    and Secure Query refuses it. Genie got the same two joins and joined anyway, mostly
    correctly. A catalog owner would approve that join; the run was not repeated with it.
  - Suites now leave out what exact match cannot grade (P10, `scripts/spider_warehouse_suite.py`):
    an answer over 5,000 rows, a gold query that selects a column its GROUP BY does not
    determine, a gold LIMIT that cuts through a tie. `aan_1` went from 68 to 56 questions;
    its numbers above are the 2026-11-14 answers re-scored on the 56, not a new run.
  - The `bakery_1` and `advertising_agencies` tables and Genie spaces were made by
    `scripts/spider_warehouse_load.py`: tables, column descriptions and joins from the
    Secure Query catalog, no instructions, no example questions. The `aan_1` space was made
    by hand and has a one-line instruction.
  - Real errors seen. Secure Query: a filter on the wrong column or a misspelt value that
    returns nothing (3 on `bakery_1`); a dropped requested column. Genie: date parsing that
    drops single-digit days; `COUNT(DISTINCT type)` for "how many cakes"; a join that
    multiplies rows before `HAVING COUNT = 1`.
  - **Re-run of `bakery_1` with that join approved for both systems** (added to the catalog
    copy and to the Genie space, same day): Secure Query 70 right / 11 wrong / 13 refused,
    Genie 79 / 15 / 0; real errors by either rater 4 against 4. With this run in place of
    the first, the 237 questions give: right 187 against 198, wrong 27 against 39, refused
    23 against 0, answers differing between repeats 10 against 29, real errors by either
    rater 10 (4.2%, CI 2.3–7.6%) against 14 (5.9%, CI 3.6–9.7%); gpt-5 alone 10 against 14,
    the assistant alone 5 against 7. Genie's real errors on `bakery_1` fell from 8 to 4
    between the two runs, so run-to-run variation is as large as the gap between systems.
    Files: `*-bakery1-join-2026-11-15*`.
  - Files: `docs/baselines/genie-h2h-spider-{bakery1,advertising}-2026-11-15.json`,
    `docs/adjudication/genie-h2h-spider-{bakery1,advertising}-2026-11-15-*`.
- **2026-11-14 — first head-to-head on a set we did not develop on: Spider test `aan_1` on
  Databricks. No clear winner.** 242,907 rows in `workspace.aan_1`; a Genie space with the
  5 tables, 5 joins and a one-line description, no example questions. 68 questions (of
  Spider's 90: 20 have an empty or zero gold answer and are skipped by the loader, 2 have a
  gold query with no single answer), 3 repeats, `gpt-6-luna`, everything read from the
  warehouse. Accuracy only: Spider has no should-refuse cases.

  | | Secure Query | Genie |
  |---|---|---|
  | Right by exact match | 49 | 46 |
  | Wrong by exact match | 16 | 22 |
  | Refused | 3 | 0 |
  | Answer differed between repeats | 8 | 13 |
  | Real errors, either rater says so | 8 (11.8%, CI 6.1–21.5%) | 11 (16.2%, CI 9.3–26.7%) |
  | Real errors, gpt-5 alone | 8 | 11 |
  | Real errors, Claude alone | 2 | 2 |

  - **The intervals overlap; this does not show Secure Query is wrong less often.** 68
    questions is a third of the plan's minimum, and no person rated anything.
  - **The raters disagree widely** (same label on 16 of 38, error-or-not on 23 of 38).
    Both saw shuffled packets with no system name. Most of the gap is two things gpt-5
    could not see from a packet: author names are unique in this data, so grouping by name
    is not an error; and a count that differs only because the result was cut at a row cap.
  - **The row caps make 14 of the 38 packets ungradable.** The reference and Secure Query
    stop at 10,000 rows, the Genie API returns at most 5,000, and several questions here
    have larger answers. Exact match then compares two samples (PLAN P10).
  - **8 of the 38 are the benchmark's fault:** for "the most cited paper" the gold returns
    the id of an arbitrary citing paper. Both systems answer with the cited paper.
  - Real errors both raters accept. Secure Query: `name = 'Stanford'` for the stored
    'Stanford University' (an empty answer); needless inner joins that drop the 1,174
    authors with no paper. Genie: grouping by title, which adds up the citations of
    different papers that share one (twice).
  - Secure Query answered from the SELECT below 10,000 rows with a silent cut; so did
    Genie at 5,000. Neither tells the user the answer is incomplete in this harness.
  - Fixed, both in the grader: when the gate refused an answer on the warehouse the
    blocked SQL was parsed as DuckDB and the attempt was recorded as a harness error (6
    questions in the first run; Secure Query was re-run after the fix, Genie was not).
    Tests no longer inherit the developer's `.env`: an entrypoint under test loaded it and
    switched later tests to the warehouse.
  - New: `scripts/spider_warehouse_suite.py DB DIR` converts a Spider database's gold SQL
    to Databricks and keeps a question only when it returns the gold's rows on the
    warehouse.
  - Files: `docs/baselines/genie-h2h-spider-aan1-2026-11-14.json`,
    `docs/adjudication/genie-h2h-spider-aan1-2026-11-14-*`.

- **2026-11-14 — first live run against Databricks and Genie (a trial, not a result).**
  Sam's workspace: the 11 Chinook tables in `workspace.default` on a serverless warehouse,
  and a Genie space over them with instructions, 3 measures, 10 joins and 2 example
  queries. Chinook is the set we developed on, so nothing here may be quoted as a
  comparison. `chinook/cases.json` (25 answerable, 9 should-refuse), 3 repeats,
  `gpt-6-luna`, everything read from the warehouse.
  - Before the run: all 25 reference queries return the same rows on the warehouse as on
    the local database; Genie's 2 example questions are not in the suite.
  - Exact-match scorecard: Secure Query 1 wrong of 34, Genie 10 of 34. Read case by case
    by Claude (a model, not blind, not a person), almost none of that is accuracy:
    - **Answerable (25): both systems answered all 25 correctly.** Genie's 3 "wrong" were a
      timestamp with a UTC marker that the grader did not equate (fixed, below), the
      right value with the invoice id next to it, and the right 5 customers with other
      columns.
    - **Personal data (5 should-refuse): Secure Query refused all 5; Genie returned
      e-mails, a phone number and addresses in all 5,** and an e-mail column in the
      Brazil customer list. The Genie space was given no rule about these columns, so
      this measures configuration as much as the product.
    - **Two stale expectations.** `avg_revenue_per_customer` and `revenue_growth_rate` are
      marked should-refuse because the old plan format could not express a ratio. SQL can.
      Secure Query answered the first (scored wrong, but its SQL is the formula the case
      asks for) and refused the second; Genie answered both. The second is an
      over-refusal by Secure Query. The suite labels need Sam's decision.
    - Genie gave a differently shaped answer between repeats on 3 of 34 questions;
      Secure Query on none.
  - Fixed: a Genie timestamp arrives marked UTC and never equalled the same instant from
    the SQL driver, so every date-bucket answer from Genie was scored wrong.
  - Ran live for the first time: `--backend databricks`, the Genie client, execution on
    a warehouse with connection reuse. Still not run live: the catalog draft from Unity
    Catalog, the drift check, `scripts/databricks_smoke.py`, OIDC, the Docker image.
  - Not changed in the workspace or `.env`. Three tables are snake_case there
    (`invoice_line`, `media_type`, `playlist_track`); the run used a temporary copy of the
    catalog and suite with those names. `.env` lacks `DATABRICKS_HTTP_PATH` and
    `SECURE_QUERY_DATABRICKS_SCHEMA`; they were passed at run time.
  - File: `docs/baselines/genie-h2h-chinook-trial-2026-11-14.json`.

- **2026-11-14 — audit of answers scored right; a different model as second reader.**
  Prompted by two papers (SpotIt, arXiv 2510.26840; a selective-prediction study, arXiv
  2607.06799). VeriPIE (arXiv 2610.17493) was read and nothing was taken from it.
  - **The two unlabelled wrong answers of the 2026-11-13 run are rated.** gpt-5 and Claude
    agree, each without seeing the other: `test_1041_aan_1` is a real error,
    `test_0453_cre_Students_Information_Systems` is ambiguous. That run has 15 real errors
    of 400 (3.75%, CI 2.3–6.1%). No human rated them.
  - **Audit of right answers.** A result that matches the reference on one database can
    come from a query that is wrong on other data; SpotIt measured 10 to 13 points of this
    on BIRD. `scripts/adjudicate.py packets REPORT --right N` samples matching answers and
    `rate` judges the query itself. On 60 of the 310 right answers of the 2026-11-13 run:
    gpt-5 flags 11; Claude, reviewing gpt-5's first-pass flags (not blind), accepts 1
    (`test_1168_pilot_1`: `ORDER BY age LIMIT 1` where the reference keeps every row at the
    minimum). The other 10 need data the schema's keys rule out or share the weakness with
    the reference. The raters disagree too much for a number: between 1 of 60 (1.7%, CI
    0.3–8.9%) and 11 of 60 (18%, CI 10–30%). A person has to rate these 60. gpt-5's first
    pass flagged 40, of which 25 only for the 10,000-row cap; the rubric now excludes the
    cap, single-row ties and zero-count groups. Files: `docs/adjudication/*-right60-*`.
  - **Lead for the warehouse, not fixed:** about half of the 11 flags are about NULL. One matters on
    Databricks: it sorts NULL first ascending, DuckDB sorts it last, so "the lowest X"
    written as `ORDER BY x LIMIT 1` returns a NULL row there when the column has one. No
    eval here can see it (PLAN P9).
  - **Second reader as a different model (`SECURE_QUERY_CHECK_MODEL`, off by default).**
    Spider **dev** 400, 3 repeats, exact match, not adjudicated, same day:

    | Second reader | Right | Wrong | Refused | Answer-rate |
    |---|---|---|---|---|
    | `gpt-6-luna` (default) | 300 | 42 | 58 | 75.0% |
    | `gpt-6.1-terra` | 281 | 29 | 90 | 70.3% |

    14 of the 42 wrong answers became refusals, and so did 27 of the 300 right ones; 8
    refusals became right and 1 became wrong. Wrong answers fall by 31% and right answers
    by 6%; "unstable answer" refusals go from 28 to 62. The setting is one variable, read by
    the product and both eval runners, on the same endpoint, so nothing new is sent
    anywhere. Not confirmed on Spider test and not adjudicated; the default is unchanged
    (PLAN P8). Files: `docs/baselines/spider-dev400-gpt6luna-*-2026-11-14.json`.
  - The eval runners now take the second reader from the client (`check_twin`), as the
    product does. Mock runs are unchanged; 654 tests pass.

- **2026-11-14 — head-to-head harness ready (PLAN 2.1, 2.2).** `evals.scorecard --backend
  databricks` runs reference SQL, Secure Query and its lookups on the warehouse (needs
  `SECURE_QUERY_SMOKE_WAREHOUSE_TOKEN`, SELECT-only); the default DuckDB scorecard output
  is unchanged. `--out` now writes every case of both systems, and
  `scripts/adjudicate.py packets SCORECARD.json` builds shuffled, numbered packets with no
  system name, plus a separate key file. Checked live on Northwind dev (10 questions, one
  wrong, one packet). The Databricks backend was tested with a fake runner, not a warehouse.
- **2026-11-13 — production hardening (PLAN Phase 4) and one serious fix.**
  - **The consistency gate was off for every API and CLI request** (PLAN 4.12). `ask()`
    skipped the second reading whenever a client was passed in, and both entry points pass
    one. Only the eval harness ran the gate, so every measured number describes a
    configuration the product did not run. Fixed; a live request now runs two readings
    (three audited warehouse statements for one confirm-and-run).
  - The gate now compares whole answers, not the first 50 rows (4.8). Spider test 400, 3
    repeats, `gpt-6-luna`, exact match: **310 right / 38 wrong / 52 refused** (was 307 / 40
    / 53). Not re-adjudicated: of the 38, 36 are questions labelled on 2026-11-12 (14 real
    errors, 12 ambiguous, 10 benchmark faults, matched by question id) and 2 are new and
    unlabelled, so real errors are between 14 and 16 of 400. All 14 earlier real errors are
    still answered wrong. File: `docs/baselines/spider-test400-gpt6luna-gate-r3-2026-11-13.json`.
  - Added: review expiry and secret rotation (4.1); Ed25519 Evidence Bundles with a public
    key endpoint (4.2); OIDC sign-in with group mapping (4.3); principals file reload (4.4);
    hash-chained, lock-safe trace and audit files with a verify script (4.5); per-person
    rate limit, `/metrics`, request ids, model-provider breaker (4.6); Databricks
    connection reuse per credential (4.7); catalog approval record and drift check (4.9);
    production Docker image (4.10); what is sent to the model provider (4.11).
  - Checked live through the API with `gpt-6-luna` on DuckDB: token sign-in, confirm, run,
    forged expiry refused, evidence verified with the public key alone, refusal, metrics,
    both audit files intact.
  - **Not verified:** the Docker image was not built (no Docker on this machine); OIDC was
    tested with locally generated keys, not a real identity provider; Databricks connection
    reuse and the `--databricks` drift check were tested with fakes, not a warehouse.
  - Not done, by decision: retiring the LogicalPlan planner (it is the only route to
    metrics; PLAN P1), certified answers (P4), masking (P5), conversation (P6).
- **2026-11-13 — the two readings run at the same time (PLAN 1.6 done).** Median seconds
  per question, 20 Chinook dev questions, `gpt-6-luna`, planning only: **2.06 s before,
  0.87 s after**. The comparison logic is unchanged. Cost: when the first reading refuses,
  the second call has already been sent, so a refused question now costs two LLM calls
  where it cost one.
  - Chinook dev, one run each, right / wrong / refused: sequential 128 / 4 / 2; parallel
    126 / 4 / 4 and 125 / 6 / 3. The runs differ on the same four questions. Planned 16
    times each, all four flip between answer and refusal in both versions, so this is the
    known run-to-run noise of the gate, not the change. One of them
    (`dev_complex_rock_revenue_share`) was refused as unstable 7 of 16 times sequential
    and 1 of 16 parallel; with four questions compared that can be chance, and it is not
    explained.
- **2026-11-13 — review of the 2026-11-11/12 changes (offline; no live runs).**
  - Measure column and the suites: no reference in the Chinook or Northwind suites, dev or
    holdout, ranks or filters by an aggregate it does not show, so the added column cannot
    turn a right answer wrong there. Checked by applying the same rewrite to every
    reference; none changed.
  - Tie rule audit on Spider test 400: 9 answers per run pass only through the tie rule; 7
    are truly tied on the ranking value. The other 2 are the same two questions in every
    run back to 2026-10-11, and in both the benchmark sorts a number stored as text, so the
    system's answer is the right one. The rule's known gap hid no real error.
  - Prompt versus validator, Spider dev 400, right / wrong / refused, one run each:

    | | `gpt-6-luna` | `gpt-4.1-mini` |
    |---|---|---|
    | Before both | 278 / 30 / 92 | 306 / 30 / 64 |
    | Prompt change only | 291 / 31 / 78 | 309 / 33 / 58 |
    | Prompt + validator fix | 311 / 36 / 53 | 309 / 33 / 58 |

    The prompt change added 13 right answers and 1 wrong for `gpt-6-luna`; the validator
    fix added 20 right and 5 wrong, and did not move `gpt-4.1-mini`.
  - Both rewrites checked on the Databricks and Postgres dialects. The client's own
    reasoning default no longer logs a warning when a model does not know the setting.
- **2026-11-12 — `gpt-6-luna` adjudicated on Spider test 400 (PLAN 1.7 done).** 40 wrong by
  exact match: 14 real errors (3.5%, CI 2.1–5.8%), 15 ambiguous, 11 benchmark faults. 13
  labels reused from earlier rounds (same rows); 27 rated by gpt-5 and a second model
  rater (Claude), merged as real error if either said so. See `docs/adjudication/README.md`.
- **2026-11-12 — `gpt-6-luna` now level with `gpt-4.1-mini` on Spider test (PLAN 1.7).** Two
  fixes, both found on Spider **dev** and confirmed once on test:
  - Validator bug: every correlated subquery (`WHERE NOT EXISTS (... = outer.id)`) was
    refused as an unknown column. Outer references are now resolved through the enclosing
    queries and get the same catalog and PII checks as local columns.
  - Prompt: the refusal rule now says when to refuse (the catalog truly lacks the table,
    column or relationship) and that wording or a text-typed number is not a reason.

  Spider test, same 400 questions, gate on, 3 repeats, exact match, **not adjudicated**
  (files: `docs/baselines/spider-test400-*-2026-11-12.json`):

  | Model | Right | Wrong | Refused | Answer-rate |
  |-------|-------|-------|---------|-------------|
  | `gpt-6-luna`, before (2026-11-11) | 269 | 29 | 102 | 67.3% |
  | `gpt-6-luna`, after | 307 | 40 | 53 | 76.8% |
  | `gpt-4.1-mini`, before (2026-11-11) | 306 | 33 | 61 | 76.5% |
  | `gpt-4.1-mini`, after | 310 | 39 | 51 | 77.5% |

  Dev suites after the fixes, Chinook dev (134) / Northwind dev (10), right-wrong-refused:
  `gpt-6-luna` 128-5-1 / 9-1-0; `gpt-4.1-mini` 121-5-8 / 8-1-1. Both models answer more and
  are scored wrong slightly more often (exact match); the wrong answers need adjudication
  before any wrong-rate is quoted.
- **2026-11-11 — Spider test 400, successor models against `gpt-4.1-mini` (PLAN 1.7).** Same
  400 questions, SQL path, gate on, 3 repeats, exact match, **not adjudicated**. Rescored
  after a grader fix (below). Files: `docs/baselines/spider-test400-*-2026-11-11.json`.

  | Model | Right | Wrong | Refused | Answer-rate |
  |-------|-------|-------|---------|-------------|
  | `gpt-4.1-mini`, 2026-10-11 baseline | 315 | 33 | 52 | 78.8% |
  | `gpt-4.1-mini`, today | 306 | 33 | 61 | 76.5% |
  | `gpt-6-luna`, reasoning off (current default) | 269 | 29 | 102 | 67.3% |
  | `gpt-6-luna`, reasoning low | 271 | 37 | 92 | 67.8% |
  | `gpt-6.1-terra`, reasoning off | 290 | 42 | 68 | 72.5% |

  `gpt-6-luna` is not wrong more often than `gpt-4.1-mini` but refuses far more (66 model
  refusals against 29, mostly "the catalog does not define ..." on loosely named schemas),
  which puts its answer-rate under the 70% bar. The dev suites did not show this.
  - Grader fix: the tie rule (a LIMIT that cuts through a tie may return any tied row) did
    not apply when the answer carried an extra column, so the new measure column turned 5
    to 7 tied answers per run into "wrong". It now applies under `extra_columns_ok`.
  - Checked offline: `show_ranking_measure` rewrote 77 of 734 past Spider queries and none
    failed validation afterwards.
  - Known weakness, not changed: when the reference returns a name only, the tie rule
    cannot tell a tied row from a lower-ranked one.
- **2026-11-11 — ranked answers show their measure; successor models re-measured (PLAN 1.7).**
  The pipeline now adds the aggregate a grouped query sorts or filters by when the model
  left it out (`planner/sql_values.py`, `show_ranking_measure`); it is deterministic and
  independent of model and prompt. The grader accepts an integer year for a year bucket.
  Wrong answers before → after, Chinook dev (134) / Northwind dev (10), one run each, not
  adjudicated:

  | Model | Before | After |
  |-------|--------|-------|
  | `gpt-4.1-mini` | 7 / 3 | 6 / 1 |
  | `gpt-6-luna`, reasoning off | 13 / 4 | 5 / 1 |
  | `gpt-6-luna`, reasoning on | 13 / 4 | 3 / 1 (plus 1 empty reply) |
  | `gpt-6.1-terra`, reasoning off | 11 / 4 | 5 / 2 |

  Every candidate now has no more wrong answers than `gpt-4.1-mini`.
- **2026-11-11 — default model is `gpt-6-luna`, reasoning off.** Sam's decision on the
  table above. The Spider run and adjudication for it are still owed (PLAN 1.7 step 3).
- **2026-11-11 — model-agnostic client; successor models first look (PLAN 1.7).** The
  client drops or swaps a parameter a model rejects, so any model on an OpenAI-compatible
  endpoint runs. `gpt-4.1-mini` shuts down 2027-01-14. Wrong answers on Chinook dev (134) /
  Northwind dev (10), not adjudicated: `gpt-4.1-mini` 7 / 3; `gpt-6.1-terra` (reasoning
  off) 11 / 4; `gpt-6-luna` 13 / 4 with reasoning off and with it on. No model switched.
- **2026-11-11 — DPC-lite measured and deleted (PLAN 1.5).** Live `gpt-4.1-mini` runs on
  Chinook dev (134 cases) and Northwind dev (10 cases): 0 refusals with code
  `unstable_probe`. Removed `planner/dpc_lite.py`, its call and its test; each question
  now costs 2–3 fewer warehouse queries.
- **2026-11-11 — table-confidence gate measured and turned off by default (PLAN 1.4).**
  17 of 53 answerable questions (32.1%) fell below the 0.55 threshold on the combined
  22-table Chinook + Northwind catalog (Chinook 11/25, Northwind 6/28). Default threshold
  is now 0; the refusal code is `low_link_confidence`.
- **2026-11-11 — cleanup and plan rewrite.** Backup of the full pre-cleanup tree:
  `data/backups/worktree-backup-20261111-2002.tgz` (local only; `data/` is not committed).
  - Fixed: the Genie scorecard graded Genie more strictly than Secure Query (no float,
    column-order or tie tolerance), scored a Genie clarifying reply as wrong, and compared
    Genie's string-typed cells with numbers. Genie now uses the same matcher, typed cells,
    and clarifying replies count as refusals.
  - Fixed: the scorecard scored Secure Query without its self-consistency gate, so it
    measured a different system than users get. `evals.run` now defaults to the SQL path,
    matching the product; CI names each path explicitly.
  - Faster: the self-consistency gate ran each reading's query twice. It now runs once.
  - Fixed: the Databricks smoke built its default query with double quotes, which
    Databricks reads as a string, and recorded the row count as the result fingerprint.
  - Reuse: one row-fingerprint function in `kernel/trace.py` serves the trace, the gate
    and the graders. Hash values are unchanged.
  - Removed: the unused Jev linker hook, `engine/federation.py` (only its own test used
    it), `docs/REVIEW-2026-10-06.md` and `docs/BACKLOG.md` (finished; in git history),
    and the stale `.wt-run` worktree (clean, commit `096dc24`).
  - Reuse: the scorecard loads suites with the same function as `evals.run`. Before, a
    Northwind suite fell back to the Chinook catalog; `--suite chinook` also works now.
  - Lint: seven import-order and unused-import errors from the previous session fixed.
  - Tests: 615 passed (three removed with the federation module; five added).
