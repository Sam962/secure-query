"""Typed errors for a query the kernel refuses."""

from __future__ import annotations

from typing import Literal

from pydantic import BaseModel, ConfigDict


class ValidationError(BaseModel):
    """A single validation failure with machine-readable code and human-readable message."""

    code: str
    path: str
    message: str
    stage: Literal["structural", "typecheck", "policy", "cost", "compile"]
    severity: Literal["error", "warning"] = "error"

    model_config = ConfigDict(extra="forbid", frozen=True)


class SourceUnavailable(Exception):
    """The database could not be reached or started. Says nothing about the question or the query."""


def sql_error(code: str, message: str) -> ValidationError:
    """A policy failure of model-written SQL."""
    return ValidationError(code=code, path="$.sql", message=message, stage="policy")


class SqlValidationFailed(Exception):
    """The query broke rules; `errors` has every one that was found."""

    def __init__(self, errors: list[ValidationError]) -> None:
        self.errors = errors
        super().__init__("; ".join(f"{e.code}: {e.message}" for e in errors))
