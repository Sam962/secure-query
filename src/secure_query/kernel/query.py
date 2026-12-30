"""A query the kernel wrote: the only thing the engine runs."""

from __future__ import annotations

import hashlib
from dataclasses import dataclass


@dataclass(frozen=True)
class CompiledQuery:
    """SQL regenerated from a validated tree, with the hashes that audit and replay name it by."""

    sql: str
    plan_hash: str
    sql_hash: str
    row_cap: int | None = None
    """The LIMIT the kernel imposed because the query asked for none or a larger one. An
    answer that reaches it may be cut, and the engine marks it truncated."""

    @classmethod
    def of(cls, sql: str, row_cap: int | None = None) -> CompiledQuery:
        digest = hashlib.sha256(sql.encode()).hexdigest()
        return cls(sql=sql, plan_hash=f"sql:{digest[:16]}", sql_hash=digest, row_cap=row_cap)
