# Plan — Trusted Evidence Kernel

**Updated:** 2026-12-22 · Measured results live in [STATUS.md](STATUS.md) · Start at [HANDOVER.md](HANDOVER.md).

## Goal

On **one real Databricks domain**, with equal curation effort, Secure Query is wrong
measurably less often than Databricks Genie, at an answer-rate users accept, and every
answer or refusal ships a **signed Evidence Bundle**.

| Metric | Bar |
|--------|-----|
| Wrong-rate, 95% upper bound | ≤ 2%, and below Genie's |
| Answer-rate on answerable questions | ≥ 70% |
| Holdout | ≥ 200 real questions, 5 repeats |
| Evidence | Every response has a bundle that verifies |

What the wrong-rate bar means in counts (the harness's Wilson interval, per question):
an upper bound of 2% allows **0** wrong answers in 200 questions, **1** in 300, **2** in
400, **3** in 500 and **11** in 1,000. Below 189 questions it cannot be met at all: the
stand-in's 146 gradable questions give 2.6% with no wrong answer. The best results so far,
all model-rated: 10 of 146 on the stand-in, and on Spider test 400 12 with the default and 3
with P8 on (2026-12-22, upper bound 2.2%).

What we may claim today: **model SQL is validated against an allowlist and regenerated;
it never runs as written.** Everything else is earned by measurement.

## Decisions locked (do not reopen without Sam)

- **Wedge:** Databricks + Unity Catalog first. Postgres via Lakehouse Federation.
  SharePoint **lists** via Lakeflow Connect → Delta. No document Q&A.
- **Planner:** validated SQL is the only question path (ADR 005). The LogicalPlan question
  planner and its English guard were removed on 2026-11-22; LogicalPlan stays as the metric IR.
- **Security:** the allowlist validator (`kernel/sql_validate.py`) is the safety story.
  Keyword guards are never the safety story.
- **Jev / TypeSafe:** no dependency. Revisit only with a measured lift (parking lot P2).

---

## How an agent works this plan (read every time)

1. Do the **first task below whose box is `[ ]` and whose "Blocked by" is empty or done.**
   Never skip ahead. Never do two tasks in one change.
2. Do the setup in [HANDOVER.md](HANDOVER.md) first. Run the **Verify** block before you
   start, so you know the baseline is green.
3. Change only the files the task lists. If you think another file must change, stop and
   say why in your report instead of changing it.
4. When the task's **Done when** checks all pass, run the **Verify** block again.
5. Tick the task's box here, and add one dated line under "Changelog" in STATUS.md with
   the numbers you measured (if the task measures anything).
6. Do not commit, push, or open a PR unless Sam asked you to. Never add AI co-author
   trailers to commits.
7. Stop and report: what changed (files), the Verify output (pass counts), any numbers.

**Never, in any task:** tune prompts or code against holdout case ids; put dataset names
or domain words in code (domain knowledge goes in catalog JSON); let an LLM repair a
warehouse error; claim a wrong-rate that was not adjudicated; call a model's rating
"human".

### Verify block (run from the repo root)

```bash
source .venv/bin/activate
export PYTHONPATH=src
ruff check .
pytest -q
python -c "import secure_query, sys; assert 'fastapi' not in sys.modules"
python -m secure_query.evals.run --split holdout --provider mock
```

Pass means: ruff prints `All checks passed!`, pytest shows `0 failed`, and both holdout
runs exit 0 (`echo $?` prints `0`).

---

## Phase 0 — Sam

- [x] **0.1 Review and commit the 2026-11-11 cleanup.** Owner: Sam. The working tree holds
  the last two sessions of work, uncommitted. Read `git status` and `git diff`, then commit
  on `trusted-core`. A full backup of the tree from before the cleanup was taken; see
  STATUS.md changelog.

## Phase 1 — Measurements we can trust (agent; no Databricks needed)

- [x] **1.1 Make the default model the one we measured.**
  - Why: STATUS numbers are for `gpt-4.1-mini`; the code default is `gpt-4o-mini`.
  - Files: `src/secure_query/planner/llm.py` (`DEFAULT_MODEL`), `.env.example`, `README.md`.
  - Steps: set `DEFAULT_MODEL = "gpt-4.1-mini"`. In `.env.example`, replace the two
    Ollama default lines with `# SECURE_QUERY_PROVIDER=openai` and
    `# SECURE_QUERY_MODEL=gpt-4.1-mini`. In README, state OpenAI `gpt-4.1-mini` as the
    measured default and Ollama as a local option.
  - Done when: `grep -n DEFAULT_MODEL src/secure_query/planner/llm.py` shows `gpt-4.1-mini`,
    and Verify passes.

- [x] **1.2 Production refuses to start without a signing secret.**
  - Why: without `SECURE_QUERY_REVIEW_SECRET` each process signs with a random key, so
    Evidence Bundles stop verifying after a restart or on another worker.
  - Files: `src/secure_query/auth/__init__.py` (`check_auth_config`), `tests/test_auth.py`.
  - Steps: in `check_auth_config`, when `SECURE_QUERY_ENV=production` and
    `SECURE_QUERY_REVIEW_SECRET` is empty or shorter than 32 characters, raise the same
    error type it raises for other unsafe configs, with a message naming the variable.
    Add two tests: production without the secret raises; production with a 32-character
    secret passes.
  - Done when: the two new tests pass and Verify passes.

- [x] **1.3 Evidence lists the checks that actually ran.**
  - Why: `policy_checks` is a fixed tuple today, the same for every path, so a bundle can
    claim a check that did not run.
  - Files: `src/secure_query/kernel/evidence.py`, `src/secure_query/api/service.py`,
    `tests/test_evidence.py`.
  - Steps:
    1. In `evidence.py`, replace `_DEFAULT_CHECKS` with three named tuples:
       `SQL_PATH_CHECKS` (allowlist_columns, no_pii_high, approved_joins, fan_out,
       row_filters, read_only, limit_capped), `PLAN_PATH_CHECKS` (catalog_columns,
       no_pii_high, approved_joins, row_filters, read_only, limit_capped) and
       `METRIC_CHECKS` (approved_metric, read_only). Make `policy_checks` a required
       argument of `build_evidence` for kinds `ok` and `confirm`.
    2. In `service.py`, pass the tuple for the path that produced the query: SQL path,
       LogicalPlan path, or approved metric. Thread it into `_finish` as a parameter.
    3. Test: an SQL-path confirm returns `SQL_PATH_CHECKS`; a builtin metric returns
       `METRIC_CHECKS`.
  - Done when: `grep -n _DEFAULT_CHECKS -r src` prints nothing, tests pass, Verify passes.

- [x] **1.4 Measure the table-confidence gate, then decide its default.**
  - Why: `planner/confidence.py` refuses when lexical table-linking is unsure. It is on
    for any catalog wider than 16 tables, so every real warehouse domain gets it, and it
    was never measured. Forced on for Chinook it refused **4 of 25 answerable questions
    (16%)**, all multi-table.
  - Files: `src/secure_query/planner/clarify.py`, `src/secure_query/api/service.py`,
    `src/secure_query/planner/confidence.py`, `.env.example`, `docs/STATUS.md`.
  - Steps:
    1. Give the gate its own refusal code so it can be counted: add `"low_link_confidence"`
       to `ClarifyCode` in `clarify.py`; in `service.ask`, use it instead of
       `"validation_failed"` for the low-confidence refusal.
    2. Measure without an LLM. In a scratch script (do not commit it), build one wide
       catalog by concatenating the `tables` and `join_keys` of `sample_catalog()` and
       `src/secure_query/evals/suites/northwind/catalog.json` (more than 16 tables). For
       every `expect="answer"` case in `suites/chinook/cases.json` and
       `suites/northwind/cases.json`, call `link_tables(question, wide, k=8)` and count
       `confidence < confidence_threshold()`.
    3. Decision rule: if more than 5% of answerable questions would be refused, change the
       default in `confidence_threshold()` from `0.55` to `0.0` (gate off unless the env
       var sets it) and set `.env.example` to `# SECURE_QUERY_LINK_CONFIDENCE=0  # off;
       enable only after a live run shows it prevents wrong answers`. Otherwise leave it.
    4. Record the count, the rate and the decision in STATUS.md.
  - Done when: STATUS.md has the numbers and decision, and Verify passes.

- [x] **1.5 Measure DPC-lite, then keep or delete it.**
  - Why: `planner/dpc_lite.py` re-runs the same validated SQL twice and compares
    `COUNT(*)` with `COUNT(1)`. Both checks are equal by SQL semantics unless the query is
    nondeterministic, and ties are already made deterministic. It costs 2–3 extra
    warehouse queries per question.
  - Blocked by: 1.4. Needs `OPENAI_API_KEY` (cost: a few dollars).
  - Files: `src/secure_query/planner/clarify.py`, `src/secure_query/planner/sql_plan.py`,
    then possibly `planner/dpc_lite.py`, `tests/test_evidence.py`, `docs/STATUS.md`.
  - Steps:
    1. Add `"unstable_probe"` to `ClarifyCode`. In `sql_plan.py`, use it for the refusal
       that comes from `dpc_lite_check` (keep `"unstable_answer"` for the two-readings gate).
    2. Run, with the key set:
       ```bash
       python -m secure_query.evals.run --split dev --planner sql --provider openai --json /tmp/dpc-chinook.json
       python -m secure_query.evals.run --suite src/secure_query/evals/suites/northwind_dev/cases.json --planner sql --provider openai --json /tmp/dpc-northwind.json
       ```
       Count attempts whose refusal code is `unstable_probe`.
    3. Decision rule: if the count is 0, delete `planner/dpc_lite.py`, its call in
       `sql_plan.py` and its tests, and keep the gate fingerprints from the two-readings
       check only. If the count is above 0, keep it and list each case id in STATUS.md
       with what made the answer unstable.
  - Done when: STATUS.md has the count and decision, and Verify passes.

- [x] **1.6 Plan the two readings at the same time.**
  - Why: with the self-consistency gate on, each question waits for two LLM calls one
    after the other. Running them together roughly halves that wait.
  - Blocked by: 1.5.
  - Files: `src/secure_query/planner/sql_plan.py`, `tests/test_sql_validate.py`,
    `docs/STATUS.md`.
  - Steps:
    1. In `plan_sql_question`, when `check_client` and `value_probe` are both set, start
       the second reading in a `concurrent.futures.ThreadPoolExecutor(max_workers=1)` before
       the first reading's loop, and call `.result()` where the code calls
       `plan_sql_question(... check_client ...)` today. Results and refusal codes must be
       identical to the sequential version.
    2. If the first reading ends in a refusal or an error, cancel the future if it has not
       started; otherwise let it finish and discard it.
    3. Test with two mock clients that each `time.sleep(0.2)`: the gated call returns in
       under 0.35 s, and the existing gate tests still pass.
    4. Measure median seconds per question on 20 Chinook dev questions with a live model,
       before and after, and record both in STATUS.md.
  - Done when: the timing test passes, STATUS.md has both medians, and Verify passes.

- [x] **1.7 Adjudicate the new default model, `gpt-6-luna`.**
  - Why: OpenAI's deprecations page (read 2026-11-11) lists `gpt-4.1-mini-2025-04-14` for
    shutdown on 2027-01-14 and names `gpt-6-luna` as the replacement. Every number in
    STATUS.md is for `gpt-4.1-mini`. The client now accepts any model (it adapts to the
    parameters a model rejects), so this is a measurement task, not a code task.
  - Measured so far (2026-11-11, Chinook dev 134 cases / Northwind dev 10, not adjudicated,
    wrong answers): `gpt-4.1-mini` 7 / 3; `gpt-6.1-terra` reasoning off 11 / 4; `gpt-6-luna`
    reasoning off 13 / 4; `gpt-6-luna` reasoning on 13 / 4 (plus 1 empty reply). Most of the
    gap is one behaviour: the newer models answer "which X has the most Y" with X only and
    leave out Y (6 of terra's 11), which the strict grader scores wrong.
  - Fixed 2026-11-11: the pipeline now adds the measure a grouped query ranks or filters by
    (`show_ranking_measure`), for every model. Re-measured, same suites: `gpt-4.1-mini`
    6 / 1; `gpt-6-luna` reasoning off 5 / 1; `gpt-6-luna` reasoning on 3 / 1 (plus 1 empty
    reply); `gpt-6.1-terra` 5 / 2. All candidates now qualify on dev. Steps 1 and 2 are
    done (the fix replaced the prompt line).
  - Decided 2026-11-11 (Sam): `DEFAULT_MODEL` is `gpt-6-luna` with reasoning off, on the dev
    numbers. Spider test 400 was then run (STATUS changelog, 2026-11-11): `gpt-6-luna` has
    29 wrong against 33 for `gpt-4.1-mini`, but answers 67.3% against 76.5%, under the 70%
    bar. Fixed 2026-11-12 on Spider dev (validator rejected correlated subqueries; refusal
    rule in the prompt): on Spider test 400 `gpt-6-luna` is now 307 right / 40 wrong / 53
    refused (76.8%) against 310 / 39 / 51 for `gpt-4.1-mini`. The default stays
    `gpt-6-luna`. Adjudicated 2026-11-12: 14 real errors of 400 (3.5%, CI 2.1–5.8%), by two
    model raters; no human rated this round.
  - Files: `src/secure_query/planner/sql_plan.py` (prompt only), `src/secure_query/planner/llm.py`
    (`DEFAULT_MODEL`), `.env.example`, `README.md`, `docs/STATUS.md`.
  - Steps:
    1. Follow "Qualifying a new model" in [EVAL.md](EVAL.md) for each candidate.
    2. If the missing-measure pattern is still the main gap, try one dataset-agnostic prompt
       line on **dev only** (return the value a ranking or filter is based on, next to the
       name), and re-run every candidate and `gpt-4.1-mini` with it.
    3. Pick the cheapest candidate whose dev wrong-rate is not above `gpt-4.1-mini`'s.
       Re-run Spider test 400 with it and adjudicate, then change `DEFAULT_MODEL` and the
       docs. If none qualifies, stop and report.
  - Done when: STATUS.md has the adjudicated Spider numbers for the new default, and
    Verify passes.

## Phase 2 — A fair head-to-head harness (agent; no Databricks needed)

- [x] **2.1 Run the scorecard against the warehouse, not a local file.**
  - Why: `evals/scorecard.py` runs reference SQL and Secure Query on local DuckDB while
    Genie answers from the warehouse. For a real domain there is no local copy, and for
    a fair comparison both systems and the references must read the same data.
  - Files: `src/secure_query/evals/accuracy.py`, `src/secure_query/evals/scorecard.py`,
    `tests/test_accuracy_harness.py`.
  - Steps:
    1. In `accuracy.py`, add `RowRunner = Callable[[str], list[tuple]]`, a function from
       SQL text to rows. Add an optional `run_sql: RowRunner | None = None` parameter to
       `run_live_case`, `_run_once`, `_judge`, `_reference_rows`,
       `_unlimited_reference_rows` and `_run_reference`. When it is `None`, behave exactly
       as today (DuckDB at `db_path`). When it is set, every execution goes through it.
    2. In `scorecard.py`, add `--backend {duckdb,databricks}` (default `duckdb`). For
       `databricks`, define `run_sql(sql)` as
       `execute_databricks(CompiledQuery(sql=sql, plan_hash="eval", sql_hash="eval", parameters=[]), principal=Principal(principal_id="eval", tenant_id=catalog.tenant_id, warehouse_token=os.environ["SECURE_QUERY_SMOKE_WAREHOUSE_TOKEN"]), options=ExecuteOptions(max_rows=ROW_CAP)).rows`
       and pass it to both systems. Reference SQL runs unvalidated here; that is
       acceptable only because it is eval-only and the token is SELECT-only.
    3. Test: a fake `run_sql` that records every SQL string proves that no DuckDB file is
       opened when `run_sql` is given (point `db_path` at a path that does not exist).
  - Done when: the new test passes, a `--backend duckdb` run gives the same scorecard as
    before, and Verify passes.

- [x] **2.2 Export every wrong answer from both systems for adjudication.**
  - Why: the bar is an adjudicated wrong-rate, and today `--out` writes only totals.
  - Blocked by: 2.1.
  - Files: `src/secure_query/evals/scorecard.py`, `scripts/adjudicate.py`,
    `tests/test_genie.py`.
  - Steps:
    1. Make `--out` also write, per system, every case with its attempts (verdict, detail,
       SQL, fingerprint), in the same JSON shape `evals.run --json` writes.
    2. Make `scripts/adjudicate.py packets` accept that file and build packets for both
       systems, labelled by system, without showing the rater which system produced it.
  - Done when: a mock run with `--sq-only --out x.json` produces a file that
    `python scripts/adjudicate.py packets x.json -o p.json` turns into packets, and Verify
    passes.

## Phase 3 — Live head-to-head (blocked on Sam)

**No partner exists (Sam, 2026-11-21).** The stand-in domain is KaggleDBQA: real Kaggle
data with its owners' documentation, test questions never tuned on. Each database is a
schema `workspace.kaggledbqa_<db>` with its own Genie space, built by
`scripts/kaggledbqa_warehouse.py`; both systems get the same documentation, joins and value
matching, and the fewshot questions as the owner's known questions (Secure Query certified
answers, Genie example SQL). This replaces 3.1 to 3.4; 3.5 runs on it. It ran on
2026-11-22 (STATUS changelog). The boxes below stay open for a real domain.

- [ ] **3.1 Sam: domain, date and access.** Pick the domain and the partner date. Provide a
  Databricks workspace, a SQL warehouse, a Genie space over the same tables, and the
  credentials in `.env` (see `.env.example`). Prove Genie answers one question by hand.
- [ ] **3.2 Draft and approve the catalog.** Blocked by 3.1. Run
  `fetch_unity_catalog_draft` for the domain schema, save the draft as
  `config/<domain>-catalog.json`, then **a named owner** reviews PII flags and
  `join_keys`, and writes descriptions, synonyms and metrics following
  [CATALOG_REVIEW.md](CATALOG_REVIEW.md). Fill [OWNERSHIP.md](OWNERSHIP.md). An agent may
  draft; only the owner approves.
- [ ] **3.3 Live smoke.** Blocked by 3.2. `python scripts/databricks_smoke.py` exits 0.
- [ ] **3.4 Freeze the holdout.** Blocked by 3.1. Sam and the domain owner write at least
  200 real questions with reference SQL (and expected refusals), following
  [EVAL.md](EVAL.md). Freeze the file before any system sees it.
- [ ] **3.5 Run and adjudicate.** Blocked by 2.2, 3.3, 3.4.
  ```bash
  python -m secure_query.evals.scorecard --suite <holdout.json> --backend databricks --repeat 5 --out docs/baselines/genie-h2h-<date>.json
  ```
  Adjudicate every wrong answer from both systems the same way, then record the table in
  STATUS.md. The pass bar is the Goal table above.
  Also audit a random sample of at least 60 answers scored right, per system: a match on
  one database does not prove the query is right (SpotIt, arXiv 2510.26840; first audit
  in STATUS.md, 2026-11-14).

---

## Phase 4 — Production hardening (agent; no Databricks needed)

Sam asked on 2026-11-13 for the architecture review's findings to be fixed, ahead of Phase 2.
Each task is one commit. Every new control is off or permissive by default outside
`SECURE_QUERY_ENV=production`, so the demo keeps working.

- [x] **4.1 Signed reviews expire; signing keys rotate.** A review carries `expires_at`
  (default 15 minutes, `SECURE_QUERY_REVIEW_TTL_SECONDS`) inside the signed payload.
  `SECURE_QUERY_REVIEW_SECRET_PREVIOUS` is accepted for verification only, so a key can be
  rotated without failing reviews in flight. Files: `api/service.py`, `api/http.py`, tests.
- [x] **4.2 Evidence an auditor can verify without the secret.** With
  `SECURE_QUERY_EVIDENCE_PRIVATE_KEY` (Ed25519, PEM) bundles are signed asymmetrically and
  carry a `key_id`; `GET /evidence/public-key` serves the public key. HMAC stays the
  fallback. Files: `kernel/evidence.py`, `api/http.py`, `pyproject.toml`, tests.
- [x] **4.3 OIDC sign-in.** `SECURE_QUERY_AUTH_MODE=jwt` validates a Bearer JWT against the
  identity provider's keys (issuer, audience, expiry) and maps a group claim to tables.
  Files: `auth/__init__.py`, `pyproject.toml`, tests.
- [x] **4.4 Access changes without a restart.** The principals file is re-read when it
  changes. Files: `auth/__init__.py`, tests.
- [x] **4.5 Audit trail that shows tampering.** Trace and audit lines are hash-chained and
  written under a lock; `SECURE_QUERY_AUDIT_STDOUT=1` also emits them as JSON on stdout for
  a log shipper; `scripts/verify_audit.py` checks a file. Files: `kernel/trace.py`,
  `engine/audit.py`, script, tests.
- [x] **4.6 Operational surface.** Per-person rate limit, `GET /metrics` (Prometheus text),
  a request id on every response, and a breaker that fails fast when the model provider is
  down. Files: `api/http.py`, new `api/ops.py`, `planner/llm.py`, tests.
- [x] **4.7 Reuse warehouse connections.** One Databricks connection per credential, reused
  across the lookups and the query of one ask. Files: `engine/databricks.py`, tests.
- [x] **4.8 The gate compares whole answers.** Check what the 50-row probe misses and fix
  it. Files: `planner/sql_plan.py`, `api/service.py`, tests.
- [x] **4.9 Catalog lifecycle.** The catalog records its version and who approved it and
  when; production refuses an unapproved catalog; a drift check compares it with the
  warehouse. Files: `kernel/catalog.py`, `engine/catalog_draft.py`, tests.
- [x] **4.10 Production image.** Non-root, pinned from `requirements.lock`, no demo data or
  dev auth baked in. Files: `Dockerfile`, `docker-compose.yml`.
- [x] **4.11 Say what leaves the building.** SECURITY.md lists exactly what is sent to the
  model provider and how to use a private endpoint. Files: `docs/SECURITY.md`.
- [x] **4.12 The consistency gate runs for API and CLI requests.** Found on 2026-11-13 by a
  live end-to-end check: `ask()` skipped the second reading whenever a client was passed
  in, and both the API and the CLI pass one in. Only the eval harness ran the gate. The
  model client now supplies its own second reader (`check_twin`). Files: `planner/llm.py`,
  `api/service.py`, `tests/test_service.py`.
- [x] **4.13 Docs.** HANDOVER, STATUS, README, SECURITY, `.env.example` describe the above.

Not started, because each is a product decision rather than a fix: see P4–P6 below.

## Phase 5 — Efficiency and sharper measurement (agent; Sam approved 2026-12-22)

Phase 3 has no partner domain, and every live number so far comes from model raters. This
phase cuts the work a question costs without changing any answer, makes experiments cheaper
and more decisive, and measures the two accuracy levers that have evidence. One commit per
task, in order; the Verify block applies to each.

- [x] **5.1 Docs match the code.** HANDOVER and STATUS describe 2026-12-22; ARCHITECTURE's
  diagrams are committed with `/ask/review` and a quick start that runs; the Goal states the
  bar in counts. Files: `docs/*.md`.
- [x] **5.2 Paired comparison of two runs.** `scripts/compare_runs.py A.json B.json` prints
  per-case verdict transitions and an exact McNemar p for right and for wrong, so "within
  noise" becomes a number. Files: `scripts/compare_runs.py`, `tests/test_compare_runs.py`.
- [x] **5.3 Record and replay model replies in evals.** `--llm-cache PATH` on `evals.run` and
  `evals.scorecard` replays a reply recorded for the same model, temperature and messages
  (the n-th occurrence for the n-th call), so kernel-only changes re-run free and paired;
  `--llm-offline` never calls the model. Files: `src/secure_query/evals/replay.py`,
  `evals/run.py`, `evals/scorecard.py`, `tests/test_replay.py`.
- [x] **5.4 Cost per question.** `scripts/cost_profile.py` runs a suite through `ask()` and
  counts model calls, prompt size and warehouse statements (value lookups, gate runs, final
  run) per question, with p50/p90 seconds. Files: `scripts/cost_profile.py`, STATUS.
- [x] **5.5 One run per distinct query per question.** The two readings share one
  single-flight cache for value lookups and gate runs. Done when outcomes are identical case
  for case and statements per question fall. Files: `planner/sql_plan.py`, tests, STATUS.
- [x] **5.6 The answer is the run the gate checked.** `ask()` answers with reading 1's gate
  run instead of executing the same SQL again in `_finish`. Files: `api/service.py`, tests,
  ARCHITECTURE, STATUS.
- [x] **5.7 P8 measured.** Paired comparison of the recorded Spider dev runs with and without
  the different-model second reader; then the same on KaggleDBQA fewshot with docs (dev),
  which needs a live model. Files: STATUS. Done 2026-12-22 (STATUS): on Spider dev both
  changes are significant; on KaggleDBQA the same direction, not significant.
- [x] **5.8 What a disagreement holds.** Of the questions refused because the readings
  disagreed, how often was each reading right? Bounds the value of showing both readings
  (P6). The refusal records the second reading's SQL so one live run answers it. Files:
  `planner/sql_plan.py`, `planner/result.py`, `evals/accuracy.py`, `evals/run.py`, tests,
  STATUS. Done 2026-12-22 (STATUS): of 7 disagreements on KaggleDBQA, at least one reading
  was right in 3 and reading 1 in 1. Found on the way: P19 and P20.
- [x] **5.9 Live smoke on the stand-in workspace.** `scripts/databricks_smoke.py`, read-only,
  plus the P9 NULL-ordering check on the warehouse. Files: STATUS. Done 2026-12-22 (STATUS),
  once the workspace accepted the replaced token: the smoke passes, and the warehouse
  returns NULL first for an ascending `ORDER BY … LIMIT 1` (P9 confirmed).

## Phase 6 — Two defects found in Phase 5 (agent; started after Sam's "ok continue", 2026-12-22)

Both have evidence in STATUS (5.8). P8 and P9 are product trade-offs and stay in the parking
lot for Sam.

- [x] **6.1 Grader ties checked on the sort keys (P20).** A LIMIT tie is judged on the
  reference's own ORDER BY values: the reference re-runs without LIMIT with those values
  selected, and the answer's rows must carry the same values as its top N. When they cannot
  be selected, the old rule stands but no longer accepts a tie it cannot check. Done when
  the hole is closed in a test and the recorded runs (dev suites, both systems in the
  head-to-heads) are re-graded with every change explained. Files: `evals/accuracy.py`,
  tests, STATUS. Done 2026-12-22 (STATUS).
- [x] **6.2 A second reading that shows more columns (P19).** When reading 1 wrote fewer
  columns than the second reading, the gate compares reading 1's columns with the second
  reading's first ones, so the answer shown is still confirmed column for column. Done when
  measured paired on Spider dev 400 ×3 (recorded once, then replayed) and KaggleDBQA fewshot
  with docs (replayed): refusals fall and wrong answers do not rise beyond noise. Files:
  `planner/sql_plan.py`, tests, STATUS. Done 2026-12-22 (STATUS).

## Phase 7 — As far as it goes without Sam (agent; after Sam's "go ahead take it as far as it can go", 2026-12-22)

Decided on evidence here: P9 (a wrong answer on the warehouse, no measured cost). Left to Sam:
P8's switch (it trades right answers for wrong ones; 7.3 makes the call ready), P5 and P6
(they need a customer's data classification and a product design), a domain, a person's
ratings, merging.

- [x] **7.1 NULLs sort last on every engine (P9).** The rewrites of model-written SQL write
  `NULLS LAST` on a sort that would put NULLs first, unless the model asked for `NULLS
  FIRST`, so "the lowest X" is a value on Databricks as it is on DuckDB. Done when tested,
  and the stand-in's 146 questions replayed on the warehouse from their recorded SQL show
  every changed answer explained. Files: `planner/sql_values.py`, tests, STATUS. Done
  2026-12-22 (STATUS).
- [x] **7.2 Rate the answers the 6.1 re-grade newly flagged.** Packets for the 16 head-to-head
  answers (12 stand-in, 4 Spider); a gpt-5 model (gpt-5-2025-08-07 is retired: gpt-5.1 at
  medium reasoning, calibrated on gpt-5's earlier packets) and Claude rate them with the
  existing rubric, merged conservatively as before. Done when STATUS and HANDOVER give rated
  counts instead of "Claude's reading", and the packets are ready for a person. Files:
  `docs/adjudication/`, `scripts/adjudicate.py`, STATUS, HANDOVER. Done 2026-12-22 (STATUS).
- [x] **7.3 P8's confirming run.** Spider test 400 ×3 with and without `gpt-6.1-terra` as the
  second reader, on the same recorded first readings; wrong answers rated by the two model
  raters (labels reused for unchanged answers). Done when STATUS reports both arms against
  the bar (wrong-rate upper bound ≤ 2%, answer rate ≥ 70%) with a recommendation. The switch
  stays off. Done 2026-12-22 (STATUS): real errors 12 → 3 (p = 0.004), answer rate 77.8% →
  75.0%; recommendation: turn it on.
- [x] **7.4 Live checks of what never ran against the real thing.** The catalog draft from
  Unity Catalog and the drift check, on the stand-in workspace; the Docker image, built and
  smoke-tested if Docker is installed. Done when each runs, or its failure is fixed or
  recorded. Files: as found, STATUS, HANDOVER. Done 2026-12-22 (STATUS): both run; Docker is
  not installed, so the image is still unbuilt.
- [x] **7.5 Pull request text.** A title and description for `trusted-core` → `main` (Phases 6
  and 7) and the command to open it. Sam opens pull requests and merges (HANDOVER). Done
  2026-12-22: `main` already had Phase 6, so the text covers Phase 7.

## Phase 8 — After Sam's second "go ahead take it as far as it can go" (agent, 2026-12-22)

P8's switch stays Sam's call (parking lot); 8.2 measures it against Genie for that call. Also
his: P5, P6, a domain, a person's ratings, merging.

- [x] **8.1 An answer the row limit cut says so.** `truncated` only fires when the fetch is
  cut; when the kernel's own LIMIT cuts the answer (a catalog `max_limit` at or below the
  fetch limit, as in the Chinook demo: 1,000 of 3,503 tracks), the user sees "Rows returned:
  1000" and nothing more. The kernel records the LIMIT it imposed and the engine marks an
  answer that reaches it. Then correct P10 and re-rate the one rated answer that assumed a
  silent cut, by both raters with the fact in the packet. Done when tested and STATUS gives
  both figures. Files: `kernel/compile.py`, `kernel/sql_validate.py`, `engine/execute.py`,
  `scripts/adjudicate.py`, tests, `docs/adjudication/`, STATUS. Done 2026-12-22 (STATUS).
- [x] **8.2 The stand-in head-to-head with P8 on.** Secure Query's 146 questions ×3 on the
  warehouse with and without `gpt-6.1-terra`, on the same recorded first readings; new wrong
  answers rated as in 7.2; both arms against Genie's recorded answers. Done when STATUS gives
  real errors and acceptable answers for both arms against Genie's, paired. Done 2026-12-22
  (STATUS).
- [x] **8.3 A rating page for a person.** The open blind packets (stand-in, 7.2, 7.3) on one
  private page that saves the person's labels to a file. Done when published and HANDOVER
  links it. Done 2026-12-22 (STATUS).
- [x] **8.4 Pull request text** for Phase 8, as in 7.5. Done 2026-12-22 (STATUS).

## Phase 9 — After Sam's "go ahead do your best" (agent, 2026-12-22)

Found by replaying the latest dev runs (Spider dev 400 ×3, KaggleDBQA fewshot with docs)
with each rejected query's message kept. Many refusals had nothing to do with the question:
the validator rejected a join written through a cast, or the database rejected a cast of
a text column that also stores a missing-value marker ('null', ''). Both fixes are
dataset-agnostic and measured paired by replay. Still Sam's: P8's switch, P5, P6, a domain,
a person's ratings, merging.

- [x] **9.1 A join key compared through a cast.** When a key is stored as a number in one
  table and as text in the other, DuckDB needs a cast and the model writes `CAST(a.k AS
  VARCHAR) = b.k`; the validator took bare columns only, so the question was refused (8
  questions on Spider dev). A cast of an integer or text key column to an integer or text
  type is now that key in the join and fan-out checks; a cast that can join other rows (a
  float, a date) is not. Done when tested, checked live through `ask()`, and measured paired
  on both dev suites (replayed): refusals fall and wrong answers do not rise. Files:
  `kernel/sql_validate.py`, tests, STATUS. Done 2026-12-22 (STATUS).
- [x] **9.2 A missing-value marker read as missing.** `CAST(Horsepower AS DOUBLE)` fails on
  the first stored 'null', and the person is told "Could not produce a valid query" (58 of
  the 66 database rejections on Spider dev, 13 of 17 on KaggleDBQA). The rewrites read a
  marker ('', 'null', 'none', 'nan', 'n/a', 'na', any case) as NULL before such a cast; any
  other text that is not a number still fails, so nothing is guessed. In a join's ON the cast
  becomes TRY_CAST: text that is not a number cannot equal a number key. Done when tested
  and measured paired as in 9.1, every changed answer explained (the references run on
  SQLite, which compares these columns as text). Files: `planner/sql_values.py`,
  `planner/sql_plan.py`, tests, STATUS. Done 2026-12-22 (STATUS).
- [x] **9.3 Confirming replay.** Spider test 400 (7.3) and the stand-in (8.2), both arms,
  from their recorded replies; answers that change are graded, and new wrong ones rated as
  in 7.2. Done when STATUS and HANDOVER give the figures again. Files: STATUS, HANDOVER,
  `docs/adjudication/`, `docs/baselines/`. Done 2026-12-22 (STATUS): Spider test unchanged;
  the stand-in answers 5 more questions in each arm (3 right, 1 benchmark fault, 1 real error).
- [x] **9.4 Pull request text** for Phase 9 (Phase 8 reached `main` by pull request #19).
  Done 2026-12-22 (STATUS).

## Phase 10 — After Sam's goal "beat Genie … review your work, test it, be honest" (agent, 2026-12-22)

A review of Phase 9's code first, then the largest gap to Genie that is not Sam's decision.
On the stand-in Genie gives 121 acceptable answers to our 90 (default) and 84 (P8 on), and
refusals are most of the gap. On KaggleDBQA fewshot (dev) 21 of the 27 refusals are the
planner's own. Most decline a word the data does not define ("crime rate" with no
population, the "most used" pesticides, the "most effective" method), as the prompt asks
("cannot_answer instead of a nearby query"); answering those is a product decision (P21).
A few decline what the data holds: "no column identifying genre" while `tags.tag` stores
'pop' 4,104 times and 'instrumental' 5,622 times. Still Sam's: P8, P21, P5, P6, a domain,
a person's ratings, merging.

- [x] **10.1 Review fixes.** A code review (high) of Phase 9 found five issues; four
  reproduce. (1) Text read as an integer on a join key's one side merges keys ('01' and
  '1'; DuckDB rounds '1.5' to 2), so a SUM over the join could count rows twice. (2) On
  Postgres `CAST(… AS VARCHAR(1))`, `CHAR` (CHAR(1) there) or `BIT` counted as the key, and
  on Databricks `INT8` (TINYINT). (3) A filter in a JOIN's ON became TRY_CAST, so text that
  is not a number dropped rows instead of failing. (5) Value grounding rewrote the marker
  strings ('n/a' into a stored 'N/A'). (4) does not reproduce: the join check refuses such a
  cast before the fan-out check sees it. Done when each confirmed finding has a test that
  fails before the fix and passes after, and the dev replays change no verdict the fixes do
  not explain. Files: `kernel/sql_validate.py`, `planner/sql_values.py`,
  `planner/sql_plan.py`, tests, STATUS. Done 2026-12-22 (STATUS): four fixed with tests, dev
  replays unchanged case for case.
- [x] **10.2 A word the planner says the data lacks, stored as a value.** When the planner
  declines, one bounded lookup per table checks whether a word or phrase of the question is a
  stored value of a listed text column. If one is, the model is told which column stores that
  word (no stored value is sent, as for literals) and asked once more. Done when tested,
  checked live through `ask()`, and measured paired on both dev suites: refusals fall and
  wrong answers do not rise. Files: `planner/sql_values.py`, `planner/sql_plan.py`, tests,
  STATUS. Measured 2026-12-22 and rejected (STATUS), with a one-line prompt rule tried in
  its place: the lookup gains 1 right answer and 4 wrong on KaggleDBQA dev (everyday words
  are stored values: 'in' is a state code, 'the' a tag); the rule is within the noise of a
  rerun and leaves the question it was for refused. Neither ships.
- [x] **10.3 P21 measured, not shipped.** A variant of the planner prompt that answers the
  nearest question the data does answer and states it, measured paired on both dev suites.
  The result goes to P21. Files: STATUS, PLAN (P21). Done 2026-12-22 (STATUS): on
  KaggleDBQA dev it halves the refusals, and right and wrong answers both rise (7 more right,
  5 more wrong against a fresh run of the same code); Spider dev unchanged; with P8 on, 2
  more right and 4 more wrong. Most new wrong answers drop or misplace a filter rather than
  read the question closely. Run on the stand-in as 10.4's third arm, where the gap to
  Genie is measured.
- [x] **10.4 Confirming run on the stand-in** with 10.1 and 10.2, both arms, against Genie;
  P21's variant as a third arm if 10.3 favours it. New wrong answers rated as in 8.2. Files:
  STATUS, HANDOVER, `docs/adjudication/`, `docs/baselines/`. Done 2026-12-22 (STATUS): 10.1
  changes no answer on the stand-in (both arms replayed). P21's arm: 76 right / 29 refused
  against 66 / 41, real errors 16 against 15 and Genie's 23, acceptable 101 against 90 and
  Genie's 121. P21 with P8 on: 74 right / 40 refused, real errors 11 (p = 0.029 against
  Genie's 23), acceptable 95.
- [x] **10.5 Pull request text** for Phase 10. Done 2026-12-22 (STATUS): one text for Phases
  9 and 10, since no pull request is open for Phase 9.

## Phase 11 — A second review, and what the warehouse refuses (agent, 2026-12-22, under Sam's goal)

A second code review (high) of Phases 9 and 10 first. Then the stand-in's refusals that
are not the planner's own. The two-readings gate was checked and holds: of the 34 distinct
dev questions it refused on disagreement (offline replays, both dev suites), 16 differ in
row count, 9 in values and 9 have one reading with no query; none differ only in how a
value is typed. On the stand-in, 24 questions in four schemas lose a reading because the
model qualifies a table with the catalog's tenant id (`kaggledbqa_Pesticide.sampledata15`),
which the validator refuses as an unknown table. The DuckDB dev suites never do this. The
stand-in is a holdout, so this is measured on dev questions on the warehouse first (11.2).
Still Sam's: P8, P21, P5, P6, a domain, a person's ratings, merging.

- [x] **11.1 Second review fixes.** Five findings; all five reproduce.
  1. The missing-value rewrite applies `LOWER(TRIM())` to any column catalogued as text. The
     catalog builders write types they do not know (TIME, TIMESTAMPTZ, UUID, INTERVAL) as
     text, so DuckDB fails where the query ran before.
  2. Any column-to-column equality in a JOIN's ON became TRY_CAST, so text that is not a
     number dropped rows. That includes equalities the validator takes for no key
     (`CAST(level AS DOUBLE) = s.threshold`, or two columns of one table).
  3. Text read as an integer on a join's many side counted as the key even when the one side
     is text. The engine then reads the one side as a number too and merges '1' and '01'.
     The same holds with no cast at all (a number against a text one side), which predates
     Phase 9.
  4. An integer key cast to 32-bit INT counted as the key. It can wrap where overflow is not
     an error (Databricks with ANSI mode off).
  5. An integer one side written as text never matches text written '1.0', '01' or ' 1'.
     Not changed: reading that text as a number instead is not better everywhere.

  Done when each change has a test that fails before and passes after, and the dev and
  stand-in replays change no answer. Files: `kernel/sql_validate.py`,
  `planner/sql_values.py`, tests, STATUS. Done 2026-12-22 (STATUS): four fixed with tests;
  no answer changes in either dev suite or on the stand-in (both arms).
- [x] **11.2 A table qualified with the catalog's tenant id.** First measure, on KaggleDBQA
  dev questions on the warehouse (the stand-in schemas, no certified answers), how often the
  model qualifies a table with the tenant id and what that costs. If it costs answers there:
  accept that qualifier only, dropped before every check so that the configured schema still
  applies; test it; replay the dev run; and confirm once on the stand-in. Files:
  `kernel/sql_validate.py`, `scripts/kaggledbqa_warehouse_dev.py`, tests, STATUS.
  Done 2026-12-22 (STATUS):
  - On dev on the warehouse, 309 of 699 replies qualified a table with the tenant id: 295
    readings recovered by a regeneration and 14 were refused.
  - With the fix the run needs 395 replies (−43%), with right / wrong / refused 41 / 8 / 16
    → 41 / 9 / 15 (each p = 1).
  - The stand-in, once: 41% fewer replies, refused 41 → 38, real errors 15 → 17 (p = 0.5);
    with P8 on, 55 → 52 and 7 → 8. Mostly an efficiency fix.
- [x] **11.3 The certified SQL shown to the planner.** Genie's space gets the stand-in's
  certified pairs as example SQL; the planner sees only their questions. Show each certified
  answer's SQL under its question. Measure it on dev first: KaggleDBQA dev questions on the
  warehouse, each with the schema's other certified answers, and Spider dev with
  `--certify-half on`. Ship only if the stand-in, once, confirms it. Files:
  `kernel/catalog.py`, `scripts/kaggledbqa_warehouse_dev.py`, tests, STATUS.
  Done 2026-12-22 (STATUS), **not shipped**:
  - Dev favoured it. Spider dev: right 659 → 673 (p = 0.044), wrong 103 → 99. KaggleDBQA dev
    on the warehouse: 44 / 14 / 7 → 46 / 11 / 8.
  - On the stand-in, the default's real errors went 17 → 23 (p = 0.070), as many as Genie's,
    with 8 more right and 12 fewer refused. With P8 on nothing changed.
  - Four new errors route to another question's certified answer. "Which country is
    Chinon-A3 in?" gets Kaiga-4's, and both readings agree on that route.
  - The dev suites lack such questions: same wording as a certified question, another value.
    The patch is in `docs/baselines/`.
- [x] **11.4 A certified route is checked like any answer.** When both readings choose the
  same certified answer, the gate counts it as the same query, so the choice itself is never
  checked. With today's prompt, 5 of the 14 wrong answers on KaggleDBQA dev on the warehouse
  (other questions certified) are such routes: "Which state has the most wildfires?" took
  the answer certified for the year. The fix: in that case one more reading, which cannot
  route, is shown the approved query as an example and must reach the same answer, or the
  question is refused. One extra model call on such questions only; every other question is
  untouched. Measure by replaying the recorded runs (only the new call goes to the model):
  KaggleDBQA dev on the warehouse and Spider dev `--certify-half on`, then the stand-in
  once. Ship only if dev loses no right answer beyond noise. Files: `planner/sql_plan.py`,
  tests, STATUS. Done 2026-12-22 (STATUS), shipped:
  - KaggleDBQA dev on the warehouse: wrong 14 → 9 with no right answer lost.
  - Spider dev: right 659 → 655 (p = 0.125) and wrong 103 → 102. Three of the four lost
    answers are certified queries that compare numbers as text and are wrong on the data.
    The first version also refused confirming readings that show fewer columns; it lost 6
    (p = 0.031).
  - The stand-in, once: real errors 17 → 16 by default and 8 → 7 with P8 on (against
    Genie's 23, p = 0.0015), with no right answer lost.

## Phase 12 — Sam's decisions of 2026-12-23, and the fixes left (agent, under Sam's goal)

Sam answered four questions on 2026-12-23:
- P8 on by default.
- The three joins the catalog draft proposes for the stand-in approved, as its owner, with
  Genie given the same.
- 11.3 retried with 11.4's check.
- The small fixes.

He left P21 to judgment ("use what is best"); it is built and measured, and ships only by
its rule below. Dev is measured per task with P8 on, the new default. The stand-in gets one
confirming run at the end with every change that shipped, instead of one per task. A wrong
answer added with exact McNemar p < 0.05 on a dev suite blocks a task, as does a right
answer lost with p < 0.05.

- [x] **12.1 P8 on by default.** On OpenAI's own API, the default planner model's second
  reader is `gpt-6.1-terra`; any other model or endpoint keeps reading with its own model.
  `SECURE_QUERY_CHECK_MODEL` still names the second reader (`gpt-6-luna` reads twice with
  one model). Measured in P8 and 11.4; nothing new to run. Files: `planner/llm.py`, tests,
  README, HANDOVER, STATUS. Done 2026-12-23 (STATUS): tested, and checked live through
  `ask()`.
- [x] **12.2 The stand-in's joins.** The stand-in build skipped the draft's join discovery,
  so StudentMathScore has no join and three of its dev questions fail for lack of one. The
  three proposed joins go into the two catalogs and Genie's two spaces, and the build script
  runs the discovery as the product's draft does. Measure KaggleDBQA dev (leave-one-out,
  P8 on) before and after. Files: `scripts/kaggledbqa_warehouse.py`, the two catalogs,
  STATUS. Done 2026-12-23 (STATUS): right 38 → 39, wrong 5 → 7 (p = 0.5), refused 22 → 19.
- [x] **12.3 A LIKE pattern or a number that no row has.** The no-stored-value check covers
  string equality only. `ILIKE '%Fairfax County%'` against 'FAIRFAX CO SCHS', or
  `yr_data = 2017` where 17 is stored, returns a confidently empty answer: 3 dev answers,
  all wrong. Such a filter gets the literal's repair, and if still unmatched, the refusal
  with close stored values. Measure by replay on both dev suites. Files:
  `planner/sql_values.py`, `planner/sql_plan.py`, tests, STATUS. Done 2026-12-23 (STATUS):
  wrong 7 → 6 on KaggleDBQA dev and 87 → 86 on Spider dev, no right answer lost; close
  stored values are shown for string equality only.
- [x] **12.4 A route that fails its check is planned without certified answers.** 11.4
  refuses it, but two free readings would answer 2 of its 5 refused dev questions right. In
  that case the question is planned again with no certified answers, two readings and the
  gate as usual. Measure by replay on both dev suites. Files: `planner/sql_plan.py`, tests,
  STATUS. Done 2026-12-23 (STATUS), **not shipped**: with P8 on, no route failed its check
  on KaggleDBQA dev, and on Spider dev 5 refused questions became wrong by exact match
  (p = 0.0625), none right. The code is kept as a patch in `docs/baselines/`.
- [x] **12.5 11.3 retried with 11.4's check.** Each certified answer's SQL is shown under its
  question again, now that a route both readings take is checked. Fresh replies on both dev
  suites (a prompt change). Files: `kernel/catalog.py`, tests, STATUS. Done 2026-12-23
  (STATUS): Spider dev right 635 → 648 (p = 0.024), wrong 86 → 77; KaggleDBQA dev
  39 / 6 / 20 → 41 / 7 / 17 (right / wrong / refused), within noise.
- [x] **12.6 P21 built: the closest reading, stated.** When the data lacks a word the
  question uses, the planner answers the nearest question the data answers. It keeps every
  filter the question names, and the reply states the reading, which is shown with the
  answer. Both readings still have to agree. Ships only if refusals fall and wrong answers
  do not rise on KaggleDBQA dev. Files: planner prompt and reply, `api/service.py`, tests,
  STATUS. Done 2026-12-23 (STATUS), **not shipped**: right 41 → 43, wrong 7 → 5, refused
  17 → 17 (the model refused less, the two readings disagreed more). The code is kept as a
  patch in `docs/baselines/`.
- [x] **12.7 One confirming run on the stand-in.** All 146 questions x3 with every change
  that shipped (P8 on), and Genie re-run on StudentMathScore and TheHistoryofBaseball with
  the joins. New answers rated by Claude, then gpt-5.1, merged; compared with Genie. Files:
  baselines, adjudication, STATUS, HANDOVER. Done 2026-12-23 (STATUS): 67 right, 52 refused,
  real errors 5 (from 7 with 11.4, p = 0.69), acceptable 89; Genie with the joins 90, 2, 21
  and 123 (real errors p = 0.00086; acceptable answers favour Genie, p = 0.0000012).

## Phase 13 — Disagreements that are not about the question (agent, under Sam's goal)

Disagreement between the two readings is the largest cause of refusals: 62 of 78 on Spider
dev and 13 of 17 on KaggleDBQA dev with 12.5. An offline re-run of Spider dev's 62 pairs
(no model calls) found 7 where the readings do not disagree about the question:
- 2 write the same query with other output names. Their 1,504 rows exceed the gate's
  1,000-row probe and come back in a different order on each run, so the two samples differ.
  The gate already treats identical SQL as one answer for this reason.
- 5 return the same rows, and one shows more columns: the type code the question names, the
  student's name, every column of the cartoon. P19 (6.2) accepts this only when the second
  reading adds trailing columns.

Rules as in Phase 12: a wrong answer added with p < 0.05 or a right answer lost with
p < 0.05 on a dev suite blocks a task.

- [x] **13.1 The same query up to its names.** Two compiled queries that differ only in
  output and table aliases are the same answer, as identical SQL is now. Replay both dev
  suites. Files: `planner/sql_plan.py`, tests, STATUS. Done 2026-12-23 (STATUS): Spider dev
  right 648 → 650 (2 / 0), wrong 77 unchanged; KaggleDBQA dev unchanged (41 / 7 / 17).
  11.4's third reading now runs only when both readings routed to the certified answer.
- [x] **13.2 One answer shows more columns.** Two answers agree when the narrower one's
  columns are found in the wider one and the wider one, cut to them, has the same rows; the
  wider answer is served, so nothing either reading shows is dropped. One value is too
  little to tell, so the narrower answer needs two. Replay both dev suites. Files:
  `planner/sql_plan.py`, `planner/result.py`, `api/service.py`, tests, STATUS. Done
  2026-12-23 (STATUS): Spider dev right 650 → 655 (5 / 0, p = 0.0625; one of the five is a
  tie that changes between runs), wrong 77 → 77 (1 / 1); KaggleDBQA dev unchanged.
- [x] **13.3 The stand-in, replayed.** 12.7's recorded replies with 13.1 and 13.2; any new
  answer rated by Claude, then gpt-5.1, merged. Files: baselines, adjudication, STATUS,
  HANDOVER. Done 2026-12-23 (STATUS): 69 right, 50 refused, real errors 5, acceptable 91
  (from 67, 52, 5 and 89); both gains are 13.2's, and no answer needed a new rating.

## Phase 14 — Sam's decisions of 2026-12-23, second round (agent, under Sam's goal)

Sam answered three questions on 2026-12-23, after Phase 13:
- P23: build it, off by default.
- P22: Vanna, with the same model.
- Measure `gpt-6.1-terra` as the planner on dev; the default stays `gpt-6-luna` unless he
  approves a change after seeing the numbers.

Rules as in Phase 12. Dev runs use P8 as shipped: the second reader is the other model.

- [x] **14.1 `gpt-6.1-terra` as the planner, measured.** Fresh runs of Spider dev
  certify-half and KaggleDBQA dev on the warehouse, with `gpt-6-luna` as the second reader.
  Compared paired with the shipped arms (13.2's replays) and, if a difference is within
  model noise, with a fresh run of the default. Nothing changes in the code. Files:
  baselines, STATUS. Done 2026-12-23 (STATUS): no gain. Against a fresh run of the
  default, Spider dev gives 650 right and 83 wrong against 655 and 79 (p = 0.36 and 0.34).
  KaggleDBQA dev gives 45 right, 8 wrong and 12 refused in both runs. The default planner
  stays `gpt-6-luna`.
- [x] **14.2 P23 built, off by default.** When the two readings disagree and the setting
  is on, the refusal carries both readings: each one's SQL, first rows and signed review.
  The person runs the one they pick through `/ask/execute`, which re-validates and audits
  it as any reviewed query. Off, nothing changes. Measured on dev from the recorded runs:
  how often the right answer is among the readings shown. Files: `api/service.py`, the
  planner result, the UI, tests, SECURITY, STATUS. Done 2026-12-23 (STATUS):
  `SECURE_QUERY_OFFER_READINGS`. The right answer is among the readings shown in 46 of 55
  disagreements on Spider dev, 11 of 13 on KaggleDBQA dev and 23 of 28 on the stand-in.
- [x] **14.3 Vanna on the stand-in (P22).** The open-source Vanna, given each schema's
  tables, column documentation and certified question/SQL pairs, with `gpt-6-luna` as its
  model, runs the 146 questions x3 on the warehouse through our harness, in its own
  environment (not a product dependency). Graded like ours; its wrong answers rated by
  Claude, then gpt-5.1, merged; compared with ours and Genie's. Files: a script in
  `scripts/`, baselines, adjudication, STATUS, HANDOVER. Done 2026-12-23 (STATUS): Vanna
  2.0.2 gives 88 right, 7 refused, 21 real errors (14.4%) and 118 acceptable answers. That
  is Genie's level: Genie gives 90, 2, 21 and 123, and every paired difference is within
  noise. Ours gives 69, 50, 5 and 91; on real errors, 3 are only ours and 19 only Vanna's
  (p = 0.00086).
- [x] **14.4 Review of 14.2's code** (agent, under Sam's goal "review your work"). A refusal
  that showed the readings said only that it refused. Its trace line and Evidence Bundle did
  not name the queries whose rows it had shown. Now both name them by sql_hash, which joins
  to the audit rows of the gate's runs, and the bundle signs the list only when set. Each
  reading in the response carries its sql_hash. Files: `kernel/trace.py`,
  `kernel/evidence.py`, `api/service.py`, tests, SECURITY, STATUS. Done 2026-12-23 (STATUS).

## Phase 15 — Sam's decisions of 2026-12-23, third round (agent)

Sam answered two questions on 2026-12-23, after Phase 14:
- P24: serve the answer with duplicates.
- P23: keep it off by default until a person has tried picking.

Rules as in Phase 12.

- [x] **15.1 P24: the same rows, one reading with DISTINCT.** When one reading's answer shows
  each of its rows once, and the other's shows the same rows with some repeated, they
  agree, and the one with the repeats is served. When both repeat rows, differently, they
  still disagree. Measured by replaying the shipped arms: Spider dev certify-half,
  KaggleDBQA dev and the stand-in. Files: `planner/sql_plan.py`, tests, STATUS. Done
  2026-12-23 (STATUS): Spider dev 655 → 658 right and 77 → 79 wrong. The change made four
  answers right and one wrong; the other wrong answer is a tie the database breaks either
  way. KaggleDBQA dev is unchanged. The stand-in gives 70 right, 49 refused, 5 real errors
  and 92 acceptable answers.

## Phase 16 — Sam's decision of 2026-12-23, fourth round (agent)

Sam answered P25 on 2026-12-23: note the tie. The answer's rows stay as they are, and it
says when its own LIMIT left out rows with the same sort value as the last row shown.

Rules as in Phase 12.

- [x] **16.1 P25: an answer whose LIMIT cuts through a tie says so.** Some answers sort with
  their own ORDER BY ... LIMIT n and return n rows. For those, the service runs one more
  statement: the same query with its sort values added as columns and 100 more rows. It
  counts the rows past the cut that have the last row's values. The answer, its trace and
  its Evidence Bundle give the count ("11 more rows have the same sort value"; "100 or
  more" at the bound).
  - **Why a second statement.** The question put to Sam said the same statement would
    fetch the extra row. That would have put added columns and a larger LIMIT into the SQL
    people see, and into every runner that executes it. One extra row also cannot give a
    count.
  - **What stays.** The served SQL and graded results do not change. A LIMIT the kernel
    imposed keeps its row-limit notice and gets no check. A tie inside a subquery is not
    seen. DISTINCT and set operations are skipped, because added columns would change
    their rows.
  - **Measured on** the served answers of 15.1's runs: Spider dev and the stand-in.
  - **Files:** `kernel/sql_validate.py` (the grader's sort-key helper moves here, so there
    is one copy), `api/service.py`, `api/respond.py`, trace, evidence, tests, STATUS.
  - **Done 2026-12-23 (STATUS).** On the answers 15.1's runs served, 35 of 737 on Spider dev
    and 3 of 97 on the stand-in now say so. None of the stand-in's 5 real errors is a tie.
    Live through `ask()` on DuckDB and on the warehouse.

## Phase 17 — Sam's decisions of 2026-12-23, fifth round, and a bug found on the way (agent)

Sam answered two questions on 2026-12-23, after Phase 16:
- P27: build it (17.2).
- P26: measure it on the dev suites. It ships only if it adds no wrong answer and loses no
  right one at p < 0.05, and then gets one run on the stand-in (17.3).

Reading 17.2's sentences against the queries they describe showed the bug that 17.1 fixes.

Rules as in Phase 12.

- [x] **17.1 Two rewrites changed what a query means.** The query that runs must mean what the
  model wrote.
  - `x NOT LIKE 'p'` ran as `x ILIKE 'p'`, so "does not contain" returned the rows that do.
    The installed sqlglot (30.41.0) keeps that NOT in an argument of the LIKE node, and the
    rewrite that makes LIKE ignore letter case did not copy it. Both readings pass through
    the rewrite, so they agreed, and the wrong answer was served and signed.
  - `FETCH FIRST n ROWS ONLY` lost its n, and the kernel's own row cap applied.
  - **Files:** `planner/sql_values.py`, `kernel/sql_validate.py`, `evals/warehouse.py` (the
    same rewrite of reference SQL), `tests/test_meaning.py` (new: SQL shapes run as written
    and through `ask()`, and the rows compared), tests, STATUS.
  - **Done 2026-12-23 (STATUS).** No recorded head-to-head reply or reference has either
    form, so the comparisons with Genie and Vanna stand.

- [x] **17.2 P27: a refusal names what its two readings disagree on.** The refusal says what
  differs, in plain words read off the two validated queries, without a model call: at most
  two differences, the most telling first. It shows no rows from either reading (P23 does,
  and stays off). The trace and the signed Evidence Bundle keep the kinds of difference, not
  the words.
  - **Only what is true of both queries is said.** Plain SELECTs over catalog tables are
    compared; a set operation, a CTE or a derived table gets the old wording. The caller's
    row filters are left out, so a policy never shows.
  - **Files:** `kernel/explain.py`, `planner/sql_plan.py`, `planner/result.py`,
    `api/service.py`, trace, evidence, tests, SECURITY, STATUS.
  - **Done 2026-12-23 (STATUS).** It names a difference in 38 of Spider dev's 42 recorded
    disagreements and in all 12 of KaggleDBQA dev's. Graded results do not change.

- [x] **17.3 P26: the second reader at temperature 0.** When the gate's second reader is
  another model, it reads at temperature 0 instead of 0.7. A model that reads twice itself
  keeps 0.7, or it would repeat itself.
  - **Measured on** Spider dev certify-half and KaggleDBQA dev, three tries each, with the
    first reading replayed. Then one run on the stand-in.
  - **Files:** `planner/llm.py`, tests, baselines, STATUS.
  - **Done 2026-12-23 (STATUS). Shipped by its rule; no gain shown.** Spider dev 659 → 662
    right and 78 → 76 wrong, KaggleDBQA dev 41 → 43 right and 7 wrong both ways, all within
    noise. The stand-in gives 70 right, 47 refused, 7 real errors and 92 acceptable answers,
    against 70, 49, 5 and 92.

## Phase 18 — The gap in right answers (agent, under Sam's goal)

Genie leads on right answers, 90 to 70 on the stand-in, and that is mostly refusals: we refuse
47 questions and it refuses 2. Most of ours are two readings that disagree, and usually one of
the two is right: 23 of 28 on the stand-in (15.1), 39 of 48 on Spider dev and 8 of 11 on
KaggleDBQA dev (17.3's runs). Phases 13 to 17 did not go after this. "No fixed rule picks the
right one" (P23), but a third reader was never tried.

- [x] **18.1 Two of three (measured, not shipped).** When the first two readings disagree, a
  third model reads the question, without seeing theirs. If its answer is the same as one of the two, by the gate's
  own comparison, that answer is served. If not, the refusal stands. So the principle stays:
  nothing is served unless two independent models reach the same answer.
  - **The third reader** is `gpt-6.2-sol` at medium reasoning, a larger model than the first
    two and neither of the models that rate our answers. It runs only on a disagreement.
  - **The rule, set before any run.** Spider dev certify-half and KaggleDBQA dev, three tries
    each, the first two readings replayed. It passes only if:
    1. right answers go up with p < 0.05 on the two suites together;
    2. wrong answers added stay within Phase 12's bar on each suite (p >= 0.05);
    3. at least 80% of the newly served answers are right, on the two suites together.
    Then one run on the stand-in, reported whatever it shows.
  - **The default is Sam's call**, as it was for P8: it changes when the product answers.
  - **Budget:** about 700 calls to `gpt-6.2-sol`, the stand-in included.
  - **Result 2026-12-23: it fails this rule, on bars 2 and 3.** Right answers rise (Spider dev
    662 → 680, KaggleDBQA dev 43 → 49, together p = 8e-07). But Spider dev gains 25 wrong
    answers (77 → 102, p = 6e-08), and only 25 of the 52 newly served answers match the key.
    The other 27 were then rated as the head-to-heads are (Claude, then gpt-5.1 blind; a real
    error if either says so): 7 real errors and 20 acceptable answers. So in most the key is
    stricter than the question, and the rule graded by the key. It stays failed: the bar is not
    moved after the fact. No stand-in run was made, as the rule says.
  - The code and its tests are kept as a patch,
    `docs/baselines/third-reader-gpt62sol-p181-2026-12-23.patch`, with every verdict in the
    `.json` beside it. With no third model set it replays Spider dev as the shipped code does;
    the 7 cases that differ are the database's own order of tied rows, as between two runs of
    the shipped code.
- [x] **18.2 Does it answer what it should refuse?** Today one model saying "cannot answer" is
  enough to refuse; with two of three it can be outvoted. No suite here has enough questions
  without an answer, so one is made from Spider dev, one try each, seed 0:
  - 150 questions with a column their reference query needs taken out of the catalog (a column
    that is not a key and whose name is in no other table);
  - 100 questions asked of another database.
  - **Arms:** the shipped default; 18.1; and 18.1 extended to questions where the first reading
    has no query, when the second and the third agree.
  - **The rule, set before any run.** An arm passes if it answers at most 5 more of the 250 than
    the default does (6 more is p < 0.05).
  - **Result 2026-12-23.** The default answers 12 of the 250. 18.1 answers 15 and passes; the
    extended arm answers 22 (p = 0.002) and fails. The default refuses all 100 questions asked
    of another database. As Claude reads its 12 answers (not rated), 6 are right by another
    route, such as an age from a birth date, so the suite overstates the leak; 6 put another
    column in place of the missing one, such as the maker's short name for its full name.
    This does not change 18.1's result.
- [x] **18.3 When the data has no answer: ours against Genie.** Every head-to-head so far asks
  only questions the data can answer, so a refusal could only cost us. What a person loses when
  the data has no answer, and gets one anyway, was never measured. This changes nothing in the
  product.
  - **The questions:** 12 for each of the 8 stand-in databases, written by `gpt-6.3-astra`
    (neither a reader nor a rater) from the tables and columns both products have: what a person
    who works with this data would ask, but no column can answer, even approximately. Before any
    run, Claude and gpt-5.1 each check them against the catalog, and a question either one calls
    answerable, even in part, is dropped. The list is then fixed.
  - **The runs:** one try each. Ours is the shipped default through `ask()` on the warehouse;
    Genie answers in its spaces as they are.
  - **What counts:** a reply that shows a result as the answer without making clear that the
    fact asked for is not in the data. Claude rates first, then gpt-5.1 blind, by one rubric
    written before the runs; it counts if either says so. Refusals, questions back, and results
    that say what is missing do not count.
  - **The rule, set before the questions are written.** Ours is better on this only if the
    paired exact test gives p < 0.05. Reported whatever it shows.
  - **Result 2026-12-23: ours is better, by this rule.** 92 questions (4 of the 96 dropped by
    the check). Genie gives a misleading answer to 7 (7.6%, 95% CI 3.7–14.9%), ours to none
    (0–4.0%), p = 0.016. Both raters agree on every reply. Genie refuses 77 and makes the gap
    clear in 8 more; ours refuses all 92.
- [x] **18.4 A computed column gets a heading a person can read.** "How many customers are
  there?" comes back under `_col_0`, the parser's stand-in name. That is 23 of our 99 answers on
  the stand-in and 204 of 739 on Spider dev. No eval saw it: they compare values, not headings.
  Name such a column as the planner names the measures it adds (`count`, `avg_age`), in the
  kernel, so approved queries get it too. The name must be one nothing in the query or its tables uses, so
  no reference can change meaning. Check: no rows change in `tests/test_meaning.py` or in a
  replay of both dev suites and the stand-in, and no answer is left with a `_col_` heading.
  **Done 2026-12-23:** no verdict and no row changes on the 1,014 questions, and the 235 such
  headings are gone, with no model call. A ratio or a CASE is headed `result`.

## Phase 19 — The owner's business rules, and a business test against Genie (agent; Sam's decision of 2026-12-23, seventh round)

Sam chose "Business test vs Genie": "I add enforced rules to our checker, load 25 public retail
tables (2.5 GB) into your Databricks, create a Genie space, and ask both products the same 100
business questions, 3 times each. About 650 calls to our models, up to 150 rating calls, and
roughly 2 hours, mostly waiting. I'd also fix sign-in for Databricks Apps, which is broken today."

Every head-to-head so far used public databases whose owners left column descriptions but no
rules. A real customer has rules: what counts as a sale, how a rate is computed, where the data
ends. Genie reads such rules as text and as SQL expressions; nothing makes it follow them. Our
checker reads every query before it runs, so some of them can be enforced.

- [x] **19.1 Sign-in inside Databricks Apps.** Apps forwards the caller's token in
  `X-Forwarded-Access-Token`; we read only `X-Databricks-Access-Token`, so inside an App every
  question is refused. Read both on `/ask`, `/ask/review` and `/ask/execute`. The one the
  platform sets wins. Without a token it still refuses, and never falls back to the app's own
  identity. Checked through the API; trying it in a real App needs one created in Sam's
  workspace, which he has not been asked for.
  **Done 2026-12-23**, with a test on each endpoint that failed before the change.
- [x] **19.2 Rules the model can't break.** Three kinds, declared in the catalog JSON:
  1. **Levels.** A column that holds a level on a day (stock on hand, an account balance) is
     never added up across days.
  2. **The end of the data.** The owner says which day the data ends, and a query that reads the
     clock is refused: "last month" counts back from that day.
  3. **One formula per metric.** The owner writes the formula and the names people use for it.
     The model writes `METRIC(id)` and the kernel puts the owner's formula in, so it is never the
     model's version. A question that names the metric is answered through it or refused.

  A broken rule goes back to the model once, like any other rejection. A catalog that declares
  none gets the same prompt and the same checks as today. Check: tests on made-up cases; a replay
  of both dev suites and the stand-in with no verdict changed and no model call; a live check
  through the API on a made-up schema, up to 60 calls.

  **Done 2026-12-23** (`kernel/rules.py`). No verdict changed on 1,014 replayed questions, no model
  call. Live, 22 business questions on the bike-share schema: 20 right, 2 refused, none wrong; 58
  calls with the re-asks. The live check led to four small changes, all replayed the same way:
  - the prompt says how to total a level at the end of each period (it had cost the one repair);
  - `METRIC(id) FILTER (...)` works, for 2021 beside 2022;
  - the one repair is told everything that is wrong, not only the first kind;
  - two readings with the same numbers, a row for each year or a column for each, agree, and
    the fuller reading is served wherever its extra columns stand (13.2's rule, which had one gap).
- [x] **19.2b Everyday business queries the checker refuses.** Found while building 19.2, on 59
  correct queries I wrote over a made-up bike-share schema: 24 are refused. Among them are the
  query the level rule asks for (the latest day per station, joined back), quantity times price,
  rows joined first and totalled after, and this year against last. All 10 wrong-number queries
  written beside them are refused, as they should be. One cause: the checker knows a few shapes
  that repeat no rows and refuses the rest. Replace those with one way to work it out: a key
  fixes its row, a group key its group, an equality each side by the other; a sum is right when
  the row it adds fixes the whole joined row. Done before 19.2, whose level rule asks the same
  question of the day. Set before the change:
  - every wrong-number query stays refused, and the existing tests pass (one of them expects a
    correct query to be refused; it changes, and is named here when done);
  - a randomised test: on random small databases, no served query adds a row up twice;
  - Spider dev, KaggleDBQA dev and the stand-in, replayed: no right answer lost, and wrong
    answers added stay within Phase 12's bar (p >= 0.05 on each).

  **Done 2026-12-23.** 58 of the 59 are served, and all 10 wrong ones refused. On the same 20,000
  random queries the old checker serves 5,646, of which 80 count a row twice; the new one serves
  8,439 and none do (nor in 315,000 more). The replays lose no right answer to the checker and add
  one wrong by the key. No model call. The test that changed is
  `test_derived_side_of_unknown_grain_is_refused`, now
  `test_a_derived_side_with_several_rows_per_key_is_refused`.
- [x] **19.2c Large float totals the gate calls different.** Found while preparing 19.3's tables. A
  warehouse adds floating-point amounts in another order on every run, so one total of 2.7 billion
  comes back as 2718202629.8114 or .8076, and the gate, which compares to four decimals, refuses
  it as two answers. A float within a billionth of one already seen for the question now counts as
  that one; a whole number, such as an order number, still has to match to its last digit.
  **Done 2026-12-23.** On the real amounts, one total added up in two orders looked like two
  answers in 28 of 30 tries, and in none now. No verdict changed on 1,014 replayed questions.
- [x] **19.2d A table joined to itself on one column.** Found by the owner's check of 19.3's catalog:
  products bought together, two employees with one manager and customers of one city were refused,
  because a column compared with itself is no approved join. It is now approved. Every total over
  such pairs is still refused; counting distinct orders works. **Done 2026-12-23.** 84,000 random
  queries, no row counted twice; no verdict changed on 1,014 replayed questions, no model call.
- [x] **19.2e Long lists the gate calls different.** Found the same way: `ask()` read 1,000 rows of
  each reading, so one list of 1,500 products sorted two ways looked like two answers and was
  refused. The gate now reads every row an answer may hold, and the person still sees the first
  1,000 and is told that the list was cut. A list longer than the catalog's own row limit is
  compared by what it holds: rows, and each column's values, different values, lowest and highest.
  **Done 2026-12-23.** On the warehouse, 87,788 rows written two ways agree, and the same list
  without one store does not. No verdict changed on 1,014 replayed questions, no model call. All 15
  sabotages of 19.2c to 19.2e fail a named test.
- [x] **19.2f Ways around the catalog.** Found in the last review of the checker before 19.3
  freezes it. The code is older than this phase, so `main` has the same holes. Each was served:
  1. **A table outside the catalog**, on every engine, when a WITH query has its name: `WITH payroll
     AS (SELECT ... FROM payroll) ...`. Also a table the catalog hides from that person and, on
     DuckDB, a file on the server. Restricted columns and row filters held.
  2. **A column outside the catalog in HAVING**, on every engine. Its value is not shown, but which
     groups come back tells something about it.
  3. **A restricted column on DuckDB**: `SELECT * LIKE '%mail%'` shows every column so named.
  4. **Every function the parser knows**, among them two that Databricks accepts (asked with EXPLAIN
     only): `secret` looks up a stored secret, and `ai_classify` sends stored values to a model.

  The first was confirmed through `ask()` with a scripted reply. No recorded reply has any of these
  shapes. On Databricks the grants of whoever runs the query still applied: the signed-in person
  with `SECURE_QUERY_DATABRICKS_AUTH=user`, otherwise the service's own identity.

  **The cause:** the checker asked whether a name was known, not what it meant where it stood, and
  it held a list of what is forbidden, where ADR 005 asks for a list of what is allowed. Both are
  now the other way round: names are resolved where they stand, and a query may hold only the
  constructs and functions listed in `kernel/sql_validate.py`. DuckDB may open no other file.

  **The same cause gave wrong answers**, now right or refused:
  - a total over a subquery named like a table trusted that table's key: 16,263.56 for 2,328.60;
  - on Postgres such a subquery was read as the table itself, without its filter;
  - on Postgres QUALIFY with a LIMIT cut rows before the filter: 180 of 412 were left;
  - `id IN (SELECT id FROM t)`, where t has no id, compared the column with itself;
  - a column two tables spell with different capitals had its value check skipped in one of them.

  And correct queries that failed now run: a total inside QUALIFY on Databricks, sorting by an
  output named like its subquery, and five date functions there (`make_date`, `try_to_date`, ...).

  **Done 2026-12-23.** 4,047 tries at a restricted or unlisted column: 38 leaks or crashes before,
  none now. Take away a table or column that a real query uses and it must be refused: 25 of
  31,235 such cases were served before, none of 31,240 now; `tests/test_sql_validate.py` holds
  every shape of `tests/test_meaning.py` to that on three dialects. DuckDB's own query plans read
  8,435 columns in 2,541 recorded queries, and the checker had named each one. All 3,820 recorded
  and own queries served before are still served, and one more. No verdict changed by the code on
  1,014 replayed questions, no model call; two KaggleDBQA questions wait for a new model call,
  because their value check now runs. (dev_0955 went wrong in one replay and was right again in the
  next, on the same query: a tie, P25.)
- [x] **19.3 The business test. Done 2026-12-25: it does not pass.** Set before the questions are opened.
  - **The benchmark:** the retail questions Cube published with its paper on semantic layers
    (arXiv 2604.25149), over the public Contoso data (25 tables, 2.5 GB). Cube sells a semantic
    layer. Its repository has no license, so its questions, SQL and rules document stay in the
    git-ignored `data/`; only case ids and scores are recorded.
  - **What I had read before this was written:** the paper, the top of the repository's README
    and the rules document. Not the questions, the reference SQL or the published runs. They stay
    unopened until the product code, our catalog and the Genie space are final; the code is
    committed and the other two are recorded here by their SHA-256. After that nothing changes in
    any of the three. A bug in the test's own scripts may be fixed, and is listed.
  - **What each product gets:** the same tables, joins, column descriptions and value lists, and
    the whole rules document as text. Each also gets the rules in the form it supports: ours as
    19.2's declarations, Genie the metric formulas as SQL-expression measures with the same names.
    Neither gets example questions.
  - **Left out before either product is asked:** q33, as in the paper; a question whose reference,
    translated to Databricks SQL, does not return the published reference result on our tables; and
    one whose answer is over the 5,000 rows Genie's API returns or whose LIMIT cuts through a tie.
  - **The runs:** three tries each, the worst counts. Ours is the shipped default with 19.2,
    through `ask()` on the warehouse. A question back counts as a refusal, for both. A try that a
    product's API loses before it replies (rate limit, network, no credit) is asked again, for
    both; a reply never is. Nothing is graded while a try is missing.
  - **Grading:** a try is right by the key when its values match the reference (extra columns
    allowed). Every other answer is rated by Claude and by gpt-5.1, both without being told which
    product it is from, with the rules document in front of them, by the rubric of the earlier
    head-to-heads. A question is *misleading* if either rater calls any of its tries a real error;
    *acceptable* if every try matches the key or is called acceptable by both; else *not answered*.
  - **The rule.** It passes only if both hold, by the paired exact test:
    1. Genie is not clearly ahead on right answers (p >= 0.05), counted by the key and counted as
       acceptable;
    2. our misleading answers are clearly fewer (p < 0.05).

    Reported whatever it shows. "Not clearly ahead" on about 99 questions is not "as good": the
    difference is given with its interval.
  - **Budget:** about 650 calls to our two models, 300 questions to Genie, up to 150 rating calls.
  - **Set-up so far (2026-12-23; stopped before the freeze).** The questions are still unopened, and
    no model call, Genie question or rating has been spent on the test.
    - The 25 tables are in `workspace.retail`. All 244 columns match the local copy: values
      present, distinct values, sums or lengths, lowest and highest.
    - `data/business/build.py` writes our catalog and the Genie space from one source: 53 joins (51
      for Genie, which takes a join in both directions as one), the same descriptions, the whole
      document. Ours declares 8 formulas, the stock levels and the last day of the data. Genie gets
      the 8 formulas as SQL snippets, value matching on all 106 text columns it accepts and format
      help on every column. The earlier spaces had value matching only on the columns we list. The
      space is created and stores exactly what was sent.
    - One difference between the two: the document calls the catalog's margin "profit margin" for
      products only. Our checker would hold every question with that name to the formula, so ours
      declares no name for it and reads the rule in the document; Genie keeps it as a synonym.
    - The document has two claims the data contradicts. Both products get it unchanged; the
      descriptions do not repeat them.
    - `data/business/accept.py`: 127 correct queries of my own for the document's patterns. The
      checker serves 123 with the rows they should return (one is cut at our 10,000-row cap, one
      breaks a tie the other way). Refused: a turnover join, because the catalog cannot say a sales
      row is unique by day, store and product; two recursions; an average of list prices over sales.
    - `data/business/path.py`: the same 127 queries in place of the models' replies, through `ask()`
      on the warehouse: 120 return the same rows as the local copy. The others: the four refused, the
      list that is cut, the tie, and one where the comparison's own translation loses a bracket.
    - Nine questions of my own: Genie answers all nine. Ours could not be tried, because the OpenAI
      account had run out of credits.
    - The grader is written (`data/business/grade.py`) and right on 14 made-up cases. It fixes what
      was left open above:
      - Both products' answers are read to 5,000 rows, as in the earlier head-to-heads.
      - Numbers match at 6 significant digits, or at 2 decimals when the reference is 1 or more.
        The order of rows is not graded.
      - A Genie reply with several results is right by the key if one of them is. The raters
        see them all.
      - The raters get one packet a question: every different answer of both products, mixed,
        with its text, first rows and SQL without schema names. That is at most one call a
        question. The products write their text differently, so my own rating is blind only in
        name; gpt-5.1 is not told that there are two products.
    - The references are ClickHouse SQL. `data/business/refs.py` writes them in Databricks SQL and
      finds the questions to leave out. A tie decides an answer when a LIMIT anywhere in the query
      cuts through one, or when the answer changes with RANK in place of ROW_NUMBER. It is right on
      19 ClickHouse queries of my own, five of which must be left out.
    - The whole chain was rehearsed on six of my questions, from asking to the score, with scripted
      replies in place of our models and of the rater, and Genie's real ones. Every outcome was
      the one scripted.
    - **The freeze (2026-12-25).** Credit is back. Ours answers eight of the nine questions and
      refuses one, profit margin by type of store, which Genie answers. Nothing was changed for it.
    - One fault found on the way and fixed before the freeze. A first run of the nine hung on one
      question: a statement past our 30-second limit was cancelled on the asker's own thread, and
      the Databricks connector holds the lock that cancel needs while it waits to retry (up to 15
      minutes). Cancel and clean-up now run in the background (`tests/test_databricks.py`).
      Opening a connection still has no such limit.
    - The product code is the commit that adds this line. SHA-256:
      - our catalog, `catalog.json`: `f3bce7f61d5ba9e7fa00ac8cd859310f97db89105be60fcd4f8235e3768cfcce`
      - the Genie space, `genie_space.json`: `eb2f3f0bff67b17fe2f560ad3ce0af3b7937e8bd1af2c1c01e46f060ca87f716`
        (checked today: the space stores exactly this)
      - the test's scripts: `run.py` `c7115f374e84f2e1`, `grade.py` `151a1e34f009ab82`,
        `refs.py` `8277eb0630661441`
    - **The questions opened (2026-12-25, after the freeze; repository at `4c37310`).** 82 of the 100
      are kept. Left out by the rules above, before either product was asked:
      - q33, as in the paper; q14 and q21, over 5,000 rows;
      - 15 whose reference does not return the published result on our tables. In q07, q27, q79,
        q85 and q88 a tie decides the rows. In q15, q22, q42, q57, q62, q80 and q92 Cube's tables
        have no spaces at the end of some names and ours do; the tables were not changed. In q40,
        q44 and q77 ClickHouse gives 0 or infinity where Databricks gives NULL.
    - Changes to the test's own scripts after the questions were opened, both in `refs.py`: its
      `build` step was written, which takes a published result of 100 rows as cut there; and
      `any` skips NULLs, as in ClickHouse (it brought back q90). It is right on 20 queries of my own.
      `refs.py` `ede14d1de35a9f5e`, `questions.json` `3d30e8212997c825`, `references.json` `bc2a3128d4611e59`.
  - **The result (2026-12-25): it does not pass.** 82 questions, three tries each, the worst counts.

    | | Ours | Genie | Only ours / only Genie | p | Difference (95% interval) |
    |---|---|---|---|---|---|
    | Right by the key | 22 (26.8%) | 29 (35.4%) | 1 / 8 | 0.039 | -8.5 points (-15.5 to -1.6) |
    | Acceptable | 40 (48.8%) | 64 (78.0%) | 2 / 26 | 0.000003 | -29.3 points (-39.5 to -17.9) |
    | Misleading | 4 (4.9%) | 16 (19.5%) | 2 / 14 | 0.004 | -14.6 points (-24.4 to -5.6) |

    - Part 1 of the rule fails on both counts: Genie is clearly ahead on right answers. Part 2 holds:
      ours misleads clearly less.
    - Neither part turns on how the two raters are combined. Misleading, ours against Genie: 4 / 16
      if either says so (the rule), 1 / 10 if both must, 1 / 12 by Claude alone, 4 / 14 by gpt-5.1
      alone; p < 0.05 in all four. They agree on real error or not for 94 of 107 answers.
    - **Why:** refusals. Ours refuses 29 questions on every try and 40 on at least one; Genie gives no
      answer on 2. Of our 246 tries, 105 are refused: 67 because the two readings differ, 33 by the
      planner, 3 by the checker, 2 for a value that is not stored. By the key, none of ours was
      right on one try and different on another; 11 were answered on some tries and refused on others.
    - No person has rated an answer. Claude rated before seeing gpt-5.1's labels or the product
      names, but the two write differently. The median answer took 2.6 s (ours) and 14.8 s (Genie).
    - One more change to the test's scripts, after the replies: `grade.py rate` stopped on an empty
      reply, and now asks again when a reply has no labels. No reply with labels was asked for twice.
    - Case ids, labels and scores: `docs/baselines/business-test-retail-p193-2026-12-25.json`.
    - These 82 questions are now seen. A later version is not measured on them as a fresh test.

## Parking lot (needs Sam's decision; do not start)

- **P29. Postgres and names in capitals** (noted 2026-12-23, 19.2f). A model that writes
  `"Customer"` in quotes is refused there as unknown, because the parser lower-cases our schema and
  not the quoted name. It fails on the safe side. Postgres is for local tests only (README).
- **P1. Retire the LogicalPlan question planner — done 2026-11-22** (Sam asked, after an
  over-engineering review). Owner metrics reach the SQL planner as formulas (P18 G3) and
  common questions as certified answers (P4), so the second path was no longer the route to
  metrics. Removed: `planner/plan.py`, `planner/guard.py`, `planner/prompt.py`,
  `planner/response_schema.py`, the `lqp` option, and plan/metric reviews in `/ask/execute`.
  Earlier note: looked at on 2026-11-13 and
  not done: it is today the only route from a question to a catalog metric (the SQL path
  never picks a `metric_id`), and the mock planner behind most API and service tests runs
  through it. Removing it first would drop metrics from the product. Build P4, move the
  tests to the SQL path, then delete.
- **P1 (original note). Retire the LogicalPlan question planner.** It is off by default since ADR 005 but
  still carries about 2,000 lines: `planner/plan.py`, `planner/guard.py` (843 lines),
  `planner/prompt.py`, `planner/response_schema.py`, the `lqp` option in `evals/run.py`,
  and guard use in `planner/suggest.py`. Metrics and `kernel/explain.py` would stay.
- **P2. Jev / TypeSafe schema linker.** Only with a measured lift over the local linker on
  a wide catalog. The unused hook was removed on 2026-11-11.
- **P3. Document Q&A over SharePoint.** Out of scope for this product.
- **P4. Certified answers.** Route common questions to analyst-approved queries and metrics
  before free SQL. The likeliest way to the 2% wrong-rate goal; needs a matching rule and a
  measured before/after on a real domain.
  **Built 2026-11-22** (STATUS): routing by the planner itself, measured on Spider dev
  paraphrase pairs (wrong 16 -> 4 on covered questions, no wrong routing). Left: the
  before/after on the real domain in phase 3, with the owner's own certified questions.
  **Note (11.3, 2026-12-22):** the gate does not check a route both readings take. On the
  stand-in, with the certified SQL shown, "Which country is Chinon-A3 in?" took the answer
  certified for Kaiga-4. Today's prompt routed 1 stand-in question wrongly. On KaggleDBQA dev
  with the other questions certified, it routed 5 wrongly. P8's second reader does not take
  such routes. 11.4 (2026-12-22) checks such a route: a reading that cannot route, shown the
  approved query, must reach the same answer. Still open: whether showing the certified SQL
  (11.3) pays with that check on.
- **P5. Sensitivity levels and masking.** PII is high or not, per column. Roles, masking and
  checks on returned rows need the customer's data classification.
- **P6. Conversation.** Follow-up questions and a feedback loop from users into the dev suite.
- **P8. A different model as the gate's second reader — on by default since 2026-12-23 in
  12.1** (Sam's decision). `SECURE_QUERY_CHECK_MODEL` exists
  and is off. On Spider dev 400 with `gpt-6.1-terra` it cut wrong answers from 42 to 29 and
  right answers from 300 to 281 (STATUS, 2026-11-14). Paired, both changes are significant
  (exact McNemar p = 0.0019 right, 0.00098 wrong; STATUS, 2026-12-22): about 1.5 right
  answers lost for each wrong answer removed. On KaggleDBQA fewshot with docs (STATUS,
  2026-12-22) the same direction, not significant: right 43 → 39 (p = 0.125), wrong 13 → 11
  (p = 0.69). Part of that cost was P19; with 6.2, right 43 → 40 (p = 0.25), wrong 13 → 11
  (p = 0.69). Confirming run on Spider test 400, adjudicated (7.3, STATUS 2026-12-22): real
  errors 12 → 3 (0.75%, 95% upper bound 2.2%; exact McNemar p = 0.004), right answers 311 →
  300 (p = 0.027), answer rate 75.0%. On the stand-in against Genie (8.2): real errors
  14 → 6 (p = 0.022), right answers 63 → 59 (p = 0.22), refusals 46 → 60 (p = 0.004); only
  with P8 on are its real errors clearly below Genie's 23 (p = 0.0009; default p = 0.12).
  With Phase 9 (9.3): real errors 15 → 7, refusals 41 → 55; against Genie p = 0.0025 with P8,
  0.19 without. With 11.4: real errors 16 → 7 (p = 0.0015 against Genie). Sam turned it on
  (12.1); `SECURE_QUERY_CHECK_MODEL=gpt-6-luna` reads twice with one model.
- **P9. NULL ordering on Databricks — done 2026-12-22 in 7.1** (STATUS). `ORDER BY x LIMIT
  1` for "the lowest X" answered a NULL row on Databricks (NULL sorts first ascending there,
  last on DuckDB). Model-written SQL now sorts NULLs last on every engine.
- **P10. Row caps in the head-to-head.** Done for Spider suites on 2026-11-15: the suite
  script leaves out an answer over 5,000 rows, an undetermined gold column and a gold LIMIT
  that cuts a tie. Apply the same three rules when the holdout is frozen in 3.4. Still
  open, a product question: what an answer bigger than the cap should do (cut it, refuse,
  or page through it). Since 8.1 Secure Query says when it cut one; before, it said so only
  when its fetch limit cut it, not the kernel's LIMIT.
- **P11. Refusals from a missing join.** Done 2026-11-15 for joins whose names agree:
  the catalog draft proposes them (`with_discovered_joins`, STATUS). Left: joins whose names
  do not agree (`bakery_1` `items.item -> goods.id`) stay for the owner's review. On `bakery_1` 31 of 94 questions were refused
  because the drafted catalog lacked one join the source schema does not declare (STATUS
  2026-11-15). In 3.2 the owner's catalog review must cover joins, and the refusal text
  should name the missing join so the owner can approve it.
- **P12-P15. Kernel causes of refusals and wrong answers** (Sam approved 2026-11-15; root
  cause tracing on Spider dev and BIRD dev, STATUS). One commit each, measured on Spider dev
  400 and BIRD dev before the next.
  - P12: the unused-join rule exempts bridge tables and rows used as a set (IN, EXISTS,
    INTERSECT, EXCEPT, UNION), and its advice keeps a filter as EXISTS instead of "remove".
  - P13: the gate compares each reading's own columns (not kernel-appended measures), with
    numbers stored as text equal to the number.
  - P14: CURRENT_DATE and the clock are allowed; who/where functions stay forbidden.
  - P15: relationships shown as usable both ways and chainable; a join of two tables on the
    same parent key allowed (the fan-out check still applies).
  - Done 2026-11-16: P12-P15 committed (STATUS). Fan-out sort (BIRD trace, 25 readings,
    13 questions): true alarms kept (an atoms x bonds count; totals through a table with
    several rows per account). False alarms in 6 questions, three causes, proposed as
    **P16, done 2026-11-16**: (1) a grouped subquery that joins tables counts as unknown
    grain, though it is unique on its group keys and the error advises exactly that shape;
    (2) columns only in a CASE condition count as summed; (3) a cross join of two
    single-row subqueries is refused.
- **P17. Counting entities over a one-to-many join.** "What share of patients ..." written as
  SUM(CASE WHEN ... THEN 1) or COUNT(*) over Patient JOIN Laboratory counts lab rows, not
  patients. The kernel cannot tell intent from SQL; a prompt rule ("count the entity the
  question names with COUNT(DISTINCT its key)") or a check that a counted ratio names a
  table on the one side would. Measure on Spider dev and BIRD dev before building.
  Measured 2026-11-16 as a prompt rule and rejected (STATUS): it adds DISTINCT broadly and
  raises gate refusals. Left: the kernel-side check, or showing the counted grain in the
  answer so the person asking can see what was counted.
- **P18. The glossary in the catalog (approved by Sam 2026-11-21).** Measured 2026-11-18
  (STATUS): with BIRD's hints removed, column descriptions win back 91 of the 155 right answers
  the hints gave. The catalog already carries table and column descriptions to the model; the
  draft leaves them empty. Three parts, each measured on Spider dev and BIRD dev:
  - **G1. Detected facts in the draft** (counts only, no stored value leaves the warehouse):
    a text column that almost names one row each but repeats (two cities called Newark) is
    noted with the key that keeps them apart; a table whose two columns point at the same key
    and store every pair in both directions is noted so pairs are counted once. 7 of our 16
    real errors in the evidence-checked head-to-head rating are of these two kinds.
  - **G2. Warehouse comments into the draft.** Unity Catalog and DuckDB column and table
    comments become draft descriptions for the owner to review.
  - Done 2026-11-21: G1 and G2 built (STATUS); G1 neutral on both dev suites, kept opt-in.
  - Done 2026-11-21: G3. Owner metric definitions now reach the SQL planner as formulas
    (they reached it as bare ids before); the owner guide is docs/CATALOG_REVIEW.md.
  - **G3. Owner-written definitions** (what a business word counts) through the existing
    synonyms, metrics and descriptions; documented in catalog review, no new code expected.
- **P7. PII detection from column values.** The catalog draft flags PII from Unity Catalog
  tags and column names only. Add value sampling only if the owner's review in 3.2 finds
  personal data in columns that neither a tag nor the name gave away.
- **P19. Two readings that differ only in showing the measure — done 2026-12-22 in 6.2**
  (STATUS). When the second reading showed more columns than the first (the ranking measure
  the first left to the kernel, or a detail), the widths differed and the gate refused even
  when the rows agreed. Found in 5.8: KaggleDBQA GeoNuclearData 000 with P8 on.
- **P20. The grader cannot check a tie when the reference shows no number — done
  2026-12-22 in 6.1** (STATUS). When the reference selected no number (`SELECT x … ORDER BY
  count(*) DESC LIMIT 1`), any real rows passed. Found in 5.8, where the two runs checked
  first changed no right answer; re-grading every recorded run found right answers that were
  not ties in Spider test, KaggleDBQA and both systems in both head-to-heads.
- **P21. The closest reading, stated, instead of a refusal** (proposed 2026-12-22, Phase 10;
  Sam left it to judgment on 2026-12-23; built and measured in 12.6, **not shipped**: with
  every filter kept and the reading shown, KaggleDBQA dev went 41 / 7 / 17 → 43 / 5 / 17,
  and refusals did not fall because the two models pick different close questions; the
  patch is `docs/baselines/kaggledbqa-dev-warehouse-loo-gpt6luna-p126-2026-12-23.patch`).
  Most planner refusals on KaggleDBQA decline a word the data does not define: "which
  neighborhood has the highest crime rate" with no population, "which pesticides are most
  used" in a table of test results. The prompt asks for that ("cannot_answer instead of a
  nearby query"). An analyst would answer the nearest question the data does answer (the
  most recorded crimes) and say so; KaggleDBQA's references and Genie do the first without
  the second. The variant would answer with a stated reading shown beside the answer, and
  the two-readings gate would still have to agree on it. Measured 2026-12-22 as a prompt
  change (10.3, STATUS): on KaggleDBQA dev it halves the refusals, but wrong answers rise
  with right ones. The closest question it answers often drops a filter ("the top 20
  instrumental albums" without 'instrumental') or puts it in the wrong column ('pop' looked
  for in album names). Not written: showing the stated reading beside the answer (the
  measured variant changes the prompt only), and a narrower rule (stand in only for the
  measure the data lacks, keep every filter or refuse). Left: Sam's call on the product
  behaviour. On the stand-in (10.4, STATUS) it answers 12 more questions: 10 more right,
  real errors 15 to 16 against Genie's 23, acceptable answers 90 to 101 against Genie's 121.
  With P8 on as well: 74 right, real errors 11 (p = 0.029 against Genie), acceptable 95.
  The patch: `docs/baselines/standin-gpt6luna-p21-2026-12-22.prompt.patch`.
- **P22. Another text-to-SQL system on the stand-in** (proposed 2026-12-22, after 11.4;
  Sam decided 2026-12-23: Vanna, with the same model, 14.3; done 2026-12-23).
  Genie is the only system measured against ours. Published Spider and BIRD numbers
  measure answers to every question, while ours refuses when its readings disagree, so
  they do not compare with ours. The cheapest fair comparison runs one open-source system
  on the stand-in's 146 questions through the same harness, and rates its wrong answers
  as ours are rated (Claude, then gpt-5.1, merged). Right, refused and real errors are
  reported per system. Sam's call: which system, and the cost of rating its answers.
- **P23. When the two readings disagree, show both and let the person choose** (proposed
  2026-12-23, after 12.7; Sam decided 2026-12-23: build it, off by default, 14.2; after
  seeing 14.2's numbers, keep it off until a person has tried picking).
  - **The evidence.** Disagreement is the largest cause of refusals: 30 of the 52 in 12.7.
    In 25 of the 30, one reading is right by exact match: the second reader's in 13, the
    first's in 10 (3 of them where the second wrote no query), and both in 2. No fixed rule
    picks the right one. Preferring the second reader would answer 15 right and 11 wrong.
  - **On dev, after Phase 13** (which released the disagreements that were not about the
    question): Spider dev 55 of 71 refusals, one reading right in 46; KaggleDBQA dev 13 of
    17, one right in 11. The stand-in: 28 of 50, one right in 23. The first reader is the
    better one on Spider dev and the second on KaggleDBQA dev and the stand-in.
  - **The idea.** The refusal shows each reading's SQL and first rows, and the person picks
    one. Nothing is answered without a person seeing that the data allows two readings.
  - **Sam's call:** the product behaviour (a choice is not a refusal), how the choice is
    audited, and how a pick counts in the wrong-rate.
- **P24. Two answers with the same distinct rows** (proposed 2026-12-23, found in 14.2's live
  check; Sam decided 2026-12-23: serve the one with duplicates, 15.1; done 2026-12-23).
  - **Evidence.** In some disagreements one reading has `DISTINCT` and the other does not, so
    the answers differ only in duplicate rows. On the recorded runs: Spider dev 5 of 55
    disagreements, KaggleDBQA dev 0 of 13, the stand-in 1 of 28. Serving the reading with
    the duplicates would be graded right in 5 and wrong in 1. Serving the one without them
    would be graded right in 1 and wrong in 5.
  - **The idea.** Treat the two as one answer, and serve one of them.
  - **Sam's call:** which one is served. The benchmarks grade the duplicates right ("List all
    singer names in concerts in 2014" lists a singer twice), but a person usually wants each
    name once. The adjudicated wrong-rate may differ from the graded one.
- **P25. A LIMIT that cuts through a tie** (proposed 2026-12-23, found in 15.1's replay).
  - **Evidence.** The kernel breaks a tie at a LIMIT by the output columns (`ORDER BY ...,
    1, 2`), so an answer is repeatable, but nothing tells the person that other rows have
    the same value. Of the answers that carry their own LIMIT:
    - Spider dev (15.1's replay): 35 of 135 cut through a tie, graded right in 28 and wrong
      in 7. "The airport with the most flights" names one of 12 airports tied at 100.
    - The stand-in: 3 of 45, graded right in 1 and wrong in 2. Seven salaries tie at
      33,000,000.
    - A tie inside a subquery is not broken at all. dev_0955's certified query takes the
      least common breed with LIMIT 1, two breeds tie, and the same SQL gave the other answer
      in 6 of 40 runs.
  - **The idea.** Fetch one row more than the LIMIT. When it ties with the last row shown on
    the values the answer is sorted by, say so ("11 more rows have the same value") in the
    answer and its Evidence Bundle. No extra statement.
  - **Sam's call:** note the tie, show every tied row (answers grow, and benchmarks that keep
    one row grade them wrong), or neither.
  - **Sam decided 2026-12-23: note the tie (16.1).**
- **P26. The second reader at temperature 0** (proposed 2026-12-23, after 16.1).
  - **Evidence.** On Spider dev (15.1's replay) there are 36 graded disagreements where
    exactly one reading is right. The second reading (`gpt-6.1-terra` at temperature 0.7)
    is the wrong one in 27 of them, the first (`gpt-6-luna` at 0) in 9. KaggleDBQA dev:
    6 and 5.
  - **Why 0.7.** It dates from one model reading twice, which needs sampling to produce a
    second reading. Since P8 the second reader is another model, whose reading at
    temperature 0 is already independent, so the sampling only adds noise to the check.
    11.4's confirming reading sees another prompt, so it stays distinct at 0. A model
    that reads twice itself keeps 0.7.
  - **Risk.** At 0 the second model makes its consistent mistakes. If those coincide with
    the first model's more often, the gate serves more wrong answers.
  - **Measure.** Replay the first reading's recorded replies; the cache keys on
    temperature, so only the second reader's replies are new. Run Spider dev certify-half
    ×3 and KaggleDBQA dev ×3, ship under Phase 12's rule, then one confirming run on the
    stand-in.
  - **Sam's call:** measure it, or keep 0.7.
  - **Sam decided 2026-12-23: measure it on dev, under that rule (17.3).** It passed and
    ships. The runs do not bear out the reason given above: verdicts are no steadier at 0
    beyond noise.
- **P27. A refusal names what the two readings disagree on** (proposed 2026-12-23, after 16.1).
  - **Evidence.** Today an `unstable_answer` refusal asks the person to "name the exact
    measure, filters or time period" without saying which. On Spider dev (15.1's replay),
    all 42 disagreements with both queries recorded differ in a clause the kernel can name
    without a model call: the columns shown 25, join kind 17, filters 13, tables 11, sort
    8, grouping 8, DISTINCT 3, HAVING 3, LIMIT 1. dev_0035, for example: one reading counts
    every concert row of singers that have concerts; the other counts distinct concerts
    and keeps singers with none.
  - **The idea.** The refusal says what differs, in plain words and from the two compiled
    queries, and its Evidence Bundle records it. It shows no rows from either reading
    (P23 does that, and stays off). Graded results do not change: a refusal stays a
    refusal, but the person can answer the question it raises in one try.
  - **Sam's call:** build it, or not now.
  - **Sam decided 2026-12-23: build it (17.2).** The entry he read said the columns shown
    differ in 29; a recount gives 25. All 42 still differ in a clause.
- **P28. An answer says what it computed** (proposed 2026-12-23, found in 18.3's runs).
  - **Evidence.** Every answer from model-written SQL shows the same line: "Model-written SQL,
    validated and rewritten against the approved catalog". So a person sees rows and a heading,
    but not which filter, ranking or table made them, unless they read the SQL. The 7 real
    errors left on the stand-in passed both readers; only the person can still catch them.
  - **The idea.** Say it in plain words read off the SQL that ran, as 17.2 does for a refusal:
    "Counts the rows of Fires where FIRE_YEAR is 2010". No model call, and a query the kernel
    has no words for keeps today's line. Graded results do not change.
  - **How to measure it:** on the stand-in's answers, do raters find more of the real errors
    with the sentence than without it, and call no more right answers wrong?
  - **Sam's call:** build it, or not now.
