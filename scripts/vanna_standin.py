"""PLAN 14.3: the open-source Vanna on the stand-in, beside Secure Query and Genie.

Vanna 2.0.2's text-to-SQL (`vanna.legacy`: a Chroma store of DDL, documentation and
question/SQL pairs, then `generate_sql`) gets what each Genie space got
(`scripts/kaggledbqa_warehouse.py`):
  - each approved table as DDL, with the warehouse's column types and the owners' table and
    column descriptions as comments;
  - as documentation: the overview, the joins, and the stored values of the columns that list
    them (Genie matches those values);
  - the certified question/SQL pairs.
Its model is gpt-6-luna with reasoning off and temperature 0, as Secure Query's first reading,
so only the method differs (Vanna's own default temperature is 0.7). Vanna's other settings
are its defaults: the top 10 of each kind of training item, no data shown to the model.

Three steps; Vanna runs in its own environment and never sees the warehouse:
  prepare   this project's venv, the warehouse: writes OUT/material.json, what Vanna is given.
  generate  Vanna's venv, OPENAI_API_KEY: writes OUT/replies.jsonl, each question's SQL x3.
  grade     this project's venv, the warehouse: runs each SQL that is one read-only query and
            grades its rows with the matcher Genie is graded by; writes OUT/vanna-<db>.json.

Usage:
    uv venv data/vanna/.venv --python 3.11
    uv pip install --python data/vanna/.venv/bin/python "vanna[chromadb,openai]==2.0.2" "tokenizers<1"
    (Chroma 1.5.9's default embedding calls a method tokenizers 1.0 removed.)
    .venv/bin/python scripts/vanna_standin.py prepare data/vanna/runs
    data/vanna/.venv/bin/python scripts/vanna_standin.py generate data/vanna/runs
    .venv/bin/python scripts/vanna_standin.py grade data/vanna/runs

prepare and grade need SECURE_QUERY_SMOKE_WAREHOUSE_TOKEN; the schemas are
<catalog>.kaggledbqa_<db> (catalog from SECURE_QUERY_DATABRICKS_SCHEMA, default workspace).
"""

from __future__ import annotations

import json
import os
import shutil
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SUITES = ROOT / "data/h2h/kaggledbqa"
DBS = ("GeoNuclearData", "GreaterManchesterCrime", "Pesticide", "StudentMathScore",
       "TheHistoryofBaseball", "USWildFires", "WhatCDHipHop", "WorldSoccerDataBase")
MODEL = "gpt-6-luna"
REPEAT = 3


def _schema(db: str) -> str:
    catalog = (os.environ.get("SECURE_QUERY_DATABRICKS_SCHEMA") or "workspace.").split(".")[0]
    return f"{catalog}.kaggledbqa_{db.lower()}"


def _runner(db: str):
    os.environ["SECURE_QUERY_DATABRICKS_SCHEMA"] = _schema(db)
    from secure_query.evals.scorecard import databricks_runner

    return databricks_runner(f"kaggledbqa_{db}")


def prepare(out: Path) -> None:
    """What Vanna is given, per schema: DDL, documentation, question/SQL pairs, the questions."""
    material = {}
    for db in DBS:
        catalog = json.loads((SUITES / db / "catalog.json").read_text())
        cases = json.loads((SUITES / db / "cases.json").read_text())["cases"]
        schema = _schema(db)
        types = {
            (t.lower(), c.lower()): kind
            for t, c, kind in _runner(db)(
                f"SELECT table_name, column_name, data_type FROM {schema.split('.')[0]}.information_schema.columns "
                f"WHERE table_schema = '{schema.split('.')[1]}'"
            )
        }

        def comment(text: str) -> str:
            return " COMMENT '" + text.replace("'", "''") + "'" if text else ""

        ddl = []
        for t in catalog["tables"]:
            columns = ",\n".join(
                f"  `{c['name']}` {({'LONG': 'BIGINT'}).get(types[(t['name'].lower(), c['name'].lower())], types[(t['name'].lower(), c['name'].lower())])}"
                + comment(c.get("description") or "")
                for c in t["columns"]
            )
            ddl.append(f"CREATE TABLE `{t['name']}` (\n{columns}\n){comment(t.get('description') or '')}")
        documentation = list(catalog.get("instructions") or [])
        documentation += [
            f"{j['left_table']}.{j['left_column']} joins {j['right_table']}.{j['right_column']}."
            for j in catalog.get("join_keys") or []
        ]
        documentation += [
            f"{t['name']}.{c['name']} stores these values: " + ", ".join(repr(v) for v in c["values"]) + "."
            for t in catalog["tables"] for c in t["columns"] if c.get("values")
        ]
        material[db] = {
            "ddl": ddl,
            "documentation": documentation,
            "question_sql": [{"question": c["question"], "sql": c["sql"]} for c in catalog.get("certified") or []],
            "cases": [{"id": c["id"], "question": c["question"]} for c in cases],
        }
        print(f"{db}: {len(ddl)} tables, {len(documentation)} documentation items, "
              f"{len(material[db]['question_sql'])} question/SQL pairs, {len(cases)} questions")
    out.mkdir(parents=True, exist_ok=True)
    (out / "material.json").write_text(json.dumps(material, indent=1, ensure_ascii=False))


def generate(out: Path) -> None:
    """Each question's SQL from Vanna, REPEAT times; resumes where replies.jsonl stops."""
    from openai import OpenAI
    from vanna.legacy.chromadb import ChromaDB_VectorStore
    from vanna.legacy.openai import OpenAI_Chat

    class ReasoningOff:
        """OpenAI's client, called with reasoning off as Secure Query calls the model."""

        def __init__(self, client: OpenAI) -> None:
            self.chat = self
            self.completions = self
            self._client = client

        def create(self, **kwargs):
            return self._client.chat.completions.create(reasoning_effort="none", **kwargs)

    class StandInVanna(ChromaDB_VectorStore, OpenAI_Chat):
        def __init__(self, config: dict) -> None:
            ChromaDB_VectorStore.__init__(self, config=config)
            OpenAI_Chat.__init__(self, client=ReasoningOff(OpenAI()), config=config)
            self.last_reply: str | None = None

        def submit_prompt(self, prompt, **kwargs) -> str:
            self.last_reply = OpenAI_Chat.submit_prompt(self, prompt, **kwargs)
            return self.last_reply

        def log(self, message: str, title: str = "Info") -> None:  # the prompts stay out of the log
            pass

    material = json.loads((out / "material.json").read_text())
    replies = out / "replies.jsonl"
    done = {(r["db"], r["id"], r["repeat"]) for r in map(json.loads, replies.read_text().splitlines())} if replies.exists() else set()
    for db in DBS:
        m = material[db]
        if all((db, c["id"], k) in done for c in m["cases"] for k in range(REPEAT)):
            continue
        store = out / "chroma" / db
        shutil.rmtree(store, ignore_errors=True)
        vn = StandInVanna({"model": MODEL, "temperature": 0, "dialect": "Databricks SQL", "path": str(store)})
        for ddl in m["ddl"]:
            vn.train(ddl=ddl)
        for doc in m["documentation"]:
            vn.train(documentation=doc)
        for pair in m["question_sql"]:
            vn.train(question=pair["question"], sql=pair["sql"])
        with replies.open("a") as fh:
            for c in m["cases"]:
                for k in range(REPEAT):
                    if (db, c["id"], k) in done:
                        continue
                    vn.last_reply = None
                    sql = vn.generate_sql(c["question"])
                    fh.write(json.dumps({"db": db, "id": c["id"], "repeat": k, "sql": sql, "reply": vn.last_reply}) + "\n")
                    fh.flush()
        print(f"{db}: {len(m['cases'])} questions x{REPEAT}")


def _read_only_query(text: str | None) -> str | None:
    """Vanna's SQL when it is one read-only query; None for prose or any other statement."""
    import sqlglot
    from sqlglot import exp

    if not text or not text.strip():
        return None
    try:
        trees = [t for t in sqlglot.parse(text, read="databricks") if t is not None]
    except sqlglot.errors.SqlglotError:
        return None
    writes = (exp.Insert, exp.Update, exp.Delete, exp.Merge, exp.Create, exp.Drop, exp.Alter, exp.Command)
    if len(trees) != 1 or not isinstance(trees[0], exp.Query) or trees[0].find(*writes):
        return None
    return text.strip().rstrip(";").strip()


def grade(out: Path) -> None:
    """Run and grade Vanna's SQL; writes OUT/vanna-<db>.json in the shape `evals.run --json` writes."""
    from secure_query.evals.accuracy import ABSTAINED, ERROR, Attempt, LiveCaseResult, _reference_rows
    from secure_query.evals.genie import GenieAnswer
    from secure_query.evals.run import _load_domain_suite
    from secure_query.evals.scorecard import export_cases, grade_genie_answer

    replies = {(r["db"], r["id"], r["repeat"]): r for r in map(json.loads, (out / "replies.jsonl").read_text().splitlines())}
    for db in DBS:
        run_sql = _runner(db)
        catalog, db_path, cases = _load_domain_suite(str(SUITES / db / "cases.json"))
        results = []
        for case in cases:
            reference = _reference_rows(case, db_path, run_sql)
            attempts = []
            for k in range(REPEAT):
                query = _read_only_query(replies[(db, case.case_id, k)]["sql"])
                if query is None:
                    attempts.append(Attempt(ABSTAINED, "Vanna wrote no query", refusal_code="no_query"))
                    continue
                try:
                    rows = [tuple(r) for r in run_sql(query)]
                except Exception as exc:  # noqa: BLE001 — the warehouse refused Vanna's query
                    attempts.append(Attempt(ERROR, f"warehouse error: {str(exc)[:200]}"))
                    continue
                answer = GenieAnswer(question=case.question, status="completed", text=None, sql=query, columns=[],
                                     rows=rows, conversation_id=None, message_id=None, raw={})
                attempts.append(grade_genie_answer(case, answer, reference_rows=reference, db_path=db_path, run_sql=run_sql))
            results.append(LiveCaseResult(case=case, attempts=attempts))
        exported = export_cases(results, db_path=db_path, run_sql=run_sql)
        (out / f"vanna-{db}.json").write_text(json.dumps(
            {"db": db, "vanna": "2.0.2 vanna.legacy", "model": MODEL, "systems": {"vanna": {"cases": exported}}},
            indent=1, ensure_ascii=False, default=str))
        verdicts = [c["verdict"] for c in exported]
        print(db, {v: verdicts.count(v) for v in sorted(set(verdicts))})


if __name__ == "__main__":
    step, out = sys.argv[1], Path(sys.argv[2])
    {"prepare": prepare, "generate": generate, "grade": grade}[step](out)
