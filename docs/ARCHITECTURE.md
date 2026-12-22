# Architecture

The core install depends only on `pydantic` and `sqlglot`; DuckDB, FastAPI, the
LLM client and warehouse drivers are optional extras. `import secure_query`
loads the ask pipeline (`api.service`) but not FastAPI — import
`secure_query.api.http` for the app. For the demo, follow the root
[README](../README.md).

## Flow

```
question → SQL JSON (LLM, twice) → allowlist validate(catalog) → regenerate AST → run each reading once, compare → trace/audit + signed evidence
```

Default path (ADR 005): the LLM emits SQL; `kernel.sql_validate` parses it,
allowlists every expression against the approved catalog, and regenerates the
SQL that runs. It is the only question path: the LogicalPlan question planner
was removed on 2026-11-22, and the LogicalPlan IR stays in the kernel for
catalog metric definitions, which reach the model as formulas.

The model is step 3. Its text never runs. A dashed arrow is a refusal, and no
warehouse query is returned.

```mermaid
flowchart TD
  question[1 Question]
  identity[2 Identity and catalog slice]
  model[3 Model twice in parallel]
  kernel[4 Kernel allowlist and regenerate]
  gate[5 Gate compares the two answers]
  sign[6 Signed review 15 min]
  execute[7 Answer is the gate run of reading 1]
  evidence[8 Evidence]
  refuse[Refusal]

  question --> identity --> model --> kernel --> gate --> sign --> execute --> evidence
  question -. looks like SQL .-> refuse
  identity -. caller not allowed .-> refuse
  model -. cannot_answer .-> refuse
  kernel -. not in the catalog .-> refuse
  gate -. readings disagree .-> refuse
```

One repair: if the kernel rejects the SQL, the planner sends that reason back
once. A second failure is a refusal. `/ask/review` shows the signed SQL
(status `confirm`). Execute does not call the model again.

Each distinct query runs once per question: the readings share their value
lookups and, when they write the same SQL, its run. On `/ask` the answer is the
run the gate checked, not a second execution; `/ask/execute` runs the reviewed
SQL.

## System design

Imports point inward. The kernel imports none of the layers above it and never
calls a model. The planner is the only layer that does.

```mermaid
flowchart TB
  api[api: ask, review, execute]
  auth[auth: principal and catalog slice]
  planner[planner: the only model caller]
  kernel[kernel: catalog, allowlist, evidence]
  engine[engine: DuckDB, Postgres, or Databricks]

  api --> auth
  api --> planner
  api --> engine
  planner --> auth
  planner --> kernel
  engine --> kernel
  auth --> kernel
```

## Layers

| Package | Role | May import |
|---------|------|------------|
| `kernel/` | Catalog, SQL allowlist validator, LogicalPlan IR, joins, metrics, AST compile, explain, trace, evidence | — |
| `planner/` | LLM clients, validated-SQL planner, value grounding, the two-readings gate | `kernel`, `auth` |
| `engine/` | Execute backends, domain catalogs, runtime wiring, catalog draft | `kernel`, `planner`, `auth`, `demo` |
| `auth/` | Server-side principal and per-principal catalog slice | `kernel` |
| `api/` | FastAPI app, ask pipeline, templated answers, static UI | everything above |
| `evals/` | Execution-accuracy harness, Genie scorecard, golden cases, `suites/` data | everything above |
| `demo/` | Chinook / Northwind catalogs, pinned loaders, CLI | everything above |

`kernel` is the trust boundary: it never sees an LLM. Model SQL reaches the
warehouse only after allowlist validation and regeneration inside the kernel.

## Quick start

```bash
pip install -e ".[dev,planner,api]"
python -m secure_query.demo.load_chinook
ollama pull qwen2.5:7b
python -m secure_query.demo.ask --provider ollama "revenue by country"
pytest -q
```

```python
from secure_query import ask
from secure_query.auth import Principal
from secure_query.engine.runtime import runtime_config
from secure_query.demo.chinook import sample_catalog
from secure_query.planner import MockLLMClient

outcome = ask(
    "revenue by country",
    principal=Principal(principal_id="demo-user", tenant_id="chinook"),
    config=runtime_config(),
    catalog=sample_catalog(),
    client=MockLLMClient(),
    review_only=True,
)
print(outcome.explanation, outcome.sql)
```

Default compile dialect is DuckDB. Postgres/Databricks set `sql_dialect` from the execute backend.

This package does not depend on other internal apps. Decisions: `docs/adr/`. Status: `docs/STATUS.md`.
