"""Random queries over random small tables: does a served query ever add a row up twice?

`python -m tests.random_queries 0 30000` tries 30,000 of them, and with `keyed` after it over tables
whose rows two columns name together. Each query is written once with
marks: `<< >>` around a subquery, whose rows the truth query numbers, `{{ }}` around what only
the truth query has and `[[ ]]` around what only the tested one has. The truth query counts the
rows a value comes from, and the same rows once each: if the two differ, the total counted some
value twice.
"""

from __future__ import annotations

import random
import re
import sys
from collections import Counter
from typing import NamedTuple

import duckdb

from secure_query.kernel.catalog import Catalog, ColumnSpec, JoinKey, TableSpec
from secure_query.kernel.sql_validate import SqlValidationFailed, validate_sql

# table -> column -> what its values mean; columns that mean the same get compared
TABLES = {
    "cust": {"id": "cust", "city": "city", "score": "number"},
    "ord": {"id": "ord", "cust_id": "cust", "day": "day", "flag": "flag", "x": "number"},
    "item": {"ord_id": "ord", "prod_id": "prod", "q": "number"},
    "prod": {"id": "prod", "cat": "cat", "price": "number"},
    "snap": {"cust_id": "cust", "day": "snap day", "lvl": "number"},
}
KEYS = [
    ("ord", "cust_id", "cust", "id"),
    ("item", "ord_id", "ord", "id"),
    ("item", "prod_id", "prod", "id"),
    ("snap", "cust_id", "cust", "id"),
]
_Name = str.capitalize  # the catalog spells names with a capital, the queries do not
CATALOG = Catalog(
    tenant_id="t",
    tables=[
        TableSpec(name=_Name(t), columns=[ColumnSpec(name=_Name(c), dtype="int") for c in [*columns, "rid"]])
        for t, columns in TABLES.items()
    ],
    join_keys=[
        JoinKey(left_table=_Name(a), left_column=_Name(b), right_table=_Name(c), right_column=_Name(d))
        for a, b, c, d in KEYS
    ],
)
PAIRS = {"snap": ["cust_id", "day"], "item": ["ord_id", "prod_id"]}
"""Keyed: the columns that together name one row. `ord` and `snap` then hold the same kind of day, their period."""
KEYED = CATALOG.model_copy(
    update={
        "tables": [
            t.model_copy(
                update={
                    "key": [_Name(c) for c in PAIRS.get(t.name.lower(), [])],
                    "period": "Day" if t.name in ("Ord", "Snap") else None,
                }
            )
            for t in CATALOG.tables
        ]
    }
)
_NOT_COMPARED = ("number", "place", "other")


class Col(NamedTuple):
    sql: str
    means: str
    row: str | None
    """The column that names the row its value comes from; None for the subquery's own row."""
    stored: tuple[str, str] | None = None


def hidden(rows: list[tuple[str, str]], plus: int = 0) -> str:
    """Columns only the truth query has: the row each value comes from."""
    return "{{" + "".join(f"{row} + {plus} AS {name}, " for row, name in rows) + "}}"


def database(rng: random.Random, keyed: bool = False) -> duckdb.DuckDBPyConnection:
    """A few rows per table, with repeated and missing values; keyed, no pair of PAIRS twice."""
    con = duckdb.connect()
    con.execute("PRAGMA disable_optimizer")  # DuckDB 2.0.0's returns wrong rows for some of these queries
    unique = {(table, column) for _, _, table, column in KEYS}
    for t, columns in TABLES.items():
        con.execute(f"CREATE TABLE {t} ({', '.join(f'{c} INT' for c in [*columns, 'rid'])})")
        had = set()
        for i in range(1, (rng.randint(2, 4) if t in ("cust", "prod") else rng.randint(3, 8)) + 1):
            row = [
                i if (t, c) in unique else None if rng.random() < 0.12 else rng.randint(1, 3) for c in columns
            ]
            if keyed and t in PAIRS:
                pair = tuple(row[list(columns).index(c)] for c in PAIRS[t])
                if pair in had:
                    continue
                had.add(pair)
            con.execute(f"INSERT INTO {t} VALUES ({', '.join('?' * (len(row) + 1))})", [*row, i])
    return con


class Writer:
    """Writes one random query."""

    def __init__(self, rng: random.Random, keyed: bool = False) -> None:
        self.same = {"snap day": "day"} if keyed else {}
        self.rng, self.n, self.unions, self.outer = rng, 0, 0, []

    def name(self, prefix: str) -> str:
        self.n += 1
        return f"{prefix}{self.n}"

    def chance(self, p: float) -> bool:
        return self.rng.random() < p

    def pick(self, options: dict[str, float]) -> str:
        return self.rng.choices(list(options), list(options.values()))[0]

    def some(self, items: list, *counts: int) -> list:
        return self.rng.sample(items, min(len(items), self.rng.choice(counts)))

    def source(self, depth: int) -> tuple[str, list[Col]]:
        """A table or a subquery to read from, and its columns."""
        a = self.name("a")
        if depth == 0 or self.chance(0.45):
            t = self.rng.choice(list(TABLES))
            return f"{t} AS {a}", [Col(f"{a}.{c}", self.same.get(m, m), f"{a}.rid", (t, c)) for c, m in TABLES[t].items()]
        body, outputs = self.subquery(depth - 1)
        return f"<<{body}>> AS {a}", [c._replace(sql=f"{a}.{c.sql}", row=f"{a}.{c.row or 'rid'}") for c in outputs]

    def rows(self, depth: int, most: int) -> tuple[str, list[Col]]:
        """FROM ... WHERE ..., and the columns it offers."""
        r = self.rng
        text, columns = self.source(depth)
        for _ in range(min(most, r.choices([0, 1, 2], [3, 5, 2])[0])):
            for _ in range(8):  # mostly something with a column to compare
                other, new = self.source(depth)
                pairs = [(a, b) for a in columns for b in new if a.means == b.means not in _NOT_COMPARED]
                if pairs or self.chance(0.03):
                    break
            join = self.pick({"JOIN": 50, "LEFT JOIN": 30, "RIGHT JOIN": 5, "FULL JOIN": 6, "CROSS JOIN": 6, "SEMI JOIN": 2, "ANTI JOIN": 1})
            if join == "CROSS JOIN":
                text, columns = f"{text} CROSS JOIN {other}", columns + new
                continue
            compared = self.some(pairs, 1, 1, 1, 2) or [(r.choice(columns), r.choice(new))]
            on = [f"{a.sql} = {b.sql}" for a, b in compared]
            told = [c for pair in compared for c in pair]
            for side in (new, columns):
                place = [c for c in side if c.means == "place"]
                if place and self.chance(0.7):
                    on.append(f"{place[0].sql} = 1")
                elif self.chance(0.25 if join == "JOIN" else 0.4):
                    told.append(r.choice(side))
                    on.append(self.condition(told[-1:]))
            r.shuffle(on)
            text += f" {join} {other} ON {' AND '.join(on)}"
            if join not in ("SEMI JOIN", "ANTI JOIN"):
                columns = columns + new
            if join in ("LEFT JOIN", "RIGHT JOIN", "FULL JOIN"):
                self.outer = told  # what an outer join says little about: good columns to group by
        where = [f"{c.sql} = 1" for c in columns if c.means == "place" and self.chance(0.5)]
        where += [self.condition(columns) for _ in range(r.choices([0, 1, 2], [6, 3, 1])[0])]
        return text + (f" WHERE {' AND '.join(where)}" if where else ""), columns

    def condition(self, columns: list[Col]) -> str:
        r, c = self.rng, self.rng.choice(columns)
        kind = self.pick({"=": 6, ">": 1, "<>": 1, "in": 1, "null": 1, "same": 2, "scalar": 2, "subquery": 3})
        same = [d for d in columns if d.means == c.means and d is not c]
        if kind == "same" and same:
            return f"{c.sql} = {r.choice(same).sql}"
        if kind in ("scalar", "subquery") and c.stored:
            (table, column), u = c.stored, self.name("u")
            picked = f"SELECT {r.choice(['MAX', 'MIN'])}({u}.{column}) AS v FROM {table} AS {u}"
            if kind == "scalar":
                return f"{c.sql} = ({picked})"
            by = r.choice([f"{u}.{column} % 2", *(f"{u}.{other}" for other in TABLES[table] if other != column)])
            return f"{c.sql} IN ({picked} GROUP BY {by})"
        value = r.randint(1, 3)
        return {
            "in": f"{c.sql} IN ({value})",
            "null": f"{c.sql} IS NULL",
            ">": f"{c.sql} > {value - 1}",
            "<>": f"{c.sql} <> {value}",
        }.get(kind, f"{c.sql} = {value}")

    def subquery(self, depth: int) -> tuple[str, list[Col]]:
        """A SELECT and its outputs."""
        r = self.rng
        kind = self.pick({"group": 6, "distinct": 2, "place": 4, "one": 1, "rows": 4, "window": 2, "limit": 1, "union": 1})
        text, columns = self.rows(depth, most=r.choice([0, 0, 1, 2]))
        plain = [c for c in columns if c.means != "place"]
        told = [c for c in self.outer if c in plain]
        keys = self.some(told, 1, 2, 2, 3) if told and self.chance(0.6) else self.some(plain, 1, 1, 2, 2, 3)
        numbers = [c for c in columns if c.means == "number"] or columns
        if kind == "one":
            picked = r.choice(plain)
            return f"SELECT MAX({picked.sql}) AS m FROM {text}", [picked._replace(sql="m", row=None)]
        if kind in ("group", "distinct"):
            select, outputs, numbered = [], [], []
            for key in keys:
                whole, name, row = self.chance(0.9), self.name("k"), None
                if whole:  # its value is that of a row; one row in two groups is counted twice
                    row = self.name("r")
                    numbered.append((f"MIN({key.row})", row))
                key = key if whole else Col(f"{key.sql} % 2", "other", None)
                select.append(f"{key.sql} AS {name}")
                outputs.append(key._replace(sql=name, row=row))
            if kind == "distinct":
                return f"SELECT [[DISTINCT ]]{hidden(numbered)}{', '.join(select)} FROM {text}{{{{ GROUP BY ALL}}}}", outputs
            grouped = [s.rsplit(" AS ", 1)[0] for s in select]
            by = "ALL" if self.chance(0.1) else ", ".join(grouped)
            if len(select) > 1 and by != "ALL" and self.chance(0.15):
                select, outputs = select[1:], outputs[1:]
            picked, total, end = r.choice(plain), self.name("s"), self.name("m")
            added = f"SUM({r.choice(numbers).sql})"
            select += [f"{added} AS {total}", f"{r.choice(['MAX', 'MIN'])}({picked.sql}) AS {end}"]
            outputs += [Col(total, "number", None), picked._replace(sql=end, row=None)]
            if by != "ALL" and self.chance(0.25):  # a total over the groups, beside each of them
                w, within = self.name("w"), ", ".join(self.some(grouped, 0, 1, 2))
                select.append(f"SUM({added}) OVER ({f'PARTITION BY {within}' if within else ''}) AS {w}")
                numbered.append((f"DENSE_RANK() OVER (ORDER BY {within})" if within else "1", f"{w}p"))
                outputs.append(Col(w, "number", f"{w}p"))
            return f"SELECT {hidden(numbered)}{', '.join(select)} FROM {text} GROUP BY {by}", outputs
        rows = {row: self.name("r") for row in sorted({c.row for c in columns})}
        given = [(self.name("c"), c) for c in self.some(columns, 2, 3, 4, 5)]
        select = [f"{c.sql} AS {name}" for name, c in given]
        outputs = [c._replace(sql=name, row=rows[c.row]) for name, c in given]
        numbered = list(rows.items())
        partition = ", ".join(c.sql for c in keys)
        if kind == "place":
            place, order = self.name("n"), ", ".join(c.sql for c in self.some(plain, 1, 2))
            by = f"PARTITION BY {partition} " if self.chance(0.85) else ""
            f = r.choice(["ROW_NUMBER", "ROW_NUMBER", "RANK", "DENSE_RANK"])
            select.append(f"{f}() OVER ({by}ORDER BY {order}) AS {place}")
            outputs.append(Col(place, "place", None))
        if kind == "window":
            w, value, f = self.name("w"), r.choice(numbers), r.choice(["SUM", "COUNT", "MAX", "FIRST_VALUE"])
            order = f" ORDER BY {r.choice(plain).sql}" if f == "FIRST_VALUE" else ""
            select.append(f"{f}({value.sql}) OVER (PARTITION BY {partition}{order}) AS {w}")
            if f in ("SUM", "COUNT"):  # a total belongs to its partition
                numbered.append((f"DENSE_RANK() OVER (ORDER BY {partition})", f"{w}p"))
            outputs.append(Col(w, "number", f"{w}p" if f in ("SUM", "COUNT") else rows[value.row]))
        body = f"{', '.join(select)} FROM {text}"
        if kind == "limit" or (kind == "union" and self.chance(0.4)):
            whole = f"SELECT {body} LIMIT 1" if kind == "limit" else f"SELECT {body} UNION SELECT {body}"
            return whole, [c._replace(row=None) for c in outputs]
        if kind == "union":  # the same rows twice, which are other rows the second time
            self.unions += 1
            return f"SELECT {hidden(numbered)}{body} UNION ALL SELECT {hidden(numbered, 10**4 * 2**self.unions)}{body}", outputs
        return f"SELECT {hidden(numbered)}{body}", outputs


def named(text: str, rng: random.Random) -> str:
    """Some of the subqueries of `text` in a WITH, most named like a table read nowhere else, with
    some of that table's column names."""
    moved: list[str] = []
    for body in _outermost(text):
        if rng.random() < 0.5:
            continue
        before, after = text.split(f"<<{body}>>", 1)
        free = [t for t in TABLES if not re.search(rf"\b{t}\b", before + after + "".join(moved))]
        name = rng.choice(free) if free and rng.random() < 0.8 else f"cte{len(moved)}"
        alias = after.split()[1]
        used = sorted(set(re.findall(rf"\b{alias}\.(\w+)", before + after)))
        rng.shuffle(used)
        for old, new in zip(used, TABLES.get(name, ())):
            body = re.sub(rf"\bAS {old}\b", f"AS {new}", body)
            before, after = (re.sub(rf"\b{alias}\.{old}\b", f"{alias}.{new}", part) for part in (before, after))
        text = f"{before}{name}{after}"
        moved.append(f"{name} AS ({body})")
    return f"WITH {', '.join(moved)} {text}" if moved else text


def _outermost(text: str) -> list[str]:
    """What stands between each outermost << and its >>."""
    found, depth = [], 0
    for mark in re.finditer(r"<<|>>", text):
        depth += 1 if mark[0] == "<<" else -1
        if mark[0] == "<<" and depth == 1:
            start = mark.end()
        elif depth == 0:
            found.append(text[start : mark.start()])
    return found


def query(seed: int, keyed: bool = False) -> tuple[str, str]:
    """A query that adds up one value, and the truth query for it."""
    writer = Writer(random.Random(seed), keyed)
    text, columns = writer.rows(2, most=2)
    value = writer.rng.choice([c for c in columns if c.means == "number"] or columns)
    tested = re.sub(r"\{\{.*?\}\}", "", text)
    truth = re.sub(r"\[\[.*?\]\]", "", text)
    for mark in ("{{", "}}", "[[", "]]"):
        tested, truth = tested.replace(mark, ""), truth.replace(mark, "")
    tested = named(f"SELECT SUM({value.sql}) AS total FROM {tested}", random.Random(-1 - seed))
    tested = tested.replace("<<", "(").replace(">>", ")")
    truth = truth.replace("<<", "(SELECT *, ROW_NUMBER() OVER () AS rid FROM (").replace(">>", ") q)")
    return tested, f"SELECT COUNT({value.row}), COUNT(DISTINCT {value.row}) FROM {truth}"


def run(first: int, count: int, *, tries: int = 6, keyed: bool = False) -> tuple[Counter, list[str]]:
    """Counts of what happened, and the served queries that add some row up twice."""
    databases = [database(random.Random(1000 + i), keyed) for i in range(40)]
    seen, wrong = Counter(), []
    for seed in range(first, first + count):
        sql, truth = query(seed, keyed)
        try:
            validate_sql(sql, KEYED if keyed else CATALOG)
        except SqlValidationFailed:
            seen["refused"] += 1
            continue
        seen["served"] += 1
        for con in random.Random(seed).sample(databases, tries):
            try:
                rows, once = con.execute(truth).fetchone()
            except duckdb.Error:  # the engine cannot run a few of them (its own internal errors)
                seen["not run"] += 1
                break
            seen["with rows"] += rows > 0
            if rows != once:
                wrong.append(sql)
                break
    return seen, wrong


if __name__ == "__main__":
    seen, wrong = run(int(sys.argv[1]), int(sys.argv[2]), keyed="keyed" in sys.argv)
    print(dict(seen), "| served, and a row counted twice:", len(wrong))
    for sql in sorted(wrong, key=len)[:10]:
        print("\n" + sql)
