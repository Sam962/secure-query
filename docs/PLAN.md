# Plan

**Updated:** 2026-12-30 · What is measured: [STATUS.md](STATUS.md)

## Goal

A trusted, traceable text-to-SQL product that companies choose over Genie: it answers questions itself,
is right at least as often, and misleads less.

| Proof | Bar |
|-------|-----|
| New FAA questions, unseen until the code is frozen, worst of 3 tries, rated by a person | Right on at least as many as Genie; misleading on fewer, p < 0.05 |
| One real company domain, 200+ questions | Real wrong-rate upper bound ≤ 2% and below Genie's; answers ≥ 70% |
| Every response | Has an Evidence Bundle that verifies |

A 2% upper bound allows 0 wrong in 200 questions, 1 in 300, 2 in 400.

## Next, in order

- [ ] **1. Fewer refusals without more wrong answers.** The two readings differ, or the checker refuses
  a right query. Work on the 123 FAA questions already seen and on Spider dev.
- [ ] **2. Ties inside a nested query.** Notice them, so the same question cannot get two answers.
- [ ] **3. Three live tries** with the default models. Needs OpenAI credits (Sam).
- [ ] **4. Databricks end to end** with today's code. Needs a warehouse that starts (Sam).
- [ ] **5. Freeze, then the proof:** about 50 new FAA questions written by Sam, asked of both products.
- [ ] **6. A real company domain:** a named owner ([OWNERSHIP.md](OWNERSHIP.md)), an approved catalog
  ([CATALOG_REVIEW.md](CATALOG_REVIEW.md)), 200+ frozen questions.

Before any deployment: set `SECURE_QUERY_METRICS_TOKEN`, build the Docker image once, and try OIDC with a
real provider.

## Decisions locked (do not reopen without Sam)

- **Our own product.** Not a checker around Genie or other AIs, and no new product branch.
- **Proof** is real FAA data with a person rating. Benchmarks and model ratings are lab checks.
- **"Answer with a stated assumption" stays off.** So does showing both readings to pick from
  (`SECURE_QUERY_OFFER_READINGS`), until a person has tried picking.
- **Validated SQL is the only path** ([ADR 005](adr/005-allowlist-sql-validator.md)). The allowlist
  validator is the safety story; keyword guards never are.
- **Databricks and Unity Catalog first.** Postgres and SharePoint lists come in through Databricks
  ([FEDERATION.md](FEDERATION.md)). No document Q&A.
- **Models:** `gpt-6-luna` writes, `gpt-6.1-terra` checks at temperature 0.

## Tried and not shipped (do not retry without a new reason)

| Idea | Why not |
|------|---------|
| A third model when two readings differ | More right answers, but wrong ones rose 77 → 102 on Spider dev |
| `gpt-6.1-terra` as the first writer | No gain |
| Reasoning `medium` on the first writer | FAA right 93, but wrong rose 46 → 61 on 537 Spider questions |
| Showing the model the approved answers' SQL | Won on dev; real errors 17 → 23 on the test against Genie |
| Answering the closest question | Refusals did not fall |
| Refusing on low table confidence | Would refuse 32% of answerable questions; off by default |
| A prompt rule to count distinct things | More refusals |

## Waiting for Sam's decision

- Masking and sensitivity levels, instead of only "high PII or not". Needs a customer's classification.
- Follow-up questions in a conversation, and user feedback into the dev questions.
- An answer that says in plain words what it computed.
- What to do with an answer larger than the row cap: cut it (today, and it says so), refuse, or page it.
- Showing what a count counted, when a join could mean rows or things.
- Finding personal data from column values. Today it uses tags and column names.

## Rules for working here

- Never tune on holdout questions, Spider test, or any new FAA question before the freeze. The 82 retail
  questions are seen, so they are not a fresh test either.
- No dataset names or business words in code; they belong in the catalog.
- A model's rating is never called "human". A wrong-rate is quoted only after someone has rated it.
- No model repairs a warehouse error.
- A rewrite of the model's SQL keeps its meaning: add the shape to `tests/test_meaning.py`. After a change
  to `kernel/grain.py`, run `python -m tests.random_queries`.
- Check a change through the API with a live model as well as the eval harness.
- After a change to what an answer shows, check the grader's tie and extra-column rules on a full run.
- Commit, push and open pull requests only when Sam says so. Never force-push.
- Claude is never shown as a contributor: no co-author line, no "Generated with" line, not as author or
  committer, in commits or pull requests. `.claude/settings.json` turns the lines off and
  `.claude/hooks/guard.sh` blocks them.
- One working copy per agent: `scripts/agent_worktree.sh <name>`, and run there with `PYTHONPATH=src`.
- Keep the project outside `~/Desktop` and `~/Documents`: iCloud hides files inside `.venv`.

Check before calling anything done:

```bash
source .venv/bin/activate && export PYTHONPATH=src
ruff check . && mypy && pytest -q
python -c "import secure_query, sys; assert 'fastapi' not in sys.modules"
python -m secure_query.evals.run --split holdout --provider mock
```

Numbers such as "PLAN 17.2" or "P25" in code comments point to the full plan of phases 0 to 19:
`git show evidence-2026-12:docs/PLAN.md`.
