"""Record and replay model replies for eval runs.

A change to the kernel, the rewrites or the grader sends the model the same messages as the
run before it. Replaying the recorded replies makes such a re-run free, fast and paired: both
runs see the same model outputs, so a difference between them is the change, not sampling.

A request is keyed on the provider, model, temperature, reasoning setting, messages and
response format. The n-th call with a key in a run gets the n-th reply recorded for it, so
the repeats of a sampled reading stay distinct. A miss asks the model and records its reply,
unless the store is offline; then it fails like an unreachable model. Eval runs only: the
product never replays.
"""

from __future__ import annotations

import hashlib
import json
import os
import threading
from collections import defaultdict
from pathlib import Path
from typing import Any

from secure_query.planner.llm import PlannerError


class ReplayStore:
    """Replies recorded in a JSONL file, handed out in the order they were recorded."""

    def __init__(self, path: str | Path, *, offline: bool = False) -> None:
        self.path = Path(path)
        self.offline = offline
        self.replayed = 0
        self.recorded = 0
        self.missed = 0
        self._lock = threading.Lock()
        self._replies: dict[str, list[str]] = defaultdict(list)
        self._next: dict[str, int] = defaultdict(int)
        if self.path.exists():
            for line in self.path.read_text(encoding="utf-8").splitlines():
                if line.strip():
                    row = json.loads(line)
                    self._replies[row["key"]].append(row["reply"])

    def wrap(self, client: Any) -> Any:
        """`client` answering from this store first; None stays None."""
        return None if client is None else ReplayClient(client, self)

    def take(self, key: str) -> str | None:
        with self._lock:
            i = self._next[key]
            if i < len(self._replies[key]):
                self._next[key] = i + 1
                self.replayed += 1
                return self._replies[key][i]
            if self.offline:
                self.missed += 1
        return None

    def add(self, key: str, reply: str) -> None:
        with self._lock:
            self._replies[key].append(reply)
            self._next[key] = len(self._replies[key])
            self.recorded += 1
            self.path.parent.mkdir(parents=True, exist_ok=True)
            with self.path.open("a", encoding="utf-8") as out:
                out.write(json.dumps({"key": key, "reply": reply}, ensure_ascii=False) + "\n")

    def summary(self) -> str:
        missed = f", {self.missed} missing (offline)" if self.offline else ""
        return f"model replies: {self.replayed} replayed, {self.recorded} recorded{missed} ({self.path})"


class ReplayClient:
    """An LLM client that answers a request it has a recorded reply for without calling the model."""

    def __init__(self, inner: Any, store: ReplayStore) -> None:
        self._inner = inner
        self._store = store
        self.provider = getattr(inner, "provider", type(inner).__name__)
        self._model = getattr(inner, "_model", None)
        self.structured_outputs = getattr(inner, "structured_outputs", False)

    def complete(self, messages: list[dict[str, str]], response_format: dict[str, Any] | None = None) -> str:
        key = _key(
            {
                "provider": self.provider,
                "model": self._model,
                "temperature": getattr(self._inner, "temperature", None),
                "reasoning": getattr(self._inner, "_effort", None) or os.environ.get("SECURE_QUERY_REASONING_EFFORT") or None,
                "messages": messages,
                "response_format": response_format,
            }
        )
        reply = self._store.take(key)
        if reply is not None:
            return reply
        if self._store.offline:
            raise PlannerError("no recorded reply for this request (offline replay)")
        reply = (
            self._inner.complete(messages)
            if response_format is None
            else self._inner.complete(messages, response_format=response_format)
        )
        self._store.add(key, reply)
        return reply

    def check_twin(self) -> ReplayClient | None:
        """The inner client's gate reader, replayed from the same store (None without one)."""
        twin = getattr(self._inner, "check_twin", None)
        return self._store.wrap(twin()) if callable(twin) else None


def _key(request: dict[str, Any]) -> str:
    text = json.dumps(request, sort_keys=True, ensure_ascii=False, default=str)
    return hashlib.sha256(text.encode("utf-8")).hexdigest()
