"""Whether two queries that look different give the same answer, and which of them to show.

Two readings of one question often say the same thing in another form: the airport's code or its
name, the first one or the ranked list it heads, 0.62 or 62 per cent. Refusing those refuses a right
answer twice confirmed. Each form here is accepted only on evidence from the data, never on the
question's or the columns' wording:

  names     a column of names becomes the key it stands for, looked up in its own table, and only
            where that name belongs to one key
  a share   every value of one column is 100 times the other's, and one query multiplies by 100
  the top   one answer is the first rows of the other, by the same values it is ranked on
  one row   the same numbers in one row of named columns, or under each other with no name

Anything else is still two answers. No model is asked.
"""

from __future__ import annotations

import itertools
import re
from collections.abc import Callable, Sequence
from decimal import Decimal
from typing import Any

import sqlglot
from sqlglot import exp
from sqlglot.errors import SqlglotError
from sqlglot.optimizer.scope import build_scope

from secure_query.kernel.catalog import Catalog
from secure_query.kernel.errors import SqlValidationFailed
from secure_query.kernel.filters import Filter
from secure_query.kernel.grain import _STORED, Facts
from secure_query.kernel.limits import showing_sort_values
from secure_query.kernel.query import CompiledQuery
from secure_query.kernel.sql_validate import validate_sql
from secure_query.kernel.trace import answer_fingerprint, comparable

Rows = list[tuple[Any, ...]]
Probe = Callable[[CompiledQuery], Sequence[tuple[Any, ...]]]
_MOST_ROWS, _MOST_NAMES, _MOST_WAYS = 5000, 500, 64


def fuller_answer(
    probe: Probe, one: CompiledQuery | None, other: CompiledQuery | None, catalog: Catalog, *, row_filters: Sequence[Filter] = ()
) -> CompiledQuery | None:
    """The one of the two queries to show when both give the same answer; None when they do not."""
    if one is None or other is None:
        return None
    try:
        a, b = (_Answer(q, list(probe(q)), catalog) for q in (one, other))
        if not a.rows or not b.rows or max(len(a.rows), len(b.rows)) > _MOST_ROWS:
            return None
        for wide, narrow in ((a, b), (b, a)):
            if _one_row(wide, narrow):
                return wide.query
            if len(wide.rows) == len(narrow.rows) and wide.width >= narrow.width:
                held = _held(wide, narrow, wide.rows, probe, row_filters)
                # One bare value is too little: a count of 2 and an id of 2. A name looked up in its table is not.
                if held is not None and (len(narrow.rows) * narrow.width > 1 or held[1]):
                    return wide.query
            if len(wide.rows) > len(narrow.rows) and _heads(wide, narrow, probe, row_filters):
                return wide.query
    except (SqlglotError, SqlValidationFailed):
        return None
    except Exception:  # noqa: BLE001 — a query that cannot run confirms nothing
        return None
    return None


def names_cross(probe: Probe, one: CompiledQuery | None, other: CompiledQuery | None, dialect: str, *, same_query: bool) -> bool:
    """Both answers use a name, and it stands over other numbers in each: `before` is 2023 in one and 2024 in the other.

    The numbers alone then look like one answer. `same_query` says the two differ at most in names, so
    their columns correspond by place and no rows are needed.
    """
    if one is None or other is None:
        return False
    a, b = (_places(q.sql, dialect) for q in (one, other))
    shared = [name for name in a if name in b]
    if same_query:
        return any(a[name] != b[name] for name in shared)
    try:
        x, y = (list(probe(q)) for q in (one, other))
    except Exception:  # noqa: BLE001 — a query that cannot run is not an answer to compare
        return False
    if not x or not y or max(len(x), len(y)) > _MOST_ROWS:
        return False
    sides = [[[comparable(_number(row[places[n]])) for row in rows] for n in shared] for rows, places in ((x, a), (y, b))]
    numeric = [all(_is_number(_number(r[p[n]])) or r[p[n]] is None for rows, p in ((x, a), (y, b)) for r in rows) for n in shared]
    # Two numbers that trade places, or trade them in some rows only.
    for i, j in itertools.combinations([i for i, yes in enumerate(numeric) if yes], 2):
        straight = set(zip(sides[0][i], sides[0][j])) == set(zip(sides[1][i], sides[1][j]))
        if not straight and set(zip(sides[0][i], sides[0][j])) == set(zip(sides[1][j], sides[1][i])):
            return True
    if len(x) != len(y) or len(x[0]) != len(y[0]):
        return False
    p, q = ([[_number(v) for v in row] for row in rows] for rows in (x, y))
    if answer_fingerprint(p) != answer_fingerprint(q):
        return False
    if any(yes and sorted(sides[0][i]) != sorted(sides[1][i]) for i, yes in enumerate(numeric)):
        return True
    # Numbers under names only one side uses: nothing but their order says which is which.
    left, right = (
        [[comparable(row[i]) for row in rows] for i in range(len(rows[0]))
         if i not in {places[n] for n in shared} and all(row[i] is None or _is_number(row[i]) for row in rows)]
        for rows, places in ((p, a), (q, b))
    )
    return len(left) == len(right) > 1 and set(zip(*left)) != set(zip(*right))


def _places(sql: str, dialect: str) -> dict[str, int]:
    """Where each output name stands, for the names used once."""
    tree = sqlglot.parse_one(sql, read=dialect)
    names = [name.lower() for name in tree.named_selects] if isinstance(tree, exp.Query) else []
    return {name: i for i, name in enumerate(names) if name and names.count(name) == 1}


class _Answer:
    def __init__(self, query: CompiledQuery, rows: Rows, catalog: Catalog) -> None:
        self.query, self.catalog = query, catalog
        self.rows = [tuple(_value(v) for v in row) for row in rows]
        self.width = len(self.rows[0]) if self.rows else 0
        tree = sqlglot.parse_one(query.sql, read=catalog.sql_dialect)
        self.percent = any(n.is_number and float(n.this) == 100 for n in tree.find_all(exp.Literal))
        self.origins: list[tuple[str, str] | None] = [None] * self.width
        scope = build_scope(tree) if isinstance(tree, exp.Select) else None
        if scope is not None and len(tree.expressions) == self.width:
            facts = Facts(scope, catalog)
            for i, shown in enumerate(tree.expressions):
                found = facts.origin(shown.unalias()) or ()
                if len(found) == 1 and next(iter(found))[0] == _STORED:
                    self.origins[i] = next(iter(found))[1:]

    def column(self, i: int, rows: Rows | None = None) -> list[Any]:
        return [row[i] for row in (self.rows if rows is None else rows)]


def _value(v: Any) -> Any:
    """A number, stored as text or not, as a number; anything else as text."""
    if v is None or isinstance(v, bool):
        return v
    if isinstance(v, (int, float, Decimal)):
        return float(v) if not isinstance(v, int) else v
    return str(v)


_NUMBER = re.compile(r"^\s*-?\d+(\.\d+)?\s*$")


def _number(v: Any) -> Any:
    """A number a warehouse returns as text, as the number."""
    v = _value(v)
    return float(v) if isinstance(v, str) and _NUMBER.match(v) else v


def _is_number(v: Any) -> bool:
    return isinstance(v, (int, float)) and not isinstance(v, bool)


def _same(x: Any, y: Any) -> bool:
    if _is_number(x) and _is_number(y):
        if isinstance(x, int) and isinstance(y, int):
            return x == y
        # To the fourth decimal, a small rate to its third digit, as the gate compares (`comparable`).
        return abs(x - y) <= max(1e-9, min(5e-5, 5e-3 * max(abs(x), abs(y))))
    return x == y


def _order(v: Any) -> tuple:
    return (0, 0.0, "") if v is None else (1, float(v), "") if _is_number(v) else (2, 0.0, str(v))


def _same_values(xs: list[Any], ys: list[Any]) -> bool:
    return len(xs) == len(ys) and all(map(_same, sorted(xs, key=_order), sorted(ys, key=_order)))


def _keys(catalog: Catalog, table: str, column: str) -> set[tuple[str, str]]:
    """The keys a stored column holds: its own when it is one, and those it points to."""
    found = set()
    for jk in catalog.join_keys:
        if (jk.right_table, jk.right_column) == (table, column) or (jk.left_table, jk.left_column) == (table, column):
            found.add((jk.right_table, jk.right_column))
    return found


def _as_keys(names: _Answer, i: int, wanted: set[tuple[str, str]], probe: Probe, row_filters: Sequence[Filter]) -> dict | None:
    """{name: key} for the names in column `i`, when they are names of one of the wanted keys."""
    origin = names.origins[i]
    if origin is None:
        return None
    table, column = origin
    spec = names.catalog.get_column(table, column)
    values = {v for v in names.column(i) if v is not None}
    keys = [k for t, k in wanted if t == table and k != column]
    if spec is None or spec.dtype != "str" or not keys or not 0 < len(values) <= _MOST_NAMES:
        return None
    key, name = (exp.column(c, quoted=True) for c in (keys[0], column))
    query = exp.select(key, name).distinct().from_(exp.table_(table, quoted=True))
    query = query.where(name.copy().isin(*[exp.Literal.string(str(v)) for v in sorted(map(str, values))]))
    looked_up = validate_sql(query.sql(dialect=names.catalog.sql_dialect), names.catalog, row_filters=row_filters)
    found: dict[Any, set[Any]] = {}
    for k, n in probe(looked_up.compiled):
        found.setdefault(_value(n), set()).add(_value(k))
    return {n: next(iter(ks)) for n, ks in found.items() if len(ks) == 1}  # two airports can share a name


def _ways(wide: _Answer, narrow: _Answer, rows: Rows, j: int, probe: Probe, row_filters: Sequence[Filter]) -> list[tuple[int, list, list, bool]]:
    """The columns of `wide` that hold column `j` of `narrow`: which one, both sides made comparable,
    and whether that took more than equal values (a name looked up, a share with its decimals)."""
    want, found = narrow.column(j), []
    for i in range(wide.width):
        have = wide.column(i, rows)
        if _same_values(have, want):
            found.append((i, have, want, False))
            continue
        if wide.percent != narrow.percent and all(v is None or _is_number(v) for v in [*have, *want]):
            by = (100.0, 1.0) if narrow.percent else (1.0, 100.0)
            x, y = ([None if v is None else v * f for v in side] for side, f in zip((have, want), by))
            if any(x) and _same_values(x, y):
                found.append((i, x, y, any(v != int(v) for v in have + want if v is not None)))
            continue
        its, theirs = wide.origins[i], narrow.origins[j]
        if its is None or theirs is None:
            continue
        if to := _as_keys(wide, i, _keys(narrow.catalog, *theirs), probe, row_filters):
            have = [to.get(v) for v in have]
        elif to := _as_keys(narrow, j, _keys(wide.catalog, *its), probe, row_filters):
            want = [to.get(v) for v in want]
        if to and None not in have and None not in want and _same_values(have, want):
            found.append((i, have, want, True))
        want = narrow.column(j)
    return found


def _held(wide: _Answer, narrow: _Answer, rows: Rows, probe: Probe, row_filters: Sequence[Filter]) -> tuple[tuple[int, ...], bool] | None:
    """The columns of `wide` that hold the rows of `narrow`, row for row, and whether one was looked up."""
    ways = [_ways(wide, narrow, rows, j, probe, row_filters) for j in range(narrow.width)]
    for picked in itertools.islice(itertools.product(*ways), _MOST_WAYS):
        if len({way[0] for way in picked}) < len(picked):
            continue
        have, want = (sorted(zip(*(way[side] for way in picked)), key=_row_order) for side in (1, 2))
        if all(all(map(_same, x, y)) for x, y in zip(have, want)):
            return tuple(way[0] for way in picked), any(way[3] for way in picked)
    return None


def _row_order(row: tuple[Any, ...]) -> tuple:
    """Text first: two numbers a hair apart must not decide which row comes first."""
    return tuple(_order(v) for v in row if not _is_number(v)), tuple(_order(v) for v in row if _is_number(v))


def _heads(wide: _Answer, narrow: _Answer, probe: Probe, row_filters: Sequence[Filter]) -> bool:
    """`narrow` asked for the first n, and they are the first n of `wide`, ranked by the same values."""
    ranked = showing_sort_values(narrow.query, narrow.catalog.sql_dialect, len(narrow.rows))
    if ranked is None:
        return False
    query, at, down = ranked
    top = _Answer(query, list(probe(query)), narrow.catalog)
    if len(top.rows) != len(narrow.rows) or any(not _is_number(v) for v in top.column(at)):
        return False
    held = _held(wide, top, wide.rows[: len(top.rows)], probe, row_filters)
    if held is None or len(held[0]) < 2:  # the value it is ranked on, and what has it
        return False
    # The whole list falls (or rises) by that value, so its first rows are the first of all.
    values = wide.column(held[0][at])
    known = list(itertools.takewhile(lambda v: v is not None, values))
    if any(v is not None for v in values[len(known) :]) or not all(map(_is_number, known)):
        return False
    return all((x >= y if down else x <= y) or _same(x, y) for x, y in itertools.pairwise(known))


def _one_row(wide: _Answer, long: _Answer) -> bool:
    """One row of named numbers, and the same numbers in a column with nothing beside them to say which is which."""
    if len(wide.rows) != 1 or long.width != 1 or wide.width != len(long.rows) or wide.width < 2:
        return False
    across, down = list(wide.rows[0]), long.column(0)
    return all(map(_is_number, across)) and len({_order(v) for v in across}) > 1 and _same_values(across, down)
