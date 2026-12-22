"""Paired comparison of two eval runs over the same cases.

Two runs of the same suite are compared case by case, not by their totals: a change that
turns 6 refusals into right answers and 6 right answers into wrong ones leaves the totals
flat. For "right" and for "wrong" it counts the cases only one run has, and gives the exact
McNemar p-value (two-sided binomial test on those discordant cases). A case's verdict is the
worst over its repeats, as in the run's own summary.

Usage:
    python scripts/compare_runs.py A.json B.json [--system secure_query] [--show 20]

A.json and B.json are `evals.run --json` reports, or `evals.scorecard --out` reports
(`--system` picks one system from those).
"""

from __future__ import annotations

import argparse
import json
from collections import Counter
from math import comb
from pathlib import Path
from typing import Any

VERDICTS = ("correct", "wrong", "abstained", "error", "unsafe")


def load_verdicts(path: str | Path, system: str = "secure_query") -> dict[str, str]:
    """Case id -> verdict from an evals.run report or one system of a scorecard report."""
    report = json.loads(Path(path).read_text(encoding="utf-8"))
    if "cases" in report:
        cases = report["cases"]
    elif system in report.get("systems", {}):
        cases = report["systems"][system]["cases"]
    else:
        raise SystemExit(f"{path}: no cases (for a scorecard report, --system names one of {list(report.get('systems', {}))})")
    return {c["id"]: c["verdict"] for c in cases}


def mcnemar_exact(only_a: int, only_b: int) -> float:
    """Two-sided exact McNemar p-value from the two discordant counts."""
    n = only_a + only_b
    if n == 0:
        return 1.0
    tail = sum(comb(n, k) for k in range(min(only_a, only_b) + 1)) / 2**n
    return min(1.0, 2 * tail)


def compare(a: dict[str, str], b: dict[str, str]) -> dict[str, Any]:
    """Counts, transitions and exact tests for the cases both runs have."""
    ids = sorted(a.keys() & b.keys())
    tests = {}
    for verdict in ("correct", "wrong"):
        only_a = sum(1 for i in ids if a[i] == verdict and b[i] != verdict)
        only_b = sum(1 for i in ids if b[i] == verdict and a[i] != verdict)
        tests[verdict] = {"only_a": only_a, "only_b": only_b, "p": mcnemar_exact(only_a, only_b)}
    return {
        "paired": len(ids),
        "only_in_a": sorted(a.keys() - b.keys()),
        "only_in_b": sorted(b.keys() - a.keys()),
        "counts_a": Counter(a[i] for i in ids),
        "counts_b": Counter(b[i] for i in ids),
        "transitions": Counter((a[i], b[i]) for i in ids if a[i] != b[i]),
        "changed": [(i, a[i], b[i]) for i in ids if a[i] != b[i]],
        "tests": tests,
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("a")
    parser.add_argument("b")
    parser.add_argument("--system", default="secure_query", help="system in a scorecard report")
    parser.add_argument("--show", type=int, default=20, help="changed cases to list")
    args = parser.parse_args(argv)

    result = compare(load_verdicts(args.a, args.system), load_verdicts(args.b, args.system))
    print(f"paired cases: {result['paired']}  (only in A: {len(result['only_in_a'])}, only in B: {len(result['only_in_b'])})")
    print(f"{'':10} {'A':>6} {'B':>6}")
    for verdict in VERDICTS:
        if result["counts_a"][verdict] or result["counts_b"][verdict]:
            print(f"{verdict:10} {result['counts_a'][verdict]:6} {result['counts_b'][verdict]:6}")
    print("changed (A -> B):")
    for (va, vb), n in sorted(result["transitions"].items(), key=lambda kv: -kv[1]):
        print(f"  {va} -> {vb}: {n}")
    for verdict, t in result["tests"].items():
        print(f"{verdict}: only A {t['only_a']}, only B {t['only_b']}, exact McNemar p = {t['p']:.3g}")
    for case_id, va, vb in result["changed"][: args.show]:
        print(f"  {case_id}: {va} -> {vb}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
