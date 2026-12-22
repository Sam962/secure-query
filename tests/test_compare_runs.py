"""scripts/compare_runs.py: per-case transitions and exact McNemar p-values."""

from __future__ import annotations

import importlib.util
import json

spec = importlib.util.spec_from_file_location("compare_runs", "scripts/compare_runs.py")
compare_runs = importlib.util.module_from_spec(spec)
spec.loader.exec_module(compare_runs)


def test_mcnemar_exact_matches_the_binomial_tail():
    assert compare_runs.mcnemar_exact(0, 0) == 1.0
    assert compare_runs.mcnemar_exact(0, 6) == 2 / 64
    assert compare_runs.mcnemar_exact(5, 5) == 1.0
    assert abs(compare_runs.mcnemar_exact(1, 9) - 2 * 11 / 1024) < 1e-12


def test_compare_counts_cases_by_id_and_reports_transitions(tmp_path, capsys):
    a = {"cases": [{"id": "c1", "verdict": "correct"}, {"id": "c2", "verdict": "abstained"},
                   {"id": "c3", "verdict": "wrong"}, {"id": "c4", "verdict": "correct"}]}
    b = {"systems": {"secure_query": {"cases": [
        {"id": "c1", "verdict": "correct"}, {"id": "c2", "verdict": "correct"},
        {"id": "c3", "verdict": "abstained"}, {"id": "c5", "verdict": "wrong"}]}}}
    (tmp_path / "a.json").write_text(json.dumps(a))
    (tmp_path / "b.json").write_text(json.dumps(b))

    result = compare_runs.compare(
        compare_runs.load_verdicts(tmp_path / "a.json"), compare_runs.load_verdicts(tmp_path / "b.json")
    )
    assert result["paired"] == 3 and result["only_in_a"] == ["c4"] and result["only_in_b"] == ["c5"]
    assert result["transitions"] == {("abstained", "correct"): 1, ("wrong", "abstained"): 1}
    assert result["tests"]["correct"] == {"only_a": 0, "only_b": 1, "p": 1.0}
    assert result["tests"]["wrong"]["only_a"] == 1 and result["tests"]["wrong"]["only_b"] == 0

    assert compare_runs.main([str(tmp_path / "a.json"), str(tmp_path / "b.json")]) == 0
    out = capsys.readouterr().out
    assert "abstained -> correct: 1" in out and "c2: abstained -> correct" in out
