"""scripts/cost_profile.py counts ask()'s statements by kind and leaves the service as it found it."""

from __future__ import annotations

import importlib.util
import json

from secure_query.api import service

spec = importlib.util.spec_from_file_location("cost_profile", "scripts/cost_profile.py")
cost_profile = importlib.util.module_from_spec(spec)
spec.loader.exec_module(cost_profile)


def test_profile_counts_statements_and_compares_with_a_baseline(tmp_path, monkeypatch, capsys):
    monkeypatch.setenv("SECURE_QUERY_AUDIT_PATH", str(tmp_path / "audit.jsonl"))
    monkeypatch.setenv("SECURE_QUERY_TRACE_PATH", str(tmp_path / "trace.jsonl"))
    execute, finish = service.execute_compiled_query, service._finish
    out = tmp_path / "before.json"

    assert cost_profile.main(["--split", "dev", "--limit", "6", "--out", str(out)]) == 0
    rows = json.loads(out.read_text())
    assert len(rows) == 6 and all(r["model_calls"] >= 2 for r in rows)  # two readings each
    answered = [r for r in rows if r["status"] == "ok"]
    assert answered and all(r["statements"]["gate"] >= 1 for r in answered)
    assert (service.execute_compiled_query, service._finish) == (execute, finish)  # restored

    assert cost_profile.main(["--split", "dev", "--limit", "6", "--baseline", str(out)]) == 0
    assert "same outcome 6/6" in capsys.readouterr().out
