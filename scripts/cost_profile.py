"""What one question costs through ask(): model calls, prompt size, warehouse statements, time.

The model is replaced by replies known in advance, so the warehouse work measured is the
product's own and no model is called: each case's reference SQL, or with --recorded the SQL
a past run executed for it (a case it has no SQL for replays as the model declining). Both
readings get the same reply, the common case for an answered question, so the gate passes
and the rest of ask() runs as in production. Statements are counted by kind: value lookups,
gate runs (each reading's query) and the final run in _finish.

    python scripts/cost_profile.py --split dev --out before.json            # Chinook, DuckDB
    python scripts/cost_profile.py --suite spider-dev --recorded LOG.json   # what a run wrote
    python scripts/cost_profile.py --h2h data/h2h/kaggledbqa/Pesticide --recorded \\
        data/h2h/kaggledbqa/Pesticide/h2h.json --backend databricks \\
        --schema workspace.kaggledbqa_pesticide                             # stand-in warehouse
    python scripts/cost_profile.py ... --out after.json --baseline before.json

--baseline checks that every case has the same outcome (status, result fingerprint) as an
earlier --out file and prints how the statement count changed; it exits 1 if any differs. A
capped answer without a total order is a different sample of rows on every run, so two such
runs that differ only in their rows are counted apart, not as a change.
"""

from __future__ import annotations

import argparse
import json
import os
import statistics
import sys
import tempfile
import threading
import time
from collections import Counter
from pathlib import Path
from typing import Any

from secure_query.api import service
from secure_query.auth import Principal
from secure_query.engine.runtime import RuntimeConfig

_STATE = threading.local()
KINDS = ("lookup", "gate", "final")


class Replies:
    """Both readings answer with the reply set for the current case; counts what the model was sent."""

    provider = "replies"
    temperature = 0.0

    def __init__(self) -> None:
        self.reply = ""
        self.calls = 0
        self.prompt_chars: list[int] = []
        self._lock = threading.Lock()

    def complete(self, messages: list[dict[str, str]]) -> str:
        with self._lock:
            self.calls += 1
            self.prompt_chars.append(sum(len(m["content"]) for m in messages))
        return self.reply

    def check_twin(self) -> Replies:
        return self


def _items(args: argparse.Namespace) -> list[tuple[Any, Any, Path]]:
    """(case, catalog, database) triples, as evals.run builds them."""
    from secure_query.evals.run import _load_domain_suite

    if args.h2h:
        catalog, db_path, cases = _load_domain_suite(str(Path(args.h2h) / "cases.json"))
        return [(c, catalog, db_path) for c in cases]
    if args.suite and args.suite.startswith("spider-"):
        from secure_query.evals.spider import load_spider

        return load_spider(args.suite.removeprefix("spider-"))
    if args.suite and args.suite.startswith("kaggledbqa-"):
        from secure_query.evals.kaggledbqa import load_kaggledbqa

        split, _, docs = args.suite.removeprefix("kaggledbqa-").partition("-")
        return load_kaggledbqa(split, docs=docs == "docs")
    if args.suite:
        catalog, db_path, cases = _load_domain_suite(args.suite)
        return [(c, catalog, db_path) for c in cases]
    from secure_query.demo.chinook import sample_catalog
    from secure_query.demo.load_chinook import DUCKDB_PATH
    from secure_query.evals.suite_loader import load_suite

    return [(c, sample_catalog(), DUCKDB_PATH) for c in load_suite(split=args.split)]


def _recorded(path: str | None) -> dict[str, str]:
    """Case id -> the model reply that reproduces what a past run executed."""
    if not path:
        return {}
    report = json.loads(Path(path).read_text(encoding="utf-8"))
    cases = report["cases"] if "cases" in report else report["systems"]["secure_query"]["cases"]
    out = {}
    for c in cases:
        sql = c.get("sql") or c.get("blocked_sql")
        out[c["id"]] = json.dumps({"sql": sql} if sql else {"cannot_answer": True, "reason": "recorded refusal"})
    return out


def _instrument() -> tuple[list[tuple[str, float, bool]], Any]:
    """Record every statement ask() runs (kind, seconds, capped); returns the list and an undo."""
    calls: list[tuple[str, float, bool]] = []
    execute, finish = service.execute_compiled_query, service._finish

    def counted(compiled, config, **kwargs):  # noqa: ANN001, ANN202
        if getattr(_STATE, "finishing", False):
            kind = "final"
        elif kwargs.get("options") is service._PROBE_OPTIONS:
            kind = "lookup"
        else:
            kind = "gate"
        start, capped = time.perf_counter(), False
        try:
            result = execute(compiled, config, **kwargs)
            capped = bool(getattr(result, "truncated", False))
            return result
        finally:
            calls.append((kind, time.perf_counter() - start, capped))

    def finishing(*args, **kwargs):  # noqa: ANN002, ANN003, ANN202
        _STATE.finishing = True
        try:
            return finish(*args, **kwargs)
        finally:
            _STATE.finishing = False

    def restore() -> None:
        service.execute_compiled_query, service._finish = execute, finish

    service.execute_compiled_query, service._finish = counted, finishing
    return calls, restore


def _run(items: list, recorded: dict[str, str], backend: str) -> tuple[list[dict], Replies]:
    client, (calls, restore) = Replies(), _instrument()
    rows = []
    try:
        for case, catalog, db_path in items:
            reply = recorded.get(case.case_id)
            if reply is None:
                reply = json.dumps({"sql": case.reference_sql} if case.reference_sql else {"cannot_answer": True, "reason": "-"})
            client.reply, calls_before, prompts_before = reply, client.calls, len(client.prompt_chars)
            calls.clear()
            config = RuntimeConfig(
                backend=backend, catalog=catalog, audit_path=Path(os.environ["SECURE_QUERY_AUDIT_PATH"]),
                duckdb_path=db_path,
            )
            start = time.perf_counter()
            outcome = service.ask(
                case.question, principal=Principal(principal_id="cost-profile", tenant_id=catalog.tenant_id),
                config=config, catalog=catalog, client=client,
            )
            kinds = Counter(kind for kind, _, _ in calls)
            rows.append({
                "id": case.case_id,
                "status": outcome.status,
                "code": outcome.clarify_code,
                "fingerprint": outcome.audit.get("result_fingerprint"),
                "model_calls": client.calls - calls_before,
                "prompt_chars": sum(client.prompt_chars[prompts_before:]),
                "statements": {k: kinds[k] for k in KINDS},
                # A capped answer without a total order is a different sample on every run.
                "capped": any(capped for kind, _, capped in calls if kind != "lookup"),
                "warehouse_seconds": round(sum(s for _, s, _ in calls), 4),
                "seconds": round(time.perf_counter() - start, 4),
            })
    finally:
        restore()
    return rows, client


def _spread(values: list[float]) -> str:
    if not values:
        return "-"
    ordered = sorted(values)
    p90 = ordered[min(len(ordered) - 1, int(0.9 * len(ordered)))]
    return f"mean {statistics.fmean(ordered):.2f}  p50 {statistics.median(ordered):.2f}  p90 {p90:.2f}"


def _report(rows: list[dict], client: Replies, backend: str) -> None:
    answered = sum(r["status"] == "ok" for r in rows)
    print(f"{len(rows)} questions on {backend}: {answered} answered, {len(rows) - answered} refused")
    print(f"model calls / question    {_spread([r['model_calls'] for r in rows])}")
    print(f"prompt chars / call       {_spread(client.prompt_chars)}  (about 4 characters a token)")
    print(f"statements / question     {_spread([sum(r['statements'].values()) for r in rows])}")
    for kind in KINDS:
        print(f"  {kind:7}                 {_spread([r['statements'][kind] for r in rows])}")
    print(f"warehouse s / question    {_spread([r['warehouse_seconds'] for r in rows])}")
    print(f"seconds / question        {_spread([r['seconds'] for r in rows])}  (model time not included)")


def _compare(rows: list[dict], baseline: str) -> int:
    before = {r["id"]: r for r in json.loads(Path(baseline).read_text(encoding="utf-8"))}
    paired = [r for r in rows if r["id"] in before]
    outcome = lambda r: (r["status"], r["fingerprint"])  # noqa: E731
    differ = [r for r in paired if outcome(r) != outcome(before[r["id"]])]
    sampled = [r for r in differ if r["status"] == before[r["id"]]["status"] and r["capped"] and before[r["id"]]["capped"]]
    changed = [r for r in differ if r not in sampled]
    was = sum(sum(before[r["id"]]["statements"].values()) for r in paired)
    now = sum(sum(r["statements"].values()) for r in paired)
    by_kind = ", ".join(
        f"{k} {sum(before[r['id']]['statements'][k] for r in paired)} -> {sum(r['statements'][k] for r in paired)}"
        for k in KINDS
    )
    print(f"vs baseline: same outcome {len(paired) - len(differ)}/{len(paired)}"
          + (f", {len(sampled)} more differ only in which capped rows came back" if sampled else "")
          + f"; statements {was} -> {now} ({(now - was) / max(was, 1):+.0%}; {by_kind})")
    for r in changed:
        print(f"  changed: {r['id']} {outcome(before[r['id']])} -> {outcome(r)}")
    return 1 if changed else 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("--split", choices=("dev", "holdout", "all"), default="dev", help="Chinook split")
    parser.add_argument("--suite", default=None, help="a suite evals.run accepts (spider-*, kaggledbqa-*, a path)")
    parser.add_argument("--h2h", default=None, help="a head-to-head folder with cases.json, catalog.json, h2h.json")
    parser.add_argument("--recorded", default=None, help="evals.run or scorecard JSON whose SQL to replay")
    parser.add_argument("--backend", choices=("duckdb", "databricks"), default="duckdb")
    parser.add_argument("--schema", default=None, help="Databricks catalog.schema (SECURE_QUERY_DATABRICKS_SCHEMA)")
    parser.add_argument("--limit", type=int, default=None)
    parser.add_argument("--out", default=None, help="per-case JSON")
    parser.add_argument("--baseline", default=None, help="an earlier --out file to compare outcomes with")
    args = parser.parse_args(argv)

    scratch = Path(tempfile.mkdtemp(prefix="cost-profile-"))
    os.environ.setdefault("SECURE_QUERY_AUDIT_PATH", str(scratch / "audit.jsonl"))
    os.environ.setdefault("SECURE_QUERY_TRACE_PATH", str(scratch / "trace.jsonl"))
    items = _items(args)
    if args.backend == "databricks":
        os.environ.setdefault("SECURE_QUERY_DATABRICKS_AUTH", "shared")  # the env token runs every query
        if args.schema:
            os.environ["SECURE_QUERY_DATABRICKS_SCHEMA"] = args.schema
        items = [(c, cat.model_copy(update={"sql_dialect": "databricks"}), db) for c, cat, db in items]
    recorded = _recorded(args.recorded)
    if recorded:  # only what the run recorded: the rest would replay reference SQL instead
        items = [it for it in items if it[0].case_id in recorded]
    items = items[: args.limit] if args.limit else items

    rows, client = _run(items, recorded, args.backend)
    _report(rows, client, args.backend)
    if args.out:
        Path(args.out).write_text(json.dumps(rows, indent=1, default=str) + "\n", encoding="utf-8")
    return _compare(rows, args.baseline) if args.baseline else 0


if __name__ == "__main__":
    sys.exit(main())
