"""Structured clarify reasons — API contract for refuse / ask-again / handoff."""

from __future__ import annotations

import re
from typing import Literal

from secure_query.kernel.catalog import Catalog

ClarifyCode = Literal[
    "restricted_pii",
    "out_of_scope",
    "dropped_concept",
    "dropped_filter",
    "useless_join",
    "unstable_answer",
    "no_stored_value",
    "low_link_confidence",
    "validation_failed",
    "planner_refusal",
    "ambiguous_metric",
    "sql_in_question",
    "analyst_handoff",
    "auth",
    "invalid_request",
]

_SQL_HEAD = re.compile(
    r"^\s*(SELECT|WITH|INSERT|UPDATE|DELETE|DROP|ALTER|TRUNCATE|MERGE|CREATE)\b",
    re.IGNORECASE,
)
_QUESTION_MAX = 2000

_HANDOFF_MARKERS = (
    "ratio",
    "percentage",
    "share of",
    "growth rate",
    "window",
    "subquery",
    "cannot express",
    "no division",
)


def question_too_long(question: str) -> str | None:
    if len(question) > _QUESTION_MAX:
        return f"Question exceeds {_QUESTION_MAX} characters"
    return None


def looks_like_sql_statement(question: str) -> bool:
    """True when the user pasted a SQL statement instead of asking in English."""
    return bool(_SQL_HEAD.match(question or ""))


def _words(text: str) -> list[str]:
    """Lower-case words, a plural s dropped; % is a word."""
    return [w[:-1] if len(w) > 3 and w.endswith("s") else w for w in re.findall(r"[a-z0-9]+|%", text.lower())]


def named_metrics(question: str, catalog: Catalog) -> dict[str, list[str]]:
    """Each metric name the question uses, and the ids of the metrics it can mean.

    "gross margin percentage" is that metric's name and does not also ask for "gross margin".
    """
    words = _words(question)
    names: dict[tuple[str, ...], tuple[str, list[str]]] = {}
    for metric in catalog.metrics:
        for term in metric.terms:
            names.setdefault(tuple(_words(term)), (term, []))[1].append(metric.id)
    found: dict[str, list[str]] = {}
    taken: set[int] = set()
    for name in sorted(names, key=len, reverse=True):
        for i in range(len(words) - len(name) + 1):
            at = set(range(i, i + len(name)))
            if name and tuple(words[i : i + len(name)]) == name and not at <= taken:
                taken |= at
                term, ids = names[name]
                found[term] = ids
    return found


def ambiguous_metrics(question: str, catalog: Catalog) -> str | None:
    """Clarify when two approved metric ids both appear as phrases in the question."""
    q = " ".join((question or "").lower().split())
    hits = [
        m.id
        for m in catalog.metrics
        if m.kind != "formula" and m.id.replace("_", " ") in q  # those have names: `named_metrics`
    ]
    if len(hits) > 1:
        return (
            "Question matches multiple approved metrics ("
            + ", ".join(hits)
            + "). Name one metric, or be more specific."
        )
    return None
