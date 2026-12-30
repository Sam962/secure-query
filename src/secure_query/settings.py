"""How a setting is read from the environment: trimmed, and an empty one counts as not set.

Read when it is needed, never at import, so a test or a restart sees the present value. This module
imports nothing of the package, so any part of it may use it.
"""

from __future__ import annotations

import os


def setting(name: str, default: str = "") -> str:
    return (os.environ.get(name) or default).strip()


def flag(name: str) -> bool:
    """1, true or yes."""
    return setting(name).lower() in ("1", "true", "yes")


def is_production() -> bool:
    """SECURE_QUERY_ENV=production: unsafe settings are refused instead of defaulted."""
    return setting("SECURE_QUERY_ENV").lower() == "production"


def audit_path() -> str:
    return setting("SECURE_QUERY_AUDIT_PATH", "data/audit.jsonl")
