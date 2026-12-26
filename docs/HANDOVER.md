# Handover — start here

**Updated:** 2026-12-23. Read this file, then [PLAN.md](PLAN.md) (the task list), then
[STATUS.md](STATUS.md) (what is measured).

## What this project is

Governed talk-to-data. A user asks in English; an LLM writes SQL; the kernel parses it,
checks every expression against a human-approved catalog, and **regenerates** the SQL
that runs. Model SQL never runs as written. Every answer or refusal writes a trace record
and returns a signed Evidence Bundle. The goal is to beat Databricks Genie on
adjudicated wrong-rate (PLAN.md, Goal).

## Where things stand (2026-12-23)

- `main` has Phases 5 to 14 (Phases 9 to 14 by pull request #20, merged 2026-12-23).
  Phases 15 to 19 are on `trusted-core`; no pull request is open for them (text ready in
  `data/pr/pr-phases-15-19.md`). Sam opens and merges.
- PLAN phases 0, 1, 2 and 4 are done. Phase 3 has no partner domain (Sam, 2026-11-21) and
  ran on a stand-in, KaggleDBQA on Databricks, on 2026-11-22. Phases 5 (efficiency and
  sharper measurement), 6 (two defects Phase 5 found, started after Sam's "ok continue")
  and 7 (as far as it goes without Sam, after his "go ahead take it as far as it can go")
  are done (2026-12-22), and so are 8 (after his second "go ahead take it as far as it can
  go") and 9 (after his "go ahead do your best": two causes of refusals that were not about
  the question, fixed and replayed). Phase 10 (after his goal "beat Genie … review your work,
  test it, be honest") fixed four review findings in Phase 9's code (10.1), rejected two
  designs that did not beat the noise (10.2), and measured P21 on the dev suites and the
  stand-in (10.3, 10.4). Phase 11 fixed four findings of a second review (11.1; no answer
  changed in any replay). It also stopped refusing a table qualified with the catalog's own
  tenant id, which Databricks drafts write in 79% of readings (11.2): 41–43% fewer model
  calls on the warehouse, answers unchanged within noise. KaggleDBQA dev now also runs on the
  warehouse (`scripts/kaggledbqa_warehouse_dev.py`), so Databricks behaviour can be tuned
  without the stand-in. 11.3 showed the planner each certified answer's SQL, as Genie's space
  gets it as example SQL. It won on dev (Spider dev right 659 → 673, p = 0.044) and lost on
  the stand-in: real errors 17 → 23, as many as Genie's. Questions that name another value
  took a certified question's answer ("Which country is Chinon-A3 in?" got Kaiga-4's). It is
  not shipped. It showed that the gate never checked a certified route both readings take,
  so 11.4 checks one: a reading that cannot route, shown the approved query, must reach the
  same answer. That is shipped. On KaggleDBQA dev, wrong answers went 14 → 9 with no right
  answer lost; on the stand-in, real errors 17 → 16, and 8 → 7 with P8 on. On 2026-12-23
  Sam decided the parking-lot questions put to him (PLAN Phase 12): P8 is on by default
  (12.1), the stand-in gets the three joins the draft proposes, 11.3 is retried with 11.4's
  check, and P21 is built and measured. Phase 12 is done:
  - shipped: P8 on (12.1), the stand-in's three joins in both systems (12.2), a check for a
    LIKE pattern or a number no row meets (12.3), and the certified SQL shown (12.5; Spider
    dev right 635 → 648, p = 0.024);
  - not shipped, kept as patches in `docs/baselines/`: re-planning a route that fails its
    check (12.4) and P21 (12.6), which did not pass its rule.

  The confirming run (12.7): 67 right, 52 refused, 5 real errors, against Genie's 90, 2 and
  21 with the joins (p = 0.00086). Since 12.2 the StudentMathScore and TheHistoryofBaseball
  catalogs and Genie spaces have the joins, so older numbers on those two schemas predate
  them.

  Phase 13 (agent, under Sam's goal) removed two kinds of disagreement that are not about
  the question:
  - the same query with other names (13.1);
  - one answer showing the other's rows with more columns, where the wider is now served
    (13.2).

  Spider dev right 648 → 655, wrong 77 unchanged, KaggleDBQA dev unchanged. On the stand-in
  (13.3, replayed): 69 right, 50 refused, 5 real errors, acceptable 91.

  Phase 14 carried out Sam's second round of decisions (2026-12-23):
  - 14.1: `gpt-6.1-terra` as the planner gained nothing on either dev suite against a fresh
    run of the default, so the planner stays `gpt-6-luna`.
  - 14.2: when the two readings disagree, both can be shown for the person to choose (P23,
    off by default: `SECURE_QUERY_OFFER_READINGS`). The right answer is among those shown
    in 23 of the stand-in's 28 disagreements.
  - 14.3: open-source Vanna, with what each Genie space got and our first reading's model,
    matches Genie within noise on the stand-in: 88 right, 21 real errors.
  - 14.4: a refusal that shows the readings names them in its trace and Evidence Bundle.

  Phase 15 carried out Sam's third round (2026-12-23): two readings that differ only in
  rows one of them repeats now agree, and the one with the repeats is served (P24, 15.1).
  P23 stays off until a person has tried picking. The stand-in (15.1, replayed): 70 right,
  49 refused, 5 real errors, 92 acceptable.

  Phase 16 carried out Sam's fourth round (2026-12-23, P25): an answer whose own LIMIT
  cuts through a tie says how many rows past the cut rank the same as its last row (16.1).
  The count comes from one more statement, written by the kernel from the validated query;
  the rows and graded results do not change.

  Phase 17 carried out Sam's fifth round (2026-12-23) and fixed a bug found on the way:
  - 17.1: `NOT LIKE` ran without its NOT, so "does not contain" returned the rows that do.
    Both readings pass through the same rewrite, so the gate agreed and the answer was
    signed. No recorded head-to-head reply has it, so the comparisons stand.
    `tests/test_meaning.py` now runs SQL shapes as written and through `ask()`.
  - 17.2: a refusal names what its two readings disagree on (P27), in words read off the two
    queries. Whether people then answer in one try is not known.
  - 17.3: the second reader, when it is another model, reads at temperature 0 (P26). It
    passed its rule on dev and shows no gain. The stand-in: 70 right, 47 refused, 7 real
    errors (5 before, p = 0.5), 92 acceptable.

  Phase 18 (2026-12-23, under Sam's goal) went after Genie's lead in right answers and
  measured what no head-to-head had:
  - 18.1: a third reader for the questions two readings disagree on. It raises right answers
    (Spider dev 662 → 680, KaggleDBQA dev 43 → 49) and wrong ones (77 → 102, 7 → 10), and fails
    two of its three bars. Not shipped; the patch is kept. Of 52 newly served answers, 45 are
    right or acceptable and 7 are real errors. It was not run on the stand-in.
  - 18.2: on 250 questions made to have no answer, the default answers 12, the third reader 15.
  - 18.3: on 92 questions the stand-in's data cannot answer, Genie misleads on 7 and ours on
    none (p = 0.016).
  - 18.4: a computed column gets a heading (`count`, `avg_age`) instead of `_col_0`, which a
    quarter of our answers had. No answer changed.

  Phase 19 (2026-12-23, Sam's seventh round) goes after what companies have and the benchmarks
  so far do not: business rules, wide schemas and large tables.
  - 19.1: sign-in inside Databricks Apps reads the header Apps sets. Checked through the API,
    never in a real App.
  - 19.2: the owner declares three kinds of rules and the kernel enforces them
    (`kernel/rules.py`, `docs/CATALOG_REVIEW.md` section 6): one formula per metric, levels never
    added up across days, and where the data ends.
  - 19.2b: the checker works out which joins repeat rows from keys, groups and equalities
    (`kernel/grain.py`) instead of knowing a few shapes. 58 of 59 correct business queries are
    served where 35 were, and all 10 wrong ones are still refused. `tests/random_queries.py` is
    its safeguard: run it after any change to that file.
  - 19.2c to 19.2e: three faults that only large tables show, found while preparing 19.3. The
    gate called a float total different when its cents moved between runs, and a list over 1,000
    rows different when it was sorted another way; the checker refused a table joined to itself on
    one column.
  - 19.2f: four ways around the catalog, found in a last review and closed. `main` has them until
    this branch is merged. A query may now hold only the constructs and functions listed at the top
    of `kernel/sql_validate.py`. A new query shape goes into `tests/test_meaning.py`: every shape
    there must also be refused once a table or column it reads is taken out of the catalog.
  - 19.3: the business test against Genie, 25 retail tables with an owner's rules document. Read
    its entry in PLAN.md before touching anything: its questions stay unopened until the code,
    our catalog and the Genie space are frozen.
- Latest numbers. Models rated all of them. A person has rated 2 packets (both Genie's,
  Spider head-to-head, both benchmark faults; the model had called one a real error), too
  few to use. Every open packet is on one private rating page, the
  [Answer Review Desk](https://claude.ai/artifact/6UkhAdjYkdHQAfstMZTNNj) (PLAN 8.3; 11.3's and 12.7's added 2026-12-23 as a seventh set and 14.3's Vanna answers as an eighth; how to read the ratings back: `docs/adjudication/README.md`):
  - **Questions the data cannot answer (18.3, 2026-12-23, the shipped default):** 92 on the
    stand-in's databases, one try each. Misleading answers: ours 0 (95% CI 0–4.0%), Genie's 7
    (7.6%, 3.7–14.9%), p = 0.016. Genie refuses or makes the gap clear on the other 85.
  - **The stand-in after Phase 17 (17.3, 2026-12-23, the shipped default):** 70 right, 47
    refused, 7 real errors (4.8%, 95% CI 2.3–9.6%), 92 acceptable. Against Genie: real errors
    4 only ours and 18 only Genie's (p = 0.0043); right answers 7 and 27 (p = 0.00082);
    acceptable answers 6 and 37 (p = 0.0000016). Against Vanna: real errors 3 and 17
    (p = 0.0026). Genie still answers more questions right: 90 to our 70.
  - **The stand-in after Phase 15 (15.1, 2026-12-23, replayed):** 70 right, 49 refused, 5
    real errors (3.4%), 92 acceptable. Against Genie: real errors 3 only ours and 19 only
    Genie's (p = 0.00086); acceptable answers 8 and 39.
  - **The stand-in, three systems (14.3, 2026-12-23).** Vanna 2.0.2 (open source, its classic
    API) got what each Genie space gets and our first reading's model, `gpt-6-luna`. It gives
    88 right, 7 refused, 21 real errors (14.4%) and 118 acceptable answers: Genie's level
    (90, 2, 21, 123), with every paired difference within noise. Against ours: real errors
    3 only ours and 19 only Vanna's (p = 0.00086); acceptable answers 13 and 40
    (p = 0.00027). Our lead is fewer real errors, not more answers.
  - **The stand-in after Phase 13 (13.3, 2026-12-23, the shipped default, P8 on; 12.7's
    replies replayed):** 69 right, 50 refused, real errors 5 (3.4%, 95% CI 1.5–7.8%),
    acceptable answers 91. Against Genie: real errors p = 0.00086, acceptable answers 8 only
    ours and 40 only Genie's (p = 0.0000033).
  - **The stand-in after Phase 12 (12.7, 2026-12-23, the shipped default, P8 on):** 67
    right, 52 refused, real errors 5 (3.4%, 95% CI 1.5–7.8%), acceptable answers 89.
    Genie, re-run with the joins on the two schemas that got them, gives 90, 2, 21 and 123.
    Paired real errors are 3 only ours and 19 only Genie's (p = 0.00086). Per answer given
    it is 5.3% against 14.6%. Genie still gives more acceptable answers (42 only Genie's,
    8 only ours, p = 0.0000012). Against 11.4 with P8 on (63 / 53 / 7 / 86), every change
    is within noise.
  - All three were re-graded on 2026-12-22 (PLAN 6.1): the grader used to pass any rows as
    a LIMIT tie when the reference showed no number.
  - Stand-in head-to-head (KaggleDBQA test, 146 gradable questions, 2026-11-22; the
    answers the re-grade newly flags rated in 7.2): real errors 10 vs Genie 23, paired exact
    McNemar p = 0.024 (with gpt-5.1 alone rating every packet, 7 vs 28). Refused 52 vs 2.
    Per answer given 10.6% vs 16.0%, intervals overlap: much of the lead comes from
    refusing. Genie gives 121 acceptable answers to our 84.
  - The stand-in again with today's code and fresh model replies (PLAN 8.2, 2026-12-22):
    real errors 14 by default and 6 with P8 on, against Genie's 23 (paired p = 0.12 and
    0.0009). Refused 46 and 60; acceptable answers 86 and 80 to Genie's 121. Replayed with
    Phase 9 (9.3): real errors 15 and 7 (p = 0.19 and 0.0025), refused 41 and 55, acceptable
    answers 90 and 84; 5 more questions answered in each arm, one of them a real error by the
    merge (the raters split). With P21's prompt (10.4, not shipped): 76 right, refused 29,
    real errors 16 (Genie 23, p = 0.21), acceptable answers 101 to Genie's 121. With P21
    and P8 both on: 74 right, refused 40, real errors 11 (p = 0.029), acceptable 95. With
    Phase 11 (11.2, the shipped default): 66 right, refused 38, real errors 17 (p = 0.33),
    acceptable 91; with P8 on, 63 right, refused 52, real errors 8 (p = 0.0041), acceptable
    86. With the certified SQL shown (11.3, not shipped): 74 right, refused 26, real errors
    23 (p = 1 against Genie), acceptable 97; with P8 on, 64, 53, 8 (p = 0.0059) and 85. With
    11.4, the shipped default: 66 right, refused 39, real errors 16 (p = 0.23), acceptable
    91; with P8 on, 63 right, refused 53, real errors 7 (p = 0.0015), acceptable 86.
  - Spider head-to-head (7 Spider test databases, 532 questions, after P12–P16,
    2026-11-16): evidence-checked Claude rating 16 vs Genie 28 real errors, unchanged by
    the re-grade; the intervals overlap.
  - Spider test 400 (`gpt-6-luna`, re-run 2026-12-22, PLAN 7.3): 12 real errors (3.0%, 95%
    CI 1.7–5.2%), 77.8% right. With P8 on (`gpt-6.1-terra` as the second reader): 3 (0.75%,
    0.3–2.2%), 75.0% right: one real error short of the 2% bar on 400 questions. Phase 9
    changes no answer there (9.3).
- The bar in counts (PLAN Goal): 0 wrong in 200 questions, 1 in 300, 2 in 400. The
  stand-in's 146 questions cannot meet it even with no wrong answer.
- **Phase 5 is done (2026-12-22).** A question now runs about 1.3 warehouse statements instead
  of about 4.1–4.6, with the same outcomes: −70% on Chinook dev, −69% on Spider dev and, on
  the Databricks warehouse, −71% statements and −69% warehouse time on the stand-in's 146
  questions (5.4–5.6). The live smoke passes and P9 is confirmed on the warehouse (5.9). Runs can
  be compared case by case with an exact test (`scripts/compare_runs.py`) and replayed
  without the model (`--llm-cache`). P8 is now a paired result: wrong 42 → 29 (p = 0.001)
  for right 300 → 281 (p = 0.002) on Spider dev, the same direction and not significant on
  KaggleDBQA (5.7). A disagreement refusal on KaggleDBQA stopped a wrong first reading in 6
  of 7 (5.8). Two findings from 5.8 became Phase 6, both done: P20, a grader hole, is
  fixed and every recorded run re-graded (6.1); P19, a false disagreement when one reading
  shows an extra column, is fixed: one more right answer on Spider dev 400 ×3, no wrong
  answer added (6.2).
- Both keys in `.env` were replaced on 2026-12-22 and work. The OpenAI account ran out of
  credits once that day (HTTP 429 "You have no credits remaining"); Sam added more and the
  runs waiting on it are done (STATUS 10.4). A Databricks token works only in the
  workspace that issued it; a token from another workspace answers HTTP 403 "Invalid access
  token".

Open, all waiting for Sam:

1. A real domain for 3.1 (owner, approved catalog, 200+ frozen questions), or a decision to
   restate the bar for the stand-in.
2. A human adjudication pass. The wrong answers behind today's numbers are on the rating
   page (8.3): both head-to-heads, the 19 of the 6.1 re-grade, every wrong answer of the
   7.3 Spider test run (including those that reuse labels from 2026-11-12 and 11-13) and the
   18 of 8.2, 9.3 and 10.4, the 12 of 11.3 and 12.7 (s019–s030), and Vanna's 28 of 14.3 (s031–s058). Not on it: the 60 right answers (`*-right60-packets.json`,
   `*-right-packets.json`), which take another rubric. They matter most: the model raters
   flag between 1 and 11 of 60 of ours as hidden errors.
3. Parking-lot decisions in PLAN.md: P5 (masking), P6 (conversation). P22 is done (14.3,
   Vanna), P24 is done (15.1), P25 is done (16.1), P26 is shipped by its rule with no gain
   shown (17.3), P27 is done (17.2), and P23 is built and stays off by
   default (14.2; Sam, 2026-12-23). P28 (an answer says what it computed) waits for Sam, and
   so does the third reader of 18.1: it failed its rule, so only he can ask for a stand-in run
   or for it as an option. Decided on 2026-12-23: P8 is on (12.1; a run that
   needs one model reading twice sets `SECURE_QUERY_CHECK_MODEL=gpt-6-luna`). P21 was built
   and measured (12.6). It did not pass its rule: refusals stayed at 17, because the two
   models pick different close questions. It is not shipped; the patch is kept. P1, P4,
   P9, P19 and P20 are done.
4. The local branch `backup/trusted-core-before-rewrite` holds the history from before a
   personal detail was removed. Never push it; Sam deletes it when satisfied. Older
   published branches still hold that detail; rewriting them is Sam's decision.
5. `data/rewrite/` is an untracked copy of the repository from 2026-10-06 (about 15,000
   lines). Git, pytest and ruff ignore it, but it shows up in every search; delete it when
   it is no longer needed.

Live checks on the stand-in workspace (load the keys with `set -a; source .env; set +a`;
all ran on 2026-12-22, STATUS):

- **Smoke.** `SECURE_QUERY_SMOKE_WAREHOUSE_TOKEN="$DATABRICKS_TOKEN"
  SECURE_QUERY_CATALOG_FILE=data/h2h/kaggledbqa/GeoNuclearData/catalog.json
  SECURE_QUERY_DATABRICKS_SCHEMA=workspace.kaggledbqa_geonucleardata python
  scripts/databricks_smoke.py`. The schema name is the database name in lower case.
- **Cost on the warehouse.** `scripts/cost_profile.py --h2h data/h2h/kaggledbqa/<DB>
  --recorded data/h2h/kaggledbqa/<DB>/h2h.json --backend databricks --schema
  workspace.kaggledbqa_<db>` (it sets `SECURE_QUERY_DATABRICKS_AUTH=shared`). To compare
  two versions, run the other one from a worktree (link `data/` in: a worktree resolves it
  inside itself) and turn the warehouse's result cache off in the session
  (`use_cached_result=false`), or the second run reads cached results.
- **Catalog draft and drift check.** `SECURE_QUERY_DATABRICKS_SCHEMA=workspace.kaggledbqa_<db>
  python -m secure_query.engine.catalog_draft --databricks --tenant-id <name> -o draft.json`
  drafts from Unity Catalog; add `--check data/h2h/kaggledbqa/<DB>/catalog.json` instead of
  `-o` to report drift (exit 1 on a breaking change).

A workspace exists since 2026-11-14: Chinook in `workspace.default` and Spider `aan_1`,
`bakery_1` and `advertising_agencies` each in a schema of that name, each with a Genie
space. Head-to-head on the three Spider databases, 237 questions (STATUS changelog,
2026-11-15): real errors 9 against Genie's 18 by two model raters, intervals overlap, and
Secure Query refused 48 where Genie refused none; with one missing join approved on
`bakery_1`, 10 against 14 and 23 refused. After `no_stored_value` and catalog value lists
(both 2026-11-15), a full re-run gives 6 against 18 on 238 questions, 23 refused; the
intervals still touch and no person has rated. `.env` points at `aan_1`; for another
database set `SECURE_QUERY_DATABRICKS_SCHEMA` and `GENIE_SPACE_ID` for the run
(`scripts/spider_warehouse_load.py` prints both). `.env` has no
`SECURE_QUERY_SMOKE_WAREHOUSE_TOKEN`, so pass the main token for a run. The stand-in's
eight KaggleDBQA databases are `workspace.kaggledbqa_<db>`, each with its own Genie space
(`scripts/kaggledbqa_warehouse.py`).

Built but never run against the real thing: the Docker image (never built; Docker is not
installed on this machine) and OIDC sign-in (no real identity provider). Check each one live
before relying on it.

## Setup (once per machine)

```bash
cd secure-query
python3.11 -m venv .venv && source .venv/bin/activate
pip install -e ".[dev,planner,api,enterprise]"
python -m secure_query.demo.load_chinook      # downloads the pinned demo DB to data/
```

Keep the repo outside `~/Desktop` and `~/Documents`. iCloud Drive syncs those folders and
hides files inside `.venv`, which breaks the editable install.

## The request path (where to look)

| Step | File |
|------|------|
| HTTP + UI | `src/secure_query/api/http.py`, `api/static/index.html` |
| Ask pipeline (one function, `ask`) | `src/secure_query/api/service.py` |
| Identity (dev, token, header, OIDC) and per-user catalog slice | `src/secure_query/auth/__init__.py` |
| Rate limit, metrics, request id | `src/secure_query/api/ops.py`, middleware in `api/http.py` |
| LLM client (any OpenAI-compatible model) | `src/secure_query/planner/llm.py` |
| LLM writes SQL; two-readings gate | `src/secure_query/planner/sql_plan.py` |
| SQL rewrites before validation (value grounding, ranking measure) | `src/secure_query/planner/sql_values.py` |
| Allowlist validator (the security core) | `src/secure_query/kernel/sql_validate.py` |
| Which joins repeat rows; the owner's business rules | `src/secure_query/kernel/grain.py`, `kernel/rules.py` |
| Execute (DuckDB / Postgres / Databricks) | `src/secure_query/engine/runtime.py` |
| Trace, fingerprints, Evidence Bundle | `src/secure_query/kernel/trace.py`, `kernel/evidence.py` |
| Signing keys and rotation; hash-chained audit files | `src/secure_query/kernel/signing.py`, `kernel/ledger.py` |
| Catalog approval record and drift check | `src/secure_query/kernel/catalog.py`, `engine/catalog_draft.py` |
| Eval harness and Genie scorecard | `src/secure_query/evals/accuracy.py`, `evals/scorecard.py` |

Layering: `api → engine/planner → kernel`. The kernel never imports the planner or an LLM.

## Model

The default is OpenAI `gpt-6-luna` with reasoning off (`DEFAULT_MODEL` in `planner/llm.py`).
Since 12.1 the gate's second reading on OpenAI's own API comes from `gpt-6.1-terra`
(`DEFAULT_CHECK_MODEL`), at temperature 0 since 17.3; `SECURE_QUERY_CHECK_MODEL` overrides
the model, and one that reads twice itself samples at 0.7. The two the other way
round (`gpt-6.1-terra` planning, PLAN 14.1) gained nothing on either dev suite against a
fresh run of the default, so the planner stays `gpt-6-luna` unless Sam decides otherwise.
When the two readings disagree, `SECURE_QUERY_OFFER_READINGS=1` (off by default, PLAN 14.2)
shows both for the person to choose. The answer they run names the refusal it was chosen
from in its trace and Evidence Bundle.
`gpt-4.1-mini`, the model behind the older numbers, is removed by OpenAI on 2027-01-14.
Any model on an OpenAI-compatible endpoint runs; the client drops a parameter the model
rejects. Measure a model before trusting it: [EVAL.md](EVAL.md), "Qualifying a new model".
Live evals need `OPENAI_API_KEY` in `.env` (replaced on 2026-12-22) and cost a few
dollars per Spider run.

## Production settings

`SECURE_QUERY_ENV=production` refuses to start with dev auth, without a 32-character
signing secret, or with a catalog that has no `approval` record, and turns the per-person
rate limit on. Sign-in, signing, audit and the list of what is sent to the model provider
are in [SECURITY.md](SECURITY.md); every variable is in `.env.example`. The `Dockerfile` is
the production image (it has not been built in this repository's CI yet);
`docker-compose.yml` is the local demo.

## Everyday commands

```bash
export PYTHONPATH=src
pytest -q                                                   # ~12 s, no network
python -m secure_query.demo.ask --provider mock "revenue by country"
python -m secure_query.evals.run --split holdout --provider mock   # SQL path by default
python -m secure_query.evals.scorecard --suite src/secure_query/evals/suites/chinook/cases.json --sq-only --provider mock
python scripts/databricks_smoke.py                          # exits 2 (skip) without credentials
```

## Rules that bite

- Follow PLAN.md in order, one task per change. Ideas go to the PLAN parking lot.
- The agent commits one task at a time, only when the Verify block in PLAN.md is green.
  Push `trusted-core` only when Sam says so (he allowed it on 2026-11-14); never
  force-push. Sam opens pull requests and merges. Never add AI co-author trailers.
- `.env` holds real keys. Never print it or send personal details to an outside service.
- Never tune on holdout cases. Never put dataset or domain words in code.
- Wrong-rate claims are adjudicated. A model's rating is never called "human".
- Tune on dev suites and Spider dev only. Spider test and the holdouts are for one
  confirming run, never for tuning.
- Check a change end to end through the API with a live model, not only through the eval
  harness: on 2026-11-13 the harness ran the consistency gate and the API did not.
- A rewrite of the model's SQL must keep what it means. Add its shapes to
  `tests/test_meaning.py`: a rewrite that dropped a NOT inverted both readings alike, so
  the gate and every benchmark here missed it (17.1).
- A change to what an answer shows can break the grader. After one, re-check the tie rule
  and the column flags (`extra_columns_ok`, `subset_columns_ok`) on a full run.
- Claude Code enforces some of these by hook (`.claude/hooks/guard.sh`): a force-push, a push
  of the backup branch and an AI co-author line are blocked, and a commit runs ruff, pytest
  and the mock holdout first and is blocked if any fails.
- One working copy per agent: `scripts/agent_worktree.sh <name>` makes `../secure-query-<name>`
  on branch `agent/<name>`, linking `.venv`, `data/` and `.env`. Run with `PYTHONPATH=src` there:
  the shared `.venv` otherwise imports the main checkout's code.
