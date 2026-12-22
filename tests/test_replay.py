"""Recorded model replies replay in order, keyed on the request; offline never calls the model."""

from __future__ import annotations

import json

import pytest

from secure_query.evals import run as eval_run
from secure_query.evals.replay import ReplayStore
from secure_query.planner.llm import MockLLMClient, PlannerError

MESSAGES = [{"role": "user", "content": "Question:\nhow many?"}]


class _Sampler(MockLLMClient):
    """A scripted client with a temperature, as a real client has."""

    def __init__(self, responses, temperature=0.0):
        super().__init__(responses)
        self.temperature = temperature


def test_replies_replay_in_recorded_order_and_offline_never_calls(tmp_path):
    path = tmp_path / "replies.jsonl"
    live = ReplayStore(path).wrap(_Sampler(['{"sql": "SELECT 1"}', '{"sql": "SELECT 2"}']))
    assert [live.complete(MESSAGES), live.complete(MESSAGES)] == ['{"sql": "SELECT 1"}', '{"sql": "SELECT 2"}']
    assert len(path.read_text().splitlines()) == 2

    store = ReplayStore(path, offline=True)
    inner = _Sampler([])
    replayed = store.wrap(inner)
    assert replayed.complete(MESSAGES) == '{"sql": "SELECT 1"}'  # n-th call gets the n-th reply
    assert replayed.complete(MESSAGES) == '{"sql": "SELECT 2"}'
    with pytest.raises(PlannerError):
        replayed.complete(MESSAGES)  # nothing recorded for a third call
    assert inner.calls == [] and store.summary().startswith("model replies: 2 replayed, 0 recorded, 1 missing")


def test_a_different_temperature_or_message_is_a_different_request(tmp_path):
    path = tmp_path / "replies.jsonl"
    ReplayStore(path).wrap(_Sampler(["first"])).complete(MESSAGES)
    store = ReplayStore(path)
    sampled = store.wrap(_Sampler(["sampled"], temperature=0.7))
    assert sampled.complete(MESSAGES) == "sampled"
    other = store.wrap(_Sampler(["other"]))
    assert other.complete([{"role": "user", "content": "Question:\nhow many rows?"}]) == "other"
    assert other.complete(MESSAGES) == "first"
    assert store.replayed == 1 and store.recorded == 2


def test_eval_run_replays_offline_with_the_same_verdicts(tmp_path, monkeypatch):
    monkeypatch.setattr(eval_run, "load_dotenv", lambda *a, **k: None)  # never load a developer's keys
    cache, first, second = tmp_path / "replies.jsonl", tmp_path / "a.json", tmp_path / "b.json"
    base = ["--split", "holdout", "--provider", "mock", "--llm-cache", str(cache)]
    assert eval_run.main([*base, "--json", str(first)]) == 0
    assert cache.exists() and cache.read_text().strip()
    assert eval_run.main([*base, "--llm-offline", "--json", str(second)]) == 0
    verdicts = [{c["id"]: c["verdict"] for c in json.loads(p.read_text())["cases"]} for p in (first, second)]
    assert verdicts[0] == verdicts[1]
