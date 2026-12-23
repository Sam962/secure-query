"""LLM clients and provider selection (Ollama / Groq / OpenAI / mock)."""

from __future__ import annotations

import copy
import json
import logging
import os
import re
import threading
import time
from functools import lru_cache
from typing import Any, Protocol

_RETRY_AFTER_RE = re.compile(r"try again in ([\d.]+)s", re.IGNORECASE)
_RATE_LIMIT_MAX_RETRIES = 5
_RATE_LIMIT_DEFAULT_WAIT_S = 15.0
# Bounded calls: the SDK retries 429/5xx/connection errors itself (never 400/401).
_TIMEOUT_S = 30.0
_LOCAL_TIMEOUT_S = 120.0  # a local 7B model can take longer than a hosted API
_MAX_RETRIES = 2
_MAX_TOKENS = 1200
_SEED = 7
_TOKEN_PARAMS = ("max_completion_tokens", "max_tokens")  # newer OpenAI models / everyone else
_OPTIONAL_PARAMS = ("temperature", "seed", "reasoning_effort")
_LOG = logging.getLogger(__name__)
DEFAULT_MODEL = "gpt-6-luna"
DEFAULT_CHECK_MODEL = "gpt-6.1-terra"
"""The gate's second reader for DEFAULT_MODEL on OpenAI's own API (PLAN P8, on since 12.1).
On the stand-in it cut real errors from 16 to 7 for 3 right answers (STATUS, 2026-12-22).
Set SECURE_QUERY_CHECK_MODEL to the planner's own model to have it read the question twice."""


class LLMClient(Protocol):
    """Minimal chat client: messages in, text out.

    A client whose `structured_outputs` attribute is true also accepts
    `complete(messages, response_format=...)` (a json_schema the API enforces).
    """

    def complete(self, messages: list[dict[str, str]]) -> str: ...



class PlannerError(Exception):
    """Raised for planner configuration / transport failures (not validation)."""



class _Breaker:
    """Fail fast while the provider is down, instead of making every user wait for a timeout.

    After `threshold` transport failures in a row (connection, timeout, HTTP 5xx) calls are
    refused for `cooloff` seconds; then one call is let through to test the provider.
    SECURE_QUERY_LLM_BREAKER_FAILURES sets the threshold (default 5; 0 turns it off).
    """

    def __init__(self, cooloff: float = 30.0) -> None:
        self.cooloff = cooloff
        self._lock = threading.Lock()
        self._failures = 0
        self._open_until = 0.0

    def call(self, send: Any) -> Any:
        from openai import APIConnectionError, InternalServerError  # a timeout is an APIConnectionError

        threshold = int(os.environ.get("SECURE_QUERY_LLM_BREAKER_FAILURES") or 5)
        with self._lock:
            if threshold > 0 and time.monotonic() < self._open_until:
                raise PlannerError("model provider is failing; not retrying for a few seconds")
        try:
            result = send()
        except (APIConnectionError, InternalServerError):
            with self._lock:
                self._failures += 1
                if threshold > 0 and self._failures >= threshold:
                    self._open_until = time.monotonic() + self.cooloff
                    _LOG.error("model provider failed %d times in a row; pausing calls for %.0fs", self._failures, self.cooloff)
            raise
        with self._lock:
            self._failures = 0
        return result


@lru_cache(maxsize=16)
def _breaker_for(provider: str, base_url: str) -> _Breaker:
    """One breaker per endpoint, shared by every client of this process."""
    return _Breaker()


class OpenAIClient:
    """OpenAI-compatible Chat Completions client (OpenAI, Groq, Ollama, …).

    Optional dependency: ``pip install -e '.[planner]'``.
    """

    def __init__(
        self,
        *,
        api_key: str | None = None,
        model: str | None = None,
        base_url: str | None = None,
        provider: str = "openai",
        json_mode: bool | None = None,
        temperature: float = 0.0,
    ) -> None:
        try:
            from openai import OpenAI
        except ImportError as exc:
            raise PlannerError(
                "Install the planner extra: pip install -e '.[planner]'"
            ) from exc

        self.provider = provider
        self.temperature = temperature
        # OpenAI enforces json_schema response formats; local/compat servers may not.
        self.structured_outputs = provider == "openai"
        self._model = model or DEFAULT_MODEL
        self._token_param = _TOKEN_PARAMS[0] if provider == "openai" else _TOKEN_PARAMS[1]
        self._rejected: set[str] = set()  # parameters this model refused; see _create
        self._breaker = _breaker_for(provider, base_url or "")
        self._twin: OpenAIClient | None = None
        self._own_endpoint = provider == "openai" and not base_url
        self._json_mode = (
            json_mode if json_mode is not None else provider in ("openai", "groq")
        )
        kwargs: dict[str, Any] = {
            "api_key": api_key or "unused",
            "timeout": _LOCAL_TIMEOUT_S if provider == "ollama" else _TIMEOUT_S,
            "max_retries": _MAX_RETRIES,
        }
        if base_url:
            kwargs["base_url"] = base_url
        self._client = OpenAI(**kwargs)

    def complete(
        self, messages: list[dict[str, str]], response_format: dict[str, Any] | None = None
    ) -> str:
        from openai import APIConnectionError, APIError, APITimeoutError

        try:
            return self._complete(messages, response_format)
        except (APIConnectionError, APITimeoutError) as exc:
            raise PlannerError(f"LLM unreachable ({self.provider} {self._model}): {exc}") from exc
        except APIError as exc:
            raise PlannerError(f"LLM request failed ({self.provider} {self._model}): {exc}") from exc

    def _complete(
        self, messages: list[dict[str, str]], response_format: dict[str, Any] | None = None
    ) -> str:
        from openai import RateLimitError

        create_kwargs: dict[str, Any] = {
            "model": self._model,
            "messages": messages,
            "temperature": self.temperature,
            self._token_param: _MAX_TOKENS,
            "seed": _SEED,
        }
        # Reasoning models accept a temperature only with reasoning off, and the two readings
        # of the self-consistency gate need one. A model without the setting rejects it once
        # and _create drops it.
        effort = (os.environ.get("SECURE_QUERY_REASONING_EFFORT") or "").strip() or (
            "none" if self.provider == "openai" else ""
        )
        if effort:
            create_kwargs["reasoning_effort"] = effort
        if response_format is not None and self.structured_outputs:
            create_kwargs["response_format"] = response_format
        elif self._json_mode:
            create_kwargs["response_format"] = {"type": "json_object"}

        if self.provider == "openai":
            # One request; the SDK's bounded retries are the only retries.
            return self._content(self._create(create_kwargs))

        for attempt in range(_RATE_LIMIT_MAX_RETRIES):
            try:
                try:
                    resp = self._create(create_kwargs)
                except Exception as exc:
                    # Some local models reject response_format — retry without it.
                    if (
                        not isinstance(exc, RateLimitError)
                        and create_kwargs.pop("response_format", None) is not None
                    ):
                        resp = self._create(create_kwargs)
                    else:
                        raise
            except RateLimitError as exc:
                if attempt >= _RATE_LIMIT_MAX_RETRIES - 1:
                    raise
                wait_s = _RATE_LIMIT_DEFAULT_WAIT_S
                match = _RETRY_AFTER_RE.search(str(exc))
                if match:
                    wait_s = float(match.group(1))
                time.sleep(wait_s)
                continue

            return self._content(resp)

        raise PlannerError("LLM rate limit retries exhausted")

    def check_twin(self) -> OpenAIClient:
        """The gate's second reader, on the same connection.

        Two different models agree on a wrong answer less often than one model read twice:
        DEFAULT_MODEL on OpenAI's API is checked by DEFAULT_CHECK_MODEL, any other model or
        endpoint by itself (it may serve no other). SECURE_QUERY_CHECK_MODEL names the
        second reader's model on the same endpoint. A different model reads at this client's
        temperature (0), which on both dev suites did no worse than 0.7 and no better, within
        noise (PLAN 17.3). A model that checks itself samples at CHECK_TEMPERATURE, or it would
        repeat itself.
        """
        if self._twin is None:
            twin = copy.copy(self)
            paired = self._own_endpoint and self._model == DEFAULT_MODEL
            twin._model = os.environ.get("SECURE_QUERY_CHECK_MODEL") or (DEFAULT_CHECK_MODEL if paired else self._model)
            if twin._model == self._model:
                twin.temperature = CHECK_TEMPERATURE
            twin._rejected = set(self._rejected)
            self._twin = twin
        return self._twin

    def _create(self, create_kwargs: dict[str, Any]) -> Any:
        """Send the request, adapting to the model: any model the endpoint serves should work.

        Models differ in which optional parameters they accept. When the server rejects one
        by name (HTTP 400), drop it (or switch the token-limit name), remember that for this
        client, and resend. A dropped temperature means the model samples at its own default.
        """
        from openai import BadRequestError

        for _ in range(len(_OPTIONAL_PARAMS) + 2):
            for name in self._rejected:
                create_kwargs.pop(name, None)
            try:
                return self._breaker.call(lambda: self._client.chat.completions.create(**create_kwargs))
            except BadRequestError as exc:
                message = str(exc)
                named = next((n for n in (*_TOKEN_PARAMS, *_OPTIONAL_PARAMS) if n in create_kwargs and n in message), None)
                if named is None:
                    raise
                if named in _TOKEN_PARAMS:
                    other = _TOKEN_PARAMS[1 - _TOKEN_PARAMS.index(named)]
                    if other in self._rejected:
                        raise
                    create_kwargs[other] = create_kwargs[named]
                    self._token_param = other
                self._rejected.add(named)
                # The client's own reasoning default is expected to be refused by models
                # without the setting; anything the operator relies on is worth a warning.
                expected = named == "reasoning_effort" and not os.environ.get("SECURE_QUERY_REASONING_EFFORT")
                _LOG.log(
                    logging.DEBUG if expected else logging.WARNING,
                    "%s %s rejected %r; continuing without it", self.provider, self._model, named,
                )
        raise PlannerError(f"LLM request could not be adapted to {self._model}")

    @staticmethod
    def _content(resp: Any) -> str:
        content = resp.choices[0].message.content
        if not content:
            raise PlannerError("LLM returned empty content")
        return content


class MockLLMClient:
    """Deterministic planner for tests / offline demos (no API key).

    Defaults to refusing rather than returning one canned plan for every question
    (which would score as confidently wrong on the accuracy suite).
    """

    def __init__(self, responses: list[str] | None = None) -> None:
        self._responses = list(responses or [])
        self.calls: list[list[dict[str, str]]] = []
        self.provider = "mock"

    def complete(self, messages: list[dict[str, str]]) -> str:
        self.calls.append(messages)
        if self._responses:
            return self._responses.pop(0)
        question = ""
        for msg in reversed(messages):
            if msg.get("role") == "user":
                question = msg.get("content", "")
                break
        return self._mock_response_for_question(question)

    def _mock_response_for_question(self, prompt: str) -> str:
        q = self._extract_question(prompt)
        sql_mode = "Question:\n" in prompt and "User question:\n" not in prompt
        if "revenue" in q and "country" in q and "billing" not in q:
            if sql_mode:
                return json.dumps({"sql": self._revenue_by_customer_country_sql()})
            return self._revenue_by_customer_country_plan()
        if q.startswith("how many invoices are there in total"):
            if sql_mode:
                return json.dumps({"sql": 'SELECT COUNT(*) AS n FROM "Invoice"'})
            return json.dumps({"metric_id": "invoice_count", "limit": 1})
        if q.startswith("what is the total revenue across all invoices"):
            if sql_mode:
                return json.dumps({"sql": 'SELECT SUM("Total") AS revenue FROM "Invoice"'})
            return json.dumps({"metric_id": "total_revenue", "limit": 1})
        if "employee" in q and ("how many" in q or "headcount" in q or "work for" in q):
            if sql_mode:
                return json.dumps({"sql": 'SELECT COUNT(*) AS n FROM "Employee"'})
            return json.dumps({"metric_id": "employee_count", "limit": 1})
        return json.dumps(
            {
                "cannot_answer": True,
                "reason": "Mock planner only handles a few demo patterns; use --provider ollama for full eval.",
            }
        )

    @staticmethod
    def _extract_question(prompt: str) -> str:
        """LQP prompts use 'User question:'; the SQL path uses 'Question:'."""
        for marker in ("User question:\n", "Question:\n"):
            if marker in prompt:
                rest = prompt.split(marker, 1)[1]
                return rest.split("\n\n", 1)[0].strip().lower()
        return prompt.strip().lower()

    @staticmethod
    def _revenue_by_customer_country_plan() -> str:
        return json.dumps(
            {
                "plan_id": "00000000-0000-0000-0000-000000000001",
                "schema_version": "lqp/1",
                "source": "Invoice",
                "joins": [
                    {
                        "right_table": "Customer",
                        "kind": "inner",
                        "conditions": [
                            {
                                "left": {
                                    "table_id": "Invoice",
                                    "column_id": "CustomerId",
                                },
                                "right": {
                                    "table_id": "Customer",
                                    "column_id": "CustomerId",
                                },
                            }
                        ],
                    }
                ],
                "filters": [],
                "group_by": {
                    "columns": [{"table_id": "Customer", "column_id": "Country"}],
                    "time_buckets": [],
                },
                "aggregations": [
                    {
                        "fn": "sum",
                        "column": {"table_id": "Invoice", "column_id": "Total"},
                        "alias": "revenue",
                    }
                ],
                "having": [],
                "order_by": [{"alias": "revenue", "direction": "desc"}],
                "limit": 10,
            }
        )

    @staticmethod
    def _revenue_by_customer_country_sql() -> str:
        return (
            'SELECT "Customer"."Country", SUM("Invoice"."Total") AS revenue '
            'FROM "Invoice" '
            'INNER JOIN "Customer" ON "Invoice"."CustomerId" = "Customer"."CustomerId" '
            'GROUP BY "Customer"."Country" ORDER BY revenue DESC LIMIT 10'
        )


_GROQ_DEFAULT_MODEL = "llama-3.3-70b-versatile"
_OLLAMA_DEFAULT_MODEL = "qwen2.5:7b"
_OLLAMA_MODEL_PREFIXES = (
    "qwen2.5",
    "llama3.2",
    "llama3.1",
    "llama3",
    "mistral",
    "phi3",
    "gemma2",
    "codellama",
    "deepseek-r1",
)
_GROQ_CLOUD_MODEL_PREFIXES = ("llama-3.", "llama-3-", "gpt-", "mixtral-", "gemma2-")


def _looks_like_ollama_model(model: str) -> bool:
    """True for local Ollama tags (qwen2.5:7b, llama3.2, …)."""
    name = model.strip().lower()
    if ":" in name:
        return True
    return any(name == p or name.startswith(p + ".") or name.startswith(p + ":") for p in _OLLAMA_MODEL_PREFIXES)


def _looks_like_groq_cloud_model(model: str) -> bool:
    """True for hosted Groq/OpenAI-style model ids (llama-3.3-70b-versatile, gpt-4o-mini, …)."""
    name = model.strip().lower()
    if name == _GROQ_DEFAULT_MODEL:
        return True
    return any(name.startswith(p) for p in _GROQ_CLOUD_MODEL_PREFIXES)


def _model_for_provider(provider: str, env_model: str | None, default: str) -> str:
    """Use env model when compatible with provider; else provider default."""
    if not env_model:
        return default
    env_model = env_model.strip()
    if provider == "groq" and _looks_like_ollama_model(env_model):
        return default
    if provider == "ollama" and _looks_like_groq_cloud_model(env_model):
        return default
    return env_model


def _ollama_reachable(host: str = "http://localhost:11434") -> bool:
    """True if a local Ollama server answers /api/tags."""
    import urllib.error
    import urllib.request

    url = host.rstrip("/") + "/api/tags"
    try:
        with urllib.request.urlopen(url, timeout=0.5) as resp:
            return 200 <= getattr(resp, "status", 200) < 300
    except (urllib.error.URLError, TimeoutError, OSError):
        return False


def ollama_model_digest(model: str, host: str | None = None) -> str | None:
    """Content digest of a local Ollama model. Tags like qwen2.5:7b can be re-pulled
    to a different build; the digest is the version an eval baseline should record."""
    import urllib.error
    import urllib.request

    base = (host or os.environ.get("OLLAMA_HOST", "http://localhost:11434")).rstrip("/")
    try:
        with urllib.request.urlopen(base + "/api/tags", timeout=2) as resp:
            models = json.loads(resp.read().decode("utf-8")).get("models", [])
    except (urllib.error.URLError, TimeoutError, OSError, ValueError):
        return None
    names = {model, model if ":" in model else f"{model}:latest"}
    for entry in models:
        if entry.get("name") in names or entry.get("model") in names:
            digest = entry.get("digest")
            return str(digest) if digest else None
    return None


def resolve_llm_settings() -> dict[str, Any] | None:
    """Pick provider from env (or auto-detect local Ollama). None → MockLLMClient.

    Priority:
      1. SECURE_QUERY_PROVIDER=ollama|groq|openai
      2. GROQ_API_KEY → groq
      3. OPENAI_API_KEY / SECURE_QUERY_API_KEY → openai
      4. SECURE_QUERY_USE_OLLAMA=1 → ollama
      5. Ollama reachable on OLLAMA_HOST / localhost:11434 → ollama
    """
    provider = (os.environ.get("SECURE_QUERY_PROVIDER") or "").strip().lower()
    explicit_base = os.environ.get("SECURE_QUERY_BASE_URL")
    ollama_host = os.environ.get("OLLAMA_HOST", "http://localhost:11434").rstrip("/")

    if not provider:
        if os.environ.get("GROQ_API_KEY"):
            provider = "groq"
        elif os.environ.get("OPENAI_API_KEY") or os.environ.get("SECURE_QUERY_API_KEY"):
            provider = "openai"
        elif os.environ.get("SECURE_QUERY_USE_OLLAMA", "").lower() in (
            "1",
            "true",
            "yes",
        ):
            provider = "ollama"
        elif explicit_base and "11434" in explicit_base:
            provider = "ollama"
        elif _ollama_reachable(ollama_host):
            provider = "ollama"
        else:
            return None

    if provider == "ollama":
        env_model = os.environ.get("SECURE_QUERY_MODEL") or os.environ.get("OLLAMA_MODEL")
        return {
            "provider": "ollama",
            "api_key": os.environ.get("SECURE_QUERY_API_KEY") or "ollama",
            "base_url": explicit_base or f"{ollama_host}/v1",
            "model": _model_for_provider("ollama", env_model, _OLLAMA_DEFAULT_MODEL),
            "json_mode": os.environ.get("SECURE_QUERY_JSON_MODE", "").lower()
            in ("1", "true", "yes"),
        }

    if provider == "groq":
        key = os.environ.get("GROQ_API_KEY") or os.environ.get("SECURE_QUERY_API_KEY")
        if not key:
            raise PlannerError("Set GROQ_API_KEY for provider=groq")
        return {
            "provider": "groq",
            "api_key": key,
            "base_url": explicit_base or "https://api.groq.com/openai/v1",
            "model": _model_for_provider(
                "groq",
                os.environ.get("SECURE_QUERY_MODEL"),
                _GROQ_DEFAULT_MODEL,
            ),
            "json_mode": True,
        }

    if provider == "openai":
        key = os.environ.get("OPENAI_API_KEY") or os.environ.get("SECURE_QUERY_API_KEY")
        if not key:
            raise PlannerError("Set OPENAI_API_KEY for provider=openai")
        settings: dict[str, Any] = {
            "provider": "openai",
            "api_key": key,
            "model": os.environ.get("SECURE_QUERY_MODEL", DEFAULT_MODEL),
            "json_mode": True,
        }
        if explicit_base:
            settings["base_url"] = explicit_base
        return settings

    raise PlannerError(
        f"Unknown SECURE_QUERY_PROVIDER={provider!r} (use ollama|groq|openai)"
    )



def default_client() -> LLMClient:
    """Real LLM from env (Ollama / Groq / OpenAI); else MockLLMClient."""
    settings = resolve_llm_settings()
    if settings is None:
        return MockLLMClient()
    return OpenAIClient(**settings)


@lru_cache(maxsize=1)
def get_client() -> LLMClient:
    """Process-wide LLM client, so the SDK connection pool is reused. cache_clear() to reset."""
    return default_client()


CHECK_TEMPERATURE = 0.7

