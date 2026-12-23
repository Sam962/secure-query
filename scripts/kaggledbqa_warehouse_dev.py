"""KaggleDBQA fewshot (dev) questions as a suite on the warehouse, for tuning on Databricks.

The stand-in suites (scripts/kaggledbqa_warehouse.py) certify each schema's fewshot questions
with SQL converted to Databricks and verified. Here that SQL is the reference, and the catalog
keeps everything but its certified answers, so the planner answers every question itself. The
test questions (the stand-in) stay for one confirming run.

With --leave-one-out, each question gets its own suite, OUT_DIR/<schema>/<id>/, whose catalog
keeps the schema's other certified answers: the stand-in's setting (the owner certified other
questions) without the question's own answer.

Usage:
    python scripts/kaggledbqa_warehouse_dev.py data/h2h/kaggledbqa OUT_DIR [--leave-one-out]
    SECURE_QUERY_DATABRICKS_SCHEMA=workspace.kaggledbqa_pesticide python -m secure_query.evals.scorecard \
        --suite OUT_DIR/Pesticide/cases.json --backend databricks --repeat 3 --sq-only --out OUT.json
"""
import json
import sys
from pathlib import Path


def write(here: Path, catalog: dict, cases: list, notes: str) -> None:
    here.mkdir(parents=True, exist_ok=True)
    (here / "catalog.json").write_text(json.dumps(catalog, indent=1))
    (here / "cases.json").write_text(json.dumps({"catalog": "catalog.json", "notes": notes, "cases": cases}, indent=1))


standin, out = Path(sys.argv[1]), Path(sys.argv[2])
leave_one_out = "--leave-one-out" in sys.argv[3:]
for catalog_path in sorted(standin.glob("*/catalog.json")):
    db = catalog_path.parent.name
    catalog = json.loads(catalog_path.read_text())
    certified = catalog["certified"]
    cases = [
        {"id": f"kaggledbqa_dev_{db}_{c['id']}", "question": c["question"], "expect": "answer",
         "reference_sql": c["sql"], "tags": ["kaggledbqa", f"db:{db}"], "extra_columns_ok": True}
        for c in certified
    ]
    notes = f"KaggleDBQA fewshot (dev) {db} on the warehouse; reference = the stand-in's certified SQL"
    if leave_one_out:
        for own, case in zip(certified, cases):
            others = [c for c in certified if c["id"] != own["id"]]
            write(out / db / own["id"], {**catalog, "certified": others}, [case], f"{notes}; the other certified answers")
    else:
        write(out / db, {**catalog, "certified": []}, cases, f"{notes}; no certified answers")
    print(db, len(cases))
