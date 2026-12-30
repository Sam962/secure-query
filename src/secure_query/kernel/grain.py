"""Which rows fix which: the facts behind the join and repeated-row checks.

A join repeats rows when one row of a table meets several of another, and a total over the
repeated table then counts its values more than once. Whether that happens follows from a few
facts: a key fixes its row, an equality fixes each side by the other, a group key fixes its
group, `rn = 1` the row of its partition. A total is right when the row each value comes from
fixes the whole joined row: then no value is added twice.

`Facts` holds them for one SELECT and every subquery and CTE it reads. A node is a column, an
expression or a whole row of one source, named by the aliases that lead to it. What does not
follow from the facts counts as repeated: a shape this module does not know is refused.

An outer join keeps rows that have nothing on the other side, so a fact about a table that can
be left out holds only between rows that agree on whether it is there. That is a node too.
"""

from __future__ import annotations

from collections import Counter, defaultdict
from collections.abc import Iterable, Iterator
from itertools import islice, product
from types import SimpleNamespace
from typing import Any

from sqlglot import exp

from secure_query.kernel.catalog import Catalog
from secure_query.kernel.errors import ValidationError, sql_error

Path = tuple[str, ...]
Node = tuple[Path, str]
Origin = tuple[str, str, str]
"""What was done to a stored column, its table and its name: ("YEAR(§)", "Orders", "Day")."""

ROW, _HERE, _THERE = "*", "!", "?"  # a source's row, that it is there, whether it is there
_STORED = "§"
_ONLY = "side"  # what a side of a UNION ALL is called when looked at on its own
_MOST_RULES, _MOST_VALUES = 4000, 400  # past these, the rest of a query counts as unknown
# Repeating a row does not change these.
_UNMOVED = tuple(
    getattr(exp, name)
    for name in ("Min", "Max", "AnyValue", "ArgMin", "ArgMax", "ApproxDistinct", "LogicalAnd", "LogicalOr")
    if hasattr(exp, name)
)
_WRAPPERS = (exp.IgnoreNulls, exp.RespectNulls, exp.Filter)
COMPARES = (exp.EQ, exp.NEQ, exp.GT, exp.GTE, exp.LT, exp.LTE, exp.Between, exp.In, exp.Like, exp.ILike)


def conjuncts(node: exp.Expression | None) -> list[exp.Expression]:
    """The AND-ed conditions of a predicate."""
    if node is None:
        return []
    if isinstance(node, exp.And):
        return conjuncts(node.this) + conjuncts(node.expression)
    if isinstance(node, exp.Paren):
        return conjuncts(node.this)
    return [node]


def read_by(scope) -> list[tuple[str, object]]:
    """(alias, source) of each FROM and JOIN item, in order; a source is a table or a scope."""
    select = scope.expression
    from_ = select.args.get("from_") or select.args.get("from")
    items = [*([from_] if from_ is not None else []), *(select.args.get("joins") or [])]
    return [(item.this.alias_or_name, scope.sources.get(item.this.alias_or_name)) for item in items]


def aggregates(select: exp.Select) -> list[exp.AggFunc]:
    """The aggregates of this SELECT itself, window functions included."""
    return [a for a in select.find_all(exp.AggFunc) if a.find_ancestor(exp.Select) is select]


def window_of(agg: exp.Expression) -> exp.Window | None:
    """The window a function runs over, None for a plain aggregate."""
    while isinstance(agg.parent, _WRAPPERS) and agg.parent.this is agg:
        agg = agg.parent
    return agg.parent if isinstance(agg.parent, exp.Window) and agg.parent.this is agg else None


def _function(window: exp.Window) -> exp.Expression:
    """What runs over the window, without a FILTER or IGNORE NULLS around it."""
    what = window.this
    while isinstance(what, _WRAPPERS):
        what = what.this
    return what


def outputs(query: exp.Query) -> list[tuple[str, exp.Expression]]:
    return [(p.alias_or_name.lower(), p.unalias()) for p in query.selects]


def collapses(select: exp.Select) -> bool:
    """Its rows are groups or distinct values, not the rows of the tables it reads."""
    return bool(
        select.args.get("group")
        or select.args.get("distinct")
        or any(window_of(a) is None for a in aggregates(select))
    )


def _subtotals(query: exp.Expression | None) -> bool:
    """GROUP BY ROLLUP, CUBE or GROUPING SETS: some of its rows are totals of the others."""
    group = query.args.get("group") if isinstance(query, exp.Select) else None
    return group is not None and (
        any(isinstance(k, (exp.Rollup, exp.Cube, exp.GroupingSets)) for k in group.expressions)
        or any(group.args.get(name) for name in ("rollup", "cube", "grouping_sets", "totals"))
    )


def query_of(source: object) -> exp.Expression | None:
    """The query of a subquery or CTE; None for a table."""
    return None if isinstance(source, exp.Table) else getattr(source, "expression", None)


def _passes_rows(source: object) -> bool:
    """A subquery whose rows are the rows of the tables it reads."""
    query = query_of(source)
    return isinstance(query, exp.Select) and not collapses(query)


def _alone(source: object) -> SimpleNamespace:
    """The scope of a SELECT that reads only this source."""
    return SimpleNamespace(expression=exp.select("*").from_(_ONLY), sources={_ONLY: source}, subquery_scopes=[])


def _shifted(e: exp.Expression) -> exp.Column | None:
    """The column of `column + 1`: moved by a whole number, different values stay different."""
    if isinstance(e, (exp.Add, exp.Sub)) and isinstance(e.this, exp.Column):
        if isinstance(e.expression, exp.Literal) and e.expression.is_int:
            return e.this
    return None


def _leaves_out(join: exp.Join) -> tuple[bool, bool]:
    """Whether a row can lack the tables before this join, and the table it joins."""
    side = "" if join.kind in ("SEMI", "ANTI") else join.side
    return side in ("RIGHT", "FULL"), side in ("LEFT", "FULL")


def _compared(conditions: list[exp.Expression]) -> set[str]:
    """The tables whose column is compared: where the table is missing, that is never true."""
    sides = [e for c in conditions if isinstance(c, COMPARES) for e in (c.this, c.args.get("expression"))]
    return {join_column(e).table for e in sides if isinstance(join_column(e), exp.Column)}


class Facts:
    """What fixes what in one SELECT and in the subqueries and CTEs it reads."""

    def __init__(self, scope, catalog: Catalog, others: dict[int, Facts] | None = None) -> None:
        self.scope, self.catalog = scope, catalog
        self._others = others if others is not None else {}  # the parts of UNION ALLs, each worked out once
        self.tables = {t.name.lower(): t for t in catalog.tables}
        self.types = {(t.name.lower(), c.name.lower()): c.dtype for t in catalog.tables for c in t.columns}
        self.keys: dict[str, set[str]] = {}  # the one side of a join key names one row
        for jk in catalog.join_keys:
            self.keys.setdefault(jk.right_table.lower(), set()).add(jk.right_column.lower())
        self._rules: list[tuple[int, Node]] = []  # how many nodes each needs, and the one it fixes
        self._needed_by: dict[Node, list[int]] = defaultdict(list)
        self._needed_at: dict[Path, set[Node]] = defaultdict(set)
        self._always: list[Node] = []
        self._made: set[Node] = set()
        self._missing: set[Path] = set()  # the sources an outer join can leave out of a row
        self._once: dict[Path, bool] = {}
        self._adds: dict[tuple[Path, str, bool], bool | None] = {}
        self._origins: dict[tuple[int, str], frozenset[Origin] | None] = {}
        self._body(scope, ())

    # What fixes what

    def fixed(self, start: Iterable[Node], of: Path = ()) -> set[Node]:
        """Everything the start nodes fix, among the joined rows that have a row at `of`."""
        known: set[Node] = set()
        todo = [*start, *self._marks([of], _HERE), *self._always]
        waiting = [count for count, _ in self._rules]
        while todo:
            node = todo.pop()
            if node in known:
                continue
            known.add(node)
            if node[1] == ROW:  # a row fixes its columns
                todo += [n for n in self._needed_at.get(node[0], ()) if n[1] != _HERE]
            for i in self._needed_by.get(node, ()):
                waiting[i] -= 1
                if waiting[i] == 0:
                    todo.append(self._rules[i][1])
        return known

    @staticmethod
    def has(known: set[Node], node: Node) -> bool:
        return node in known or (node[1] != _HERE and (node[0], ROW) in known)

    def covers(self, start: Iterable[Node], of: Path) -> bool:
        """The start nodes fix the whole joined row, among those that have a row at `of`."""
        known = self.fixed(start, of)
        return all(self.has(known, row) for row in self._rows(self.scope, ()))

    def counted_once(self, at: Path) -> bool:
        """The row at `at` fixes the whole joined row: no value of it is repeated."""
        if at not in self._once:
            self._once[at] = self.covers([(at, ROW)], at)
        return self._once[at]

    def rows_once(self, scope=None, path: Path = ()) -> bool:
        """Some table's rows each appear once, so the number of rows counts something."""
        leaves = islice(self._leaves(scope or self.scope, path), _MOST_VALUES)
        return any(self.counted_once(at) for at in leaves)

    def one_row_per(self, alias: str, others: Iterable[str]) -> bool:
        """At most one row of `alias` meets each row of the others."""
        rows = [((a,), ROW) for a in others]
        known = self.fixed([*rows, *self._marks([(alias,), *(at for at, _ in rows)], _HERE)])
        return self.has(known, ((alias,), ROW))

    # Collecting the facts

    def _marks(self, paths: Iterable[Path], mark: str) -> set[Node]:
        """That these sources are there, or whether they are, where an outer join can leave them out."""
        return {(p[:i], mark) for p in paths for i in range(1, len(p) + 1) if p[:i] in self._missing}

    def _rule(self, needs: Iterable[Node], gives: Node) -> None:
        """What fixes what. With no needs it is the same for every row that has the source at all."""
        needs, (at, what) = frozenset(needs), gives
        if not needs:
            needs = self._marks([at[:-1]], what) if what in (_HERE, _THERE) else self._marks([at], _THERE)
        if not needs:
            self._always.append(gives)
        for node in needs:
            self._needed_by[node].append(len(self._rules))
            self._needed_at[node[0]].add(node)
        self._rules.append((len(needs), gives))

    def _link(self, one: Node, other: Node) -> None:
        self._rule([one], other)
        self._rule([other], one)

    @staticmethod
    def _rows(scope, path: Path) -> list[Node]:
        """The rows a joined row is made of: a semi or anti join adds none."""
        joins = scope.expression.args.get("joins") or []
        filters = {j.this.alias_or_name for j in joins if j.kind in ("SEMI", "ANTI")}
        return [((*path, alias), ROW) for alias, _ in read_by(scope) if alias not in filters]

    def _body(self, scope, path: Path) -> None:
        """The facts of a SELECT's tables, joins and conditions."""
        select, sources = scope.expression, read_by(scope)
        joins = select.args.get("joins") or []
        at = [(*path, alias) for alias, _ in sources]
        for i, join in enumerate(joins, 1):
            before_out, own_out = _leaves_out(join)
            for p in (at[:i] if before_out else []) + (at[i : i + 1] if own_out else []):
                self._missing.add(p)
                self._rule([(p, _HERE)], (p, _THERE))
        for p, (_, source) in zip(at, sources):
            if isinstance(source, exp.Table):
                for key in self.keys.get(source.name.lower(), ()):
                    self._rule([(p, key)], (p, ROW))
                table = self.tables.get(source.name.lower())
                if table is not None and table.snapshot:  # one row a day for each
                    names = [table.snapshot.date, *table.snapshot.per]
                    self._rule([(p, name.lower()) for name in names], (p, ROW))
                if table is not None and table.key:
                    self._rule([(p, name.lower()) for name in table.key], (p, ROW))
            elif source is not None:
                self._derived(source, p)
        joined, rows = ((*path, ""), ROW), self._rows(scope, path)
        self._rule(rows, joined)
        for row in rows:
            self._rule([joined], row)
        clauses = [select.args.get(name) for name in ("where", "having", "qualify")]
        conditions = [c for clause in clauses if clause is not None for c in conjuncts(clause.this)]
        for p in {(*path, alias) for alias in _compared(conditions)} & self._missing:
            self._rule([], (p, _HERE))
            self._rule([], (p, _THERE))
        for condition in conditions:
            self._member(condition, scope, path)
            for by, gives in self._pairs(condition, scope):
                self._rule([self.node(by, scope, path)], self.node(gives, scope, path))
        for i, join in enumerate(joins, 1):
            if join.args.get("on") is not None and join.kind != "ANTI":
                together = not any(any(_leaves_out(j)) for j in joins[: i - 1])
                self._on(join, scope, path, at[:i], at[i], together)

    def _on(self, join: exp.Join, scope, path: Path, left: list[Path], right: Path, together: bool) -> None:
        """The facts of a join's ON, about each side from the other.

        An outer join keeps a row that matches nothing, beside an empty other side. Whether a row
        found a match depends on all that the ON reads of it. Where it did, the ON holds.
        `together`: the tables before the join are all there or all missing.
        """
        conditions, reads = conjuncts(join.args["on"]), self._reads(join.args["on"], scope, path)
        if reads is None:
            return
        left_out, right_out = _leaves_out(join)
        if not (left_out or right_out):
            for condition in conditions:
                self._member(condition, scope, path)
        pairs = [pair for c in conditions for pair in self._pairs(c, scope)]
        compared = {right, *((*path, alias) for alias in _compared(conditions))}
        for these, those, these_out, those_out in (
            (left, [right], left_out, right_out),
            ([right], left, right_out, left_out),
        ):
            here = self._marks(these, _HERE) if these_out else set()
            read = {n for n in reads if n[0] in these} | self._marks(these, _THERE) | here
            for p in self._missing.intersection(those):
                if together or p == right:
                    self._rule(read, (p, _THERE))
                if not those_out and (together or p in compared):
                    for q in these:
                        self._rule(self._marks([q], _HERE), (p, _HERE))
            for by, gives in pairs:
                of = {(*path, c.table) for c in gives.find_all(exp.Column)}
                if of and of <= set(those):
                    needs = [self.node(by, scope, path), *self._marks(of, _THERE), *here]
                    self._rule(needs, self.node(gives, scope, path))

    def _pairs(self, condition: exp.Expression, scope) -> list[tuple[exp.Expression, exp.Expression]]:
        """(by, gives): what an equality fixes, each side by the other."""
        if isinstance(condition, exp.EQ):
            one, other = condition.this, condition.expression
        elif isinstance(condition, exp.In) and len(condition.expressions) == 1:
            one, other = condition.this, condition.expressions[0]
        else:
            return []
        # '01' and '1' are both 1: a number does not fix the text that is read as one.
        return [
            (by, gives)
            for by, gives in ((one, other), (other, one))
            if not (self.kind(gives, scope) == "str" and self.kind(by, scope) in ("int", "float"))
        ]

    def _member(self, condition: exp.Expression, scope, path: Path) -> None:
        """`x IN (SELECT ...)`: x is a value of some row of the subquery, whose facts then hold."""
        if not isinstance(condition, exp.In) or condition.args.get("query") is None:
            return
        inner = self._scope_of(condition.args["query"], scope)
        if inner is None:
            return
        at = (*path, f"\0{len(self._made)}")  # that row, under a name no alias has
        self._made.add((at, ROW))
        self._derived(inner, at)
        members = condition.this.expressions if isinstance(condition.this, exp.Tuple) else [condition.this]
        for member, (name, value) in zip(members, outputs(inner.expression)):
            kinds = {self.kind(member, scope), self.kind(value, inner)}
            if not ("str" in kinds and kinds & {"int", "float"}):
                self._link(self.node(member, scope, path), (at, name))

    def _derived(self, scope, at: Path) -> None:
        """The facts of a subquery's or CTE's rows, as the SELECT that reads it sees them."""
        body, row = scope.expression, (at, ROW)
        if not isinstance(body, exp.Query) or scope.external_columns or len(self._rules) > _MOST_RULES:
            return  # with columns from outside (LATERAL), its rows change with the row beside it
        limit = body.args.get("limit")
        if isinstance(limit, exp.Limit) and limit.expression.name == "1":
            if not any(v for k, v in limit.args.items() if k not in ("expression", "offset")):  # LIMIT 1 BY k
                self._rule([], row)
        shown = outputs(body)
        if isinstance(body, exp.SetOperation):
            if body.args.get("distinct"):
                self._rule([(at, name) for name, _ in shown], row)
            return
        if not isinstance(body, exp.Select):
            return
        self._body(scope, at)
        named = Counter(name for name, _ in shown)
        for name, value in shown:
            if named[name] == 1:
                self._link((at, name), self.node(value, scope, at))
        if not collapses(body):
            self._link(row, ((*at, ""), ROW))
            return
        keys = self.group(scope, at)
        if keys is None:
            return
        self._rule(keys, row)
        for key in keys:
            self._rule([row], key)
        for name, value in shown:
            if isinstance(value, (exp.Max, exp.Min)) and isinstance(value.this, exp.Column):
                # The last day of each quarter names the quarter: a day is in one only.
                picked = self.fixed([self.node(value.this, scope, at)], (*at, value.this.table))
                if all(self.has(picked, key) for key in keys):
                    self._rule([(at, name)], row)

    def group(self, scope, path: Path) -> list[Node] | None:
        """What names one row of a SELECT that collapses rows; None when that is not known."""
        distinct = scope.expression.args.get("distinct")
        if distinct is not None:
            return None if distinct.args.get("on") else [(path, name) for name, _ in outputs(scope.expression)]
        return self.group_keys(scope, path)

    def group_keys(self, scope, path: Path) -> list[Node] | None:
        """What names one group of a SELECT; None when some of its rows are subtotals."""
        select = scope.expression
        group = select.args.get("group")
        if group is None:
            return []  # one row
        keys = group.expressions
        if group.args.get("all"):  # each output, or what one reads outside its aggregates
            values = [value for _, value in outputs(select)]
            keys = [value for value in values if not value.find(exp.AggFunc)]
            columns = [c for value in values if value.find(exp.AggFunc) for c in value.find_all(exp.Column)]
            keys += [c for c in columns if c.find_ancestor(exp.AggFunc, exp.Query) is select]
        return None if _subtotals(select) else [self.node(k, scope, path) for k in keys]

    def node(self, e: exp.Expression, scope, path: Path) -> Node:
        """The node of an expression in a SELECT, with the facts that come with it."""
        e = e.unnest()
        if isinstance(e, exp.Column) and e.table in {alias for alias, _ in read_by(scope)}:
            return (*path, e.table), e.name.lower()
        made = (*path, ""), e.sql()
        if made not in self._made:
            self._made.add(made)
            if isinstance(e, exp.Window):
                self._window(e, made, scope, path)
            elif (reads := self._reads(e, scope, path)) is not None:
                self._rule(reads, made)
                if (column := self._read_back(e, scope)) is not None:
                    self._rule([made], self.node(column, scope, path))
        return made

    def _read_back(self, e: exp.Expression, scope) -> exp.Expression | None:
        """The column behind `column + 1` or a key written as text: its different values stay different."""
        if (column := _shifted(e)) is not None:
            return column if self.kind(column, scope) not in ("str", "float") else None
        if (column := join_column(e)) is e:
            return None
        stored, text = self.kind(column, scope), e.to.is_type(*exp.DataType.TEXT_TYPES)
        return column if (stored == "str" and text) or (stored == "int" and not e.to.is_type(_T.INT)) else None

    def _window(self, e: exp.Window, made: Node, scope, path: Path) -> None:
        partition = [self.node(p, scope, path) for p in e.args.get("partition_by") or []]
        order, what = e.args.get("order"), _function(e)
        if isinstance(what, exp.RowNumber):
            row = (path, ROW) if collapses(scope.expression) else ((*path, ""), ROW)
            self._rule([*partition, made], row)
        elif isinstance(what, (exp.Rank, exp.DenseRank)) and order is not None:
            for key in order.expressions:  # the rows of one rank tie on what they are ranked by
                self._rule([*partition, made], self.node(key.this, scope, path))
        elif not e.args.get("spec") and (
            isinstance(e.this, exp.FirstValue)  # ignoring nulls, it can change along the partition
            or (order is None and isinstance(what, (exp.Max, exp.Min, exp.Sum, exp.Avg, exp.Count)))
        ):
            self._rule(partition, made)  # one value for the whole partition

    def _reads(self, e: exp.Expression, scope, path: Path) -> list[Node] | None:
        """The columns of this SELECT an expression is worked out from; None when it is not only that."""
        here = {alias for alias, _ in read_by(scope)}
        out: list[Node] = []
        for n in e.walk(prune=lambda n: isinstance(n, exp.Query)):
            if isinstance(n, exp.Query):
                inner = self._scope_of(n, scope)
                if inner is None:
                    return None
                columns = inner.external_columns
            elif isinstance(n, (exp.AggFunc, exp.Window, exp.Rand, exp.Randn, exp.Uuid)):
                return None
            else:
                columns = [n] if isinstance(n, exp.Column) else []
            for c in columns:
                if not c.table:
                    return None
                if c.table in here:  # any other is a column of an outer query: one value here
                    out.append(((*path, c.table), c.name.lower()))
        return out

    @staticmethod
    def _scope_of(query: exp.Expression, scope):
        return next((s for s in scope.subquery_scopes if s.expression is query.unnest()), None)

    # What a value is made of

    def adds_once(self, e: exp.Expression, scope=None, path: Path = (), count: bool = False) -> bool | None:
        """Whether adding `e` over the joined rows counts each value once; None when it reads none.

        Both sides of a sum have to. One side of a product is enough: quantity * price is one
        amount per quantity, however often the price is repeated. With a `path`, `e` is worked
        out in the subquery there. `count`: its rows are counted, not its values added.
        """
        scope, count = scope or self.scope, count or isinstance(e, exp.Count)
        if path and collapses(scope.expression):  # a group has one total, and is one row to count
            if (isinstance(e, exp.AggFunc) and window_of(e) is None) or (count and isinstance(e, exp.Column)):
                return self.counted_once(path)
        if isinstance(e, exp.Column):
            source, asked = dict(read_by(scope)).get(e.table), ((*path, e.table), e.name.lower(), count)
            if source is None:
                return None  # a column of an outer query: one value here
            if asked not in self._adds:
                self._adds[asked] = False
                if len(self._adds) <= _MOST_VALUES:
                    self._adds[asked] = self._column_adds_once(*asked, source)
            return self._adds[asked]
        if isinstance(e, exp.Query):  # a total worked out for each row belongs to what it was asked by
            reads, total = self._reads(e, scope, path), e.unnest().selects[0].find(exp.Sum, exp.Count)
            return self.covers(reads, path) if reads and total else None
        if isinstance(e, exp.CountIf):
            return None
        if isinstance(e, exp.Case):  # a condition selects rows; the values decide
            parts = [*(i.args.get("true") for i in e.args["ifs"]), e.args.get("default")]
        elif isinstance(e, exp.If):
            parts = [e.args.get("true"), e.args.get("false")]
        elif isinstance(e, exp.Window):
            if isinstance(_function(e), (exp.Sum, exp.Count)) and not e.args.get("order"):  # its partition's total
                partition = e.args.get("partition_by") or []
                return self.covers([self.node(p, scope, path) for p in partition], path)
            parts = [e.this]
        elif isinstance(e, exp.Filter):
            parts = [e.this]
        else:
            parts = list(e.iter_expressions())
        found = [once for p in parts if p is not None and (once := self.adds_once(p, scope, path, count)) is not None]
        if not found:
            return None
        return any(found) if isinstance(e, (exp.Mul, exp.Div)) else all(found)

    def _column_adds_once(self, at: Path, name: str, count: bool, source: object) -> bool:
        query = query_of(source)
        if _subtotals(query):
            return False
        if isinstance(query, exp.Select):
            found = [self.adds_once(value, source, at, count) for n, value in outputs(query) if n == name]
            if None in found:  # it reads nothing: one for each row
                found.append(self.rows_once(source, at) if _passes_rows(source) else self.counted_once(at))
            return False not in found
        for side, part in zip(getattr(source, "set_operation_scopes", ()), self._parts(source)):
            place = [n for n, _ in outputs(query)].index(name)
            if not part.adds_once(exp.column(outputs(side.expression)[place][0], _ONLY), count=count):
                return False
        return self.counted_once(at)

    def _leaves(self, scope, path: Path) -> Iterator[Path]:
        """The tables and groups whose rows this SELECT's rows are made of."""
        for at, _ in self._rows(scope, path):
            source = scope.sources.get(at[-1])
            if _passes_rows(source):
                yield from self._leaves(source, at)
            elif not _subtotals(query_of(source)) and all(part.rows_once() for part in self._parts(source)):
                yield at

    def _parts(self, source: Any) -> list[Facts]:
        """The sides of a UNION ALL, each on its own."""
        query = query_of(source)
        if not isinstance(query, exp.SetOperation) or query.args.get("distinct"):
            return []
        for side in source.set_operation_scopes:
            if id(side) not in self._others:
                self._others[id(side)] = Facts(_alone(side), self.catalog, self._others)
        return [self._others[id(side)] for side in source.set_operation_scopes]

    def kind(self, e: exp.Expression, scope=None) -> str | None:
        """The type a side of an equality is compared as; None when that is not known."""
        e = e.unnest()
        if isinstance(e, exp.Literal):
            return "str" if e.is_string else "int"
        if isinstance(e, exp.Cast):
            numeric = "int" if e.to.is_type(*exp.DataType.NUMERIC_TYPES) else None
            return "str" if e.to.is_type(*exp.DataType.TEXT_TYPES) else numeric
        kinds = {
            self.types.get((table.lower(), column.lower())) if shape == _STORED else None
            for shape, table, column in self.origin(e, scope) or ()
        }
        return kinds.pop() if len(kinds) == 1 else None

    def origin(self, e: exp.Expression, scope=None) -> frozenset[Origin] | None:
        """The stored columns an expression's values come from and what was done to them."""
        scope, e = scope or self.scope, e.unnest()
        if isinstance(e, exp.Column):
            source = scope.sources.get(e.table)
            if isinstance(source, exp.Table):
                table = self.tables.get(source.name.lower())
                return frozenset({(_STORED, table.name, e.name)}) if table is not None else None
            if source is None:
                return None
            asked = id(source), e.name.lower()
            if asked not in self._origins:
                self._origins[asked] = self._output_origin(source, asked[1])
            return self._origins[asked]
        if isinstance(e, (exp.Max, exp.Min, exp.AnyValue)):  # one of the stored values, picked
            return self.origin(e.this, scope)
        columns = list(e.find_all(exp.Column))
        if len({c.sql() for c in columns}) != 1 or e.find(exp.Window, exp.Query, exp.Distinct):
            return None
        inner = self.origin(columns[0], scope)
        if inner is None:
            return None
        done = e.transform(lambda n: exp.var(_STORED) if isinstance(n, exp.Column) else n).sql()
        return frozenset((done.replace(_STORED, shape), table, column) for shape, table, column in inner)

    def _output_origin(self, source, name: str) -> frozenset[Origin] | None:
        body = source.expression
        if isinstance(body, exp.SetOperation):
            at = [n for n, _ in outputs(body)].index(name)
            sides = [
                self._output_origin(side, outputs(side.expression)[at][0]) for side in source.set_operation_scopes
            ]
            known = [side for side in sides if side is not None]
            return frozenset().union(*known) if known and len(known) == len(sides) else None
        if not isinstance(body, exp.Select):
            return None
        value = dict(outputs(body)).get(name)
        return self.origin(value, source) if value is not None else None


def repeated_rows(facts: Facts) -> list[ValidationError]:
    """Aggregates over rows that a one-to-many join repeats are inflated.

    COUNT(*) needs some table whose rows each appear once. COUNT(DISTINCT), MIN and MAX do not
    change when a row is repeated.
    """
    select = facts.scope.expression
    if facts.catalog.allow_any_join and not facts.catalog.join_keys:
        return []  # development only: without keys nothing can be known
    if not list(read_by(facts.scope)):
        return []  # no FROM: one row, and nothing to repeat
    errors = []
    for agg in aggregates(select):
        if isinstance(agg, _UNMOVED) or isinstance(agg.this, exp.Distinct):
            continue
        once = facts.adds_once(agg)
        if facts.rows_once() if once is None else once:
            continue
        if not select.args.get("joins"):
            alias = next(alias for alias, _ in read_by(facts.scope))
            return [
                sql_error(
                    "sql.fan_out",
                    f"aggregate over {alias} would be inflated: that subquery joins tables. "
                    "Pre-aggregate inside the subquery, or aggregate the base tables directly",
                )
            ]
        errors.append(
            sql_error(
                "sql.fan_out",
                f"{agg.sql()} would be inflated: a one-to-many join repeats its rows. "
                "Aggregate the many-side table, pre-aggregate in a subquery, or use "
                "COUNT(DISTINCT ...) / MIN / MAX",
            )
        )
    return errors


# Which joins are allowed


def join_errors(facts: Facts) -> list[ValidationError]:
    """Every JOIN ON is AND-ed equalities on an approved key, on one stored column compared with
    itself (two lines of one order), or on one worked-out value compared with itself where one
    side has a single row for it (this year's total beside last year's). Two columns no key
    relates are never compared.
    """
    errors: list[ValidationError] = []
    select, before = facts.scope.expression, [alias for alias, _ in read_by(facts.scope)[:1]]
    if any(join.parent is not select for join in facts.scope.find_all(exp.Join)):
        return [sql_error("sql.join", "joins inside parentheses are not allowed; write FROM a JOIN b ON ... JOIN c ON ...")]
    for join in select.args.get("joins") or []:
        errors.extend(_join_errors(facts, join, before))
        before.append(join.this.alias_or_name)
    return errors


def _join_errors(facts: Facts, join: exp.Join, before: list[str]) -> list[ValidationError]:
    catalog, new, on = facts.catalog, join.this.alias_or_name, join.args.get("on")
    if on is None:
        if join.args.get("using"):
            return [sql_error("sql.join", "JOIN ... USING is not allowed; use ON a.key = b.key")]
        single = facts.fixed([])
        if facts.has(single, ((new,), ROW)):
            return []  # one row: pairing with it repeats nothing
        if new in {c.table for c in facts.scope.columns} and all(facts.has(single, ((a,), ROW)) for a in before):
            return []  # the same pair, written the other way round
        return [sql_error("sql.cross_join", "cross joins are not allowed")]
    conditions = conjuncts(on)
    if any(c.find(exp.Or, exp.Not) for c in conditions):
        # `ON a.k = b.k OR TRUE` contains an approved equality but joins every row.
        return [sql_error("sql.join", "JOIN ... ON must be equalities combined with AND (no OR / NOT)")]
    wrong: list[ValidationError] = []  # refused whatever the other conditions are
    doubts: list[ValidationError] = []  # refused unless another condition settles the join
    keyed = matched = False
    for eq in (c for c in conditions if isinstance(c, exp.EQ)):
        left, right = join_column(eq.this), join_column(eq.expression)
        plain = isinstance(left, exp.Column) and isinstance(right, exp.Column)
        if not plain:
            left, right = _shifted(eq.this) or eq.this, _shifted(eq.expression) or eq.expression
        tables = [{c.table for c in side.find_all(exp.Column)} for side in (left, right)]
        if not all(tables) or tables[0] & tables[1]:
            continue  # a constant, or an equality inside one table: it connects nothing
        if plain and catalog.allow_any_join:
            keyed = True
            continue
        ls, rs = facts.origin(left), facts.origin(right)
        if ls is None or rs is None:
            if plain:
                doubts.append(
                    sql_error(
                        "sql.join_unknown_grain",
                        f"cannot verify join key {eq.sql()} against the catalog "
                        "(derived table of unknown grain); join base tables on an approved key",
                    )
                )
            continue
        pairs = list(product(sorted(ls), sorted(rs)))
        if plain and all(a[0] == b[0] == _STORED and join_allowed(catalog, *a[1:], *b[1:]) for a, b in pairs):
            for (_, lt, lc), (_, rt, rc) in pairs:
                if not _compares_keys(facts, eq, (lt, lc), (rt, rc)):
                    wrong.append(
                        sql_error(
                            "sql.join_cast",
                            f"{eq.sql()} is not the key {lt}.{lc} = {rt}.{rc}: compared that way, different "
                            "keys can become one. Compare the key columns as stored, or write the number side as text",
                        )
                    )
            keyed = True
            continue
        same = all(
            a[0] == b[0]
            and (
                _lower(a[1:]) == _lower(b[1:])
                or join_allowed(catalog, *a[1:], *b[1:])
                or (a[0] == _STORED and _periods(catalog, a[1:], b[1:]))
            )
            for a, b in pairs
        )
        cast = plain and (left is not eq.this or right is not eq.expression)
        if same and not cast:
            matched = True
        if plain:
            (one, lt, lc), (other, rt, rc) = pairs[0]
            message = f"{lt}.{lc} = {rt}.{rc} is not an approved join key"
            if one != other:
                message = (
                    f"{one.replace(_STORED, f'{lt}.{lc}')} = {other.replace(_STORED, f'{rt}.{rc}')} compares a "
                    "worked-out value with another; work out both sides the same way"
                )
            (doubts if same and not cast else wrong).append(sql_error("sql.join_not_allowed", message))
    if keyed or wrong:
        return wrong if keyed else wrong + doubts
    if matched and (facts.one_row_per(new, before) or any(facts.one_row_per(a, [new]) for a in before)):
        return []
    return doubts or [sql_error("sql.join", "each JOIN needs an equality on an approved join key")]


def _lower(names: tuple[str, ...]) -> tuple[str, ...]:
    return tuple(n.lower() for n in names)


# A key stored as a number in one table and as text in the other is compared through a cast
# (Postgres requires one; DuckDB, SQLite and Databricks read the text as a number without
# one): CAST(a.k AS VARCHAR) = b.k is still the key a.k = b.k. Only targets
# that keep every value whole: CHAR, VARCHAR(n), BIT or a small integer can cut or wrap
# values (Postgres reads CHAR as CHAR(1); Databricks reads INT8 as TINYINT, BIT as BOOLEAN).
_T = exp.DataType.Type
_KEY_CASTS = (_T.INT, _T.BIGINT, _T.INT128, _T.TEXT, _T.VARCHAR, _T.NVARCHAR)


def join_column(node: exp.Expression) -> exp.Expression:
    """A join side's column, seen through a cast of it to a whole integer or text type."""
    if (
        isinstance(node, exp.Cast)
        and isinstance(node.this, exp.Column)
        and node.to.is_type(*_KEY_CASTS)
        and not node.to.expressions  # VARCHAR(1) cuts values
    ):
        return node.this
    return node


def _compares_keys(facts: Facts, eq: exp.EQ, left: tuple[str, str], right: tuple[str, str]) -> bool:
    """The equality compares the key so that different keys stay different.

    Each side is compared as its cast writes it, else as stored. An integer written as text,
    or text as text, stays itself; an integer cast to 32-bit INT can wrap where overflow is
    not an error. Text read as a number, by a cast or by the engine because the other side is
    a number, merges '01', '1' and '1.0' (DuckDB rounds '1.5' to 2), so it is the key only on
    the many side: the one side has to stay unique, or each row joins several. Rounding a
    float or cutting a timestamp joins rows the key does not.
    """
    compared = {facts.kind(eq.this), facts.kind(eq.expression)}
    for side, (table, column) in ((eq.this, left), (eq.expression, right)):
        stored = facts.types.get((table.lower(), column.lower()))
        if isinstance(side, exp.Cast) and (
            stored not in ("str", "int") or (stored == "int" and side.to.is_type(_T.INT))
        ):
            return False
        one_side = column.lower() in facts.keys.get(table.lower(), ())
        if stored == "str" and one_side and compared & {"int", "float"}:
            return False
    return True


def join_allowed(catalog: Catalog, lt: str, lc: str, rt: str, rc: str) -> bool:
    key = {(lt.lower(), lc.lower()), (rt.lower(), rc.lower())}
    if len(key) == 1:
        return True  # one column of a table with itself: two lines of one order, two people with one manager
    return _siblings(catalog, lt, lc, rt, rc) or any(
        {(jk.left_table.lower(), jk.left_column.lower()), (jk.right_table.lower(), jk.right_column.lower())}
        == key
        for jk in catalog.join_keys
    )


def _periods(catalog: Catalog, one: tuple[str, ...], other: tuple[str, ...]) -> bool:
    """Both columns say which period their row is about: this year's flights beside this year's passengers.

    It never makes a join by itself: many rows share a period, so another condition has to be a key,
    or one side has a single row for each period."""
    periods = {(t.name.lower(), t.period.lower()) for t in catalog.tables if t.period}
    return _lower(one) in periods and _lower(other) in periods


def _siblings(catalog: Catalog, lt: str, lc: str, rt: str, rc: str) -> bool:
    """Both columns point at the same approved key (a.parent_id = b.parent_id): a join
    of two many sides through their shared parent, many-to-many in both directions."""

    def parents(table: str, column: str) -> set[tuple[str, str]]:
        return {
            (jk.right_table.lower(), jk.right_column.lower())
            for jk in catalog.join_keys
            if jk.left_table.lower() == table.lower() and jk.left_column.lower() == column.lower()
        }

    return (lt.lower(), lc.lower()) != (rt.lower(), rc.lower()) and bool(parents(lt, lc) & parents(rt, rc))
