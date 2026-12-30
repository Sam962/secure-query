"""Trust kernel: catalog, SQL allowlist validator, row filters, trace, evidence.

This package is the security boundary. The LLM never lives here.
"""

from secure_query.kernel.catalog import Catalog, ColumnSpec, JoinKey, Synonym, TableSpec
from secure_query.kernel.errors import SqlValidationFailed, ValidationError
from secure_query.kernel.query import CompiledQuery
from secure_query.kernel.sql_validate import validate_sql

__all__ = [
    "Catalog",
    "ColumnSpec",
    "CompiledQuery",
    "JoinKey",
    "SqlValidationFailed",
    "Synonym",
    "TableSpec",
    "ValidationError",
    "validate_sql",
]
