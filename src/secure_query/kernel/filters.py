"""Row filters: the rows a person may see, written by the owner and put into every query.

A filter is data (a column, an operator, typed values), never SQL text. `compile_filter` turns it
into sqlglot nodes, and `exists_through` applies it to a table that reaches the filtered one
through approved joins.
"""

from __future__ import annotations

from collections.abc import Sequence
from datetime import date, datetime
from typing import Annotated, Any, Literal, TypeAlias

from pydantic import BaseModel, ConfigDict, Field, model_validator
from sqlglot import exp


class ColumnRef(BaseModel):
    """Reference to a column within a table in the schema.

    Example:
        >>> ref = ColumnRef(table_id="airports", column_id="state")
    """

    table_id: str
    column_id: str

    model_config = ConfigDict(extra="forbid", frozen=True)


class LiteralValue(BaseModel):
    """A typed literal value used in filters and predicates.

    Only primitive types are allowed; no arbitrary expressions.

    Example:
        >>> val = LiteralValue(type="string", value="CA")
        >>> num = LiteralValue(type="integer", value=2024)
    """

    type: Literal["string", "integer", "float", "boolean", "date", "datetime"]
    value: str | int | float | bool | date | datetime

    model_config = ConfigDict(extra="forbid", frozen=True)

    @model_validator(mode="before")
    @classmethod
    def parse_iso_dates(cls, data: object) -> object:
        """JSON has no date type, and `5` parses as int: coerce by `type`.

        Without this, {"type": "date", "value": "2011-01-01"} from the planner can
        never validate, so every date-range question is unanswerable; and
        {"type": "float", "value": 5} is rejected though it means 5.0. Structured
        outputs send every value as a string, coerced here by `type`.
        """
        if not isinstance(data, dict):
            return data
        kind = data.get("type")
        value = data.get("value")
        if kind == "float" and isinstance(value, int) and not isinstance(value, bool):
            return {**data, "value": float(value)}
        if not isinstance(value, str):
            return data
        # Structured outputs send every literal as a string; coerce by `type`.
        raw = value.strip()
        if kind == "integer":
            try:
                return {**data, "value": int(raw)}
            except ValueError as exc:
                raise ValueError(f"LiteralValue {raw!r} is not an integer") from exc
        if kind == "float":
            try:
                return {**data, "value": float(raw)}
            except ValueError as exc:
                raise ValueError(f"LiteralValue {raw!r} is not a number") from exc
        if kind == "boolean":
            if raw.lower() not in ("true", "false"):
                raise ValueError(f"LiteralValue {raw!r} is not a boolean")
            return {**data, "value": raw.lower() == "true"}
        if kind not in ("date", "datetime"):
            return data
        raw = data["value"].strip()
        try:
            value = date.fromisoformat(raw) if kind == "date" else datetime.fromisoformat(raw)
        except ValueError as exc:
            raise ValueError(f"LiteralValue {raw!r} is not an ISO {kind}") from exc
        return {**data, "value": value}

    @model_validator(mode="after")
    def validate_type_matches_value(self) -> LiteralValue:
        """Enforce that `type` matches the concrete Python type of `value`."""
        value = self.value
        if self.type == "string" and not isinstance(value, str):
            raise ValueError("LiteralValue.type='string' requires a string value")
        if self.type == "integer" and not (isinstance(value, int) and not isinstance(value, bool)):
            raise ValueError("LiteralValue.type='integer' requires an integer value")
        if self.type == "float" and not isinstance(value, float):
            raise ValueError("LiteralValue.type='float' requires a float value")
        if self.type == "boolean" and not isinstance(value, bool):
            raise ValueError("LiteralValue.type='boolean' requires a boolean value")
        if self.type == "date" and not (
            isinstance(value, date) and not isinstance(value, datetime)
        ):
            raise ValueError("LiteralValue.type='date' requires a date value")
        if self.type == "datetime" and not isinstance(value, datetime):
            raise ValueError("LiteralValue.type='datetime' requires a datetime value")
        return self


class _FilterBase(BaseModel):
    """Base class for all filter predicates. Not instantiated directly."""

    op: str
    column: ColumnRef

    model_config = ConfigDict(extra="forbid", frozen=True)


class Eq(_FilterBase):
    """Equality: column = value.

    Example:
        >>> f = Eq(column=ColumnRef(table_id="airports", column_id="state"), value=LiteralValue(type="string", value="CA"))
    """

    op: Literal["eq"] = "eq"
    value: ColumnRef | LiteralValue


class NotEq(_FilterBase):
    """Inequality: column != value.

    Example:
        >>> f = NotEq(column=ColumnRef(table_id="airports", column_id="state"), value=LiteralValue(type="string", value="CA"))
    """

    op: Literal["ne"] = "ne"
    value: ColumnRef | LiteralValue


class Lt(_FilterBase):
    """Less than: column < value.

    Example:
        >>> f = Lt(column=ColumnRef(table_id="enplanements", column_id="ayear"), value=LiteralValue(type="integer", value=2024))
    """

    op: Literal["lt"] = "lt"
    value: ColumnRef | LiteralValue


class Lte(_FilterBase):
    """Less than or equal: column <= value.

    Example:
        >>> f = Lte(column=ColumnRef(table_id="enplanements", column_id="ayear"), value=LiteralValue(type="integer", value=2024))
    """

    op: Literal["lte"] = "lte"
    value: ColumnRef | LiteralValue


class Gt(_FilterBase):
    """Greater than: column > value.

    Example:
        >>> f = Gt(column=ColumnRef(table_id="enplanements", column_id="aat"), value=LiteralValue(type="integer", value=1000000))
    """

    op: Literal["gt"] = "gt"
    value: ColumnRef | LiteralValue


class Gte(_FilterBase):
    """Greater than or equal: column >= value.

    Example:
        >>> f = Gte(column=ColumnRef(table_id="enplanements", column_id="aat"), value=LiteralValue(type="integer", value=1000000))
    """

    op: Literal["gte"] = "gte"
    value: ColumnRef | LiteralValue


class In(_FilterBase):
    """Membership: column IN (values...).

    Example:
        >>> f = In(
        ...     column=ColumnRef(table_id="airports", column_id="state"),
        ...     values=[LiteralValue(type="string", value="CA"), LiteralValue(type="string", value="TX")],
        ... )
    """

    op: Literal["in"] = "in"
    values: list[LiteralValue] = Field(min_length=1)


class NotIn(_FilterBase):
    """Exclusion: column NOT IN (values...).

    Example:
        >>> f = NotIn(
        ...     column=ColumnRef(table_id="airports", column_id="state"),
        ...     values=[LiteralValue(type="string", value="CA")],
        ... )
    """

    op: Literal["not_in"] = "not_in"
    values: list[LiteralValue] = Field(min_length=1)


class Between(_FilterBase):
    """Range: column BETWEEN low AND high.

    Example:
        >>> f = Between(
        ...     column=ColumnRef(table_id="enplanements", column_id="ayear"),
        ...     low=LiteralValue(type="integer", value=2020),
        ...     high=LiteralValue(type="integer", value=2024),
        ... )
    """

    op: Literal["between"] = "between"
    low: LiteralValue
    high: LiteralValue

    @model_validator(mode="after")
    def validate_low_le_high(self) -> Between:
        """Low bound must not exceed high bound for comparable types."""
        if self.low.type == self.high.type and self.low.value > self.high.value:  # type: ignore[operator]
            raise ValueError("Between.low must be <= Between.high")
        return self


class IsNull(_FilterBase):
    """Null check: column IS NULL.

    Example:
        >>> f = IsNull(column=ColumnRef(table_id="airports", column_id="hub_locid"))
    """

    op: Literal["is_null"] = "is_null"


class NotNull(_FilterBase):
    """Not null check: column IS NOT NULL.

    Example:
        >>> f = NotNull(column=ColumnRef(table_id="airports", column_id="hub_locid"))
    """

    op: Literal["not_null"] = "not_null"


class Like(_FilterBase):
    """Pattern match: column LIKE pattern.

    Example:
        >>> f = Like(column=ColumnRef(table_id="airports", column_id="airport_name"), pattern=LiteralValue(type="string", value="%International%"))
    """

    op: Literal["like"] = "like"
    pattern: LiteralValue


Filter: TypeAlias = Annotated[
    Eq | NotEq | Lt | Lte | Gt | Gte | In | NotIn | Between | IsNull | NotNull | Like,
    Field(discriminator="op"),
]
"""Discriminated union of all filter predicate types.

The discriminator is the `op` field, which determines which variant is used
during deserialization.
"""


def _compile_column_ref(col: ColumnRef) -> exp.Column:
    """Compile a ColumnRef to a qualified sqlglot Column."""
    return exp.Column(
        this=exp.to_identifier(col.column_id, quoted=True),
        table=exp.to_identifier(col.table_id, quoted=True),
    )


def _compile_literal(lit: LiteralValue) -> exp.Expression:
    """Compile a LiteralValue to a typed sqlglot Literal."""
    value: Any = lit.value
    if lit.type == "string":
        return exp.Literal.string(str(lit.value))
    if lit.type == "integer":
        return exp.Literal.number(int(value))
    if lit.type == "float":
        return exp.Literal.number(float(value))
    if lit.type == "boolean":
        return exp.Boolean(this=bool(lit.value))
    if lit.type == "date":
        val = lit.value
        if isinstance(val, date):
            return exp.Cast(
                this=exp.Literal.string(val.isoformat()),
                to=exp.DataType(this=exp.DataType.Type.DATE),
            )
        return exp.Literal.string(str(val))
    if lit.type == "datetime":
        val = lit.value
        if isinstance(val, datetime):
            return exp.Cast(
                this=exp.Literal.string(val.isoformat()),
                to=exp.DataType(this=exp.DataType.Type.TIMESTAMP),
            )
        return exp.Literal.string(str(val))
    raise ValueError(f"Unknown literal type: {lit.type}")


def _compile_value(val: ColumnRef | LiteralValue) -> exp.Expression:
    """Compile a filter value that can be either a ColumnRef or LiteralValue."""
    if isinstance(val, ColumnRef):
        return _compile_column_ref(val)
    return _compile_literal(val)


def compile_filter(filt: Filter) -> exp.Expression:
    """Compile a Filter predicate to a sqlglot expression."""
    left = _compile_column_ref(filt.column)

    if isinstance(filt, Eq):
        return exp.EQ(this=left, expression=_compile_value(filt.value))
    if isinstance(filt, NotEq):
        return exp.NEQ(this=left, expression=_compile_value(filt.value))
    if isinstance(filt, Lt):
        return exp.LT(this=left, expression=_compile_value(filt.value))
    if isinstance(filt, Lte):
        return exp.LTE(this=left, expression=_compile_value(filt.value))
    if isinstance(filt, Gt):
        return exp.GT(this=left, expression=_compile_value(filt.value))
    if isinstance(filt, Gte):
        return exp.GTE(this=left, expression=_compile_value(filt.value))
    if isinstance(filt, In):
        values = [_compile_literal(v) for v in filt.values]
        return exp.In(this=left, expressions=values)
    if isinstance(filt, NotIn):
        values = [_compile_literal(v) for v in filt.values]
        return exp.Not(this=exp.In(this=left, expressions=values))
    if isinstance(filt, Between):
        return exp.Between(
            this=left,
            low=_compile_literal(filt.low),
            high=_compile_literal(filt.high),
        )
    if isinstance(filt, IsNull):
        return exp.Is(this=left, expression=exp.Null())
    if isinstance(filt, NotNull):
        return exp.Not(this=exp.Is(this=left, expression=exp.Null()))
    if isinstance(filt, Like):
        return exp.Like(this=left, expression=_compile_literal(filt.pattern))
    raise ValueError(f"Unknown filter op: {getattr(filt, 'op', '?')}")


def exists_through(path: Sequence, filters: Sequence[Filter], outer: str) -> exp.Expression:
    """EXISTS (SELECT 1 FROM t1 JOIN t2 ... WHERE t1.k = outer.k AND <filters>).

    `path` is (from_table, to_table, JoinKey) steps starting at `outer`'s table;
    a semi-join never repeats the outer rows, whichever way the keys point.
    """

    def ident(name: str) -> exp.Identifier:
        return exp.to_identifier(name, quoted=True)

    first_from, first_to, first_key = path[0]
    from_col, to_col = (
        (first_key.left_column, first_key.right_column)
        if first_key.left_table == first_from
        else (first_key.right_column, first_key.left_column)
    )
    sub = exp.select(exp.Literal.number(1)).from_(exp.Table(this=ident(first_to)))
    sub = sub.where(
        exp.EQ(
            this=exp.Column(this=ident(to_col), table=ident(first_to)),
            expression=exp.Column(this=ident(from_col), table=ident(outer)),
        )
    )
    for prev, node, key in path[1:]:
        left_col, right_col = (
            (key.left_column, key.right_column) if key.left_table == prev else (key.right_column, key.left_column)
        )
        sub = sub.join(
            exp.Table(this=ident(node)),
            on=exp.EQ(
                this=exp.Column(this=ident(left_col), table=ident(prev)),
                expression=exp.Column(this=ident(right_col), table=ident(node)),
            ),
        )
    for filt in filters:
        sub = sub.where(compile_filter(filt))
    return exp.Exists(this=sub)
