"""KaggleDBQA fewshot (dev) questions as a suite on the warehouse, for tuning on Databricks.

The stand-in suites (scripts/kaggledbqa_warehouse.py) certify each schema's fewshot questions
with SQL converted to Databricks and verified. Here that SQL is the reference, and the catalog
keeps everything but its certified answers, so the planner answers every question itself. The
test questions (the stand-in) stay for one confirming run.

Usage:
    python scripts/kaggledbqa_warehouse_dev.py data/h2h/kaggledbqa OUT_DIR
    SECURE_QUERY_DATABRICKS_SCHEMA=workspace.kaggledbqa_pesticide python -m secure_query.evals.scorecard \
        --suite OUT_DIR/Pesticide/cases.json --backend databricks --repeat 3 --sq-only --out OUT.json
"""
import json
import sys
from pathlib import Path

standin, out = Path(sys.argv[1]), Path(sys.argv[2])
for catalog_path in sorted(standin.glob("*/catalog.json")):
    db = catalog_path.parent.name
    catalog = json.loads(catalog_path.read_text())
    certified, catalog["certified"] = catalog["certified"], []
    cases = [
        {"id": f"kaggledbqa_dev_{db}_{c['id']}", "question": c["question"], "expect": "answer",
         "reference_sql": c["sql"], "tags": ["kaggledbqa", f"db:{db}"], "extra_columns_ok": True}
        for c in certified
    ]
    (out / db).mkdir(parents=True, exist_ok=True)
    (out / db / "catalog.json").write_text(json.dumps(catalog, indent=1))
    notes = f"KaggleDBQA fewshot (dev) {db} on the warehouse; reference = the stand-in's certified SQL; no certified answers"
    (out / db / "cases.json").write_text(json.dumps({"catalog": "catalog.json", "notes": notes, "cases": cases}, indent=1))
    print(db, len(cases))
