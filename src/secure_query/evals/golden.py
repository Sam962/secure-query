"""Golden query→SQL cases for Chinook (run by pytest). Live accuracy: evals.run."""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from secure_query.demo.chinook import sample_catalog
from secure_query.demo.load_chinook import DUCKDB_PATH
from secure_query.engine.execute import execute_duckdb
from secure_query.kernel.errors import SqlValidationFailed
from secure_query.kernel.sql_validate import validate_sql

CHINOOK_EVAL_DIR = Path(__file__).resolve().parent / "suites" / "chinook" / "golden"


@dataclass
class CaseResult:
    case_id: str
    passed: bool
    errors: list[str] = field(default_factory=list)
    sql: str | None = None


def iter_cases(root: Path = CHINOOK_EVAL_DIR) -> list[Path]:
    return sorted(p for p in root.iterdir() if p.is_dir() and (p / "case.json").exists())


def run_golden_case(case_dir: Path) -> CaseResult:
    """query.sql → the kernel → expected.sql or the error it must give, and the first rows."""
    meta = json.loads((case_dir / "case.json").read_text())
    case_id, wrong = meta["id"], meta.get("expected_error_codes", [])
    try:
        compiled = validate_sql((case_dir / "query.sql").read_text(), sample_catalog()).compiled
    except SqlValidationFailed as exc:
        codes = {e.code for e in exc.errors}
        errors = [] if wrong and codes.issuperset(wrong) else [f"expected {wrong or 'no error'}, got {sorted(codes)}"]
        return CaseResult(case_id=case_id, passed=not errors, errors=errors)
    errors = [f"expected {wrong}, but the query passed"] if wrong else []
    expected = " ".join((case_dir / "expected.sql").read_text().split()) if not wrong else compiled.sql
    if compiled.sql != expected:
        errors.append(f"SQL mismatch:\n  expected: {expected}\n  actual:   {compiled.sql}")
    if DUCKDB_PATH.exists() and not errors:
        rows = execute_duckdb(compiled, DUCKDB_PATH).rows
        for i, expected_row in enumerate(meta.get("expected_rows_prefix", [])):
            actual = list(rows[i]) if i < len(rows) else None
            if actual is None or not _rows_close(actual, expected_row):
                errors.append(f"row {i} mismatch: expected {expected_row!r}, got {actual!r}")
    return CaseResult(case_id=case_id, passed=not errors, errors=errors, sql=compiled.sql)


def _rows_close(actual: list[Any], expected: list[Any], tol: float = 1e-6) -> bool:
    if len(actual) != len(expected):
        return False
    for a, e in zip(actual, expected, strict=True):
        if isinstance(e, float) or isinstance(a, float):
            try:
                if abs(float(a) - float(e)) > tol:
                    return False
            except (TypeError, ValueError):
                return False
        elif a != e:
            return False
    return True
