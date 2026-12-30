"""Which joins repeat rows (kernel/grain.py): everyday business shapes, wrong totals, random queries."""

from __future__ import annotations

import pytest

from secure_query.kernel.catalog import Catalog, ColumnSpec, JoinKey, TableSpec
from secure_query.kernel.sql_validate import SqlValidationFailed, validate_sql
from tests import random_queries

TABLES = {
    "cust": "id int, city str, score float",
    "ord": "id int, cust_id int, day datetime, flag int, x float",
    "item": "oid int, pid int, q int",
    "prod": "id int, cat str, price float",
    "cal": "day datetime, month int, quarter int, year int",
    "snap": "day datetime, pid int, lvl int",
    "note": "cust_code str, n int",
}
KEYS = ["ord.cust_id=cust.id", "ord.day=cal.day", "item.oid=ord.id", "item.pid=prod.id", "snap.day=cal.day", "snap.pid=prod.id", "note.cust_code=cust.id"]
CATALOG = Catalog(
    tenant_id="t",
    tables=[
        TableSpec(name=t, columns=[ColumnSpec(name=c.split()[0], dtype=c.split()[1]) for c in columns.split(", ")])
        for t, columns in TABLES.items()
    ],
    join_keys=[
        JoinKey(left_table=a.split(".")[0], left_column=a.split(".")[1], right_table=b.split(".")[0], right_column=b.split(".")[1])
        for a, b in (key.split("=") for key in KEYS)
    ],
)

SERVED = {
    "quantity times price": "SELECT p.cat, SUM(i.q * p.price) FROM item i JOIN prod p ON p.id = i.pid GROUP BY p.cat",
    "joined first, totalled after": """WITH b AS (SELECT o.x, c.city, k.year FROM ord o JOIN cust c ON c.id = o.cust_id
        JOIN cal k ON k.day = o.day) SELECT city, year, SUM(x) FROM b GROUP BY city, year""",
    "joined first, counted after": """WITH b AS (SELECT o.cust_id, k.year FROM ord o JOIN cal k ON k.day = o.day)
        SELECT year, COUNT(*) FROM b GROUP BY year""",
    "the latest day of each product, joined back": """WITH l AS (SELECT pid, MAX(day) AS day FROM snap GROUP BY pid)
        SELECT SUM(s.lvl) FROM snap s JOIN l ON l.pid = s.pid AND l.day = s.day""",
    "the last day of each quarter": """WITH e AS (SELECT quarter, MAX(day) AS day FROM cal WHERE year = 2022
        GROUP BY quarter) SELECT e.quarter, SUM(s.lvl) FROM snap s JOIN e ON e.day = s.day GROUP BY e.quarter""",
    "days picked by IN": """SELECT k.month, SUM(s.lvl) FROM snap s JOIN cal k ON k.day = s.day
        WHERE s.day IN (SELECT MAX(day) FROM cal GROUP BY year, month) GROUP BY k.month""",
    "this year beside last year": """WITH y AS (SELECT k.year, SUM(o.x) AS x FROM ord o JOIN cal k ON k.day = o.day
        GROUP BY k.year) SELECT a.year, a.x / b.x - 1 FROM y a JOIN y b ON a.year = b.year + 1""",
    "two years by city": """WITH a AS (SELECT c.city, SUM(o.x) AS x FROM ord o JOIN cust c ON c.id = o.cust_id
        WHERE YEAR(o.day) = 2022 GROUP BY c.city), b AS (SELECT c.city, SUM(o.x) AS x FROM ord o JOIN cust c
        ON c.id = o.cust_id WHERE YEAR(o.day) = 2021 GROUP BY c.city)
        SELECT a.city, a.x - b.x FROM a JOIN b ON a.city = b.city""",
    "two facts by year and month": """WITH a AS (SELECT k.year, k.month, SUM(o.x) AS x FROM ord o JOIN cal k ON k.day = o.day
        GROUP BY k.year, k.month), b AS (SELECT k.year, k.month, AVG(s.lvl) AS l FROM snap s JOIN cal k ON k.day = s.day
        GROUP BY k.year, k.month) SELECT a.year, a.month, a.x / b.l FROM a JOIN b ON a.year = b.year AND a.month = b.month""",
    "months cut from two dates": """WITH a AS (SELECT DATE_TRUNC('month', day) AS m, SUM(x) AS x FROM ord GROUP BY 1),
        b AS (SELECT DATE_TRUNC('month', day) AS m, SUM(lvl) AS l FROM snap GROUP BY 1) SELECT a.m, a.x, b.l FROM a JOIN b ON a.m = b.m""",
    "rows beside their own total": """WITH t AS (SELECT cust_id, SUM(x) AS x FROM ord GROUP BY cust_id)
        SELECT o.id, o.x / t.x FROM ord o JOIN t ON t.cust_id = o.cust_id""",
    "the best of each group": """WITH t AS (SELECT c.city, c.id, SUM(o.x) AS x FROM ord o JOIN cust c ON c.id = o.cust_id
        GROUP BY c.city, c.id), m AS (SELECT city, MAX(x) AS x FROM t GROUP BY city)
        SELECT t.city, t.id, t.x FROM t JOIN m ON m.city = t.city AND m.x = t.x""",
    "one row first, then its rows": """WITH e AS (SELECT MAX(day) AS day FROM ord)
        SELECT SUM(o.x) FROM e CROSS JOIN ord o WHERE o.day > e.day - INTERVAL 30 DAY""",
    "the top five, then their detail": """WITH t AS (SELECT cust_id, SUM(x) AS x FROM ord GROUP BY cust_id ORDER BY x DESC LIMIT 5)
        SELECT c.city, SUM(o.x) FROM ord o JOIN t ON t.cust_id = o.cust_id JOIN cust c ON c.id = o.cust_id GROUP BY c.city""",
    "the first of each by ROW_NUMBER": """SELECT c.city, SUM(f.x) FROM cust c JOIN (SELECT cust_id, x, ROW_NUMBER() OVER
        (PARTITION BY cust_id ORDER BY day) AS n FROM ord) f ON f.cust_id = c.id AND f.n = 1 GROUP BY c.city""",
    "the first of each by QUALIFY": """SELECT SUM(c.score) FROM cust c JOIN (SELECT cust_id, x FROM ord QUALIFY
        ROW_NUMBER() OVER (PARTITION BY cust_id ORDER BY day) = 1) f ON f.cust_id = c.id""",
    "customers who bought, once each": """SELECT c.city, COUNT(*) FROM cust c JOIN (SELECT DISTINCT cust_id FROM ord) o
        ON o.cust_id = c.id GROUP BY c.city""",
    "a chain of left joins": """SELECT SUM(i.q) FROM cust c LEFT JOIN ord o ON o.cust_id = c.id LEFT JOIN item i ON i.oid = o.id""",
    "a left join to one year's totals": """SELECT SUM(c.score), SUM(t.x) FROM cust c LEFT JOIN (SELECT cust_id, YEAR(day) AS y,
        SUM(x) AS x FROM ord WHERE YEAR(day) = 2024 GROUP BY cust_id, YEAR(day)) t ON t.cust_id = c.id""",
    "a full join of two totals": """WITH a AS (SELECT pid, SUM(q) AS q FROM item GROUP BY pid), b AS (SELECT pid, SUM(lvl) AS l
        FROM snap GROUP BY pid) SELECT SUM(COALESCE(a.q, 0)), SUM(COALESCE(b.l, 0)) FROM a FULL JOIN b ON a.pid = b.pid""",
    "a rate by a property of the one side": """SELECT SUM(CASE WHEN p.cat = 'a' THEN 1 ELSE 0 END) * 1.0 / COUNT(*),
        COUNT_IF(p.price > 5) FROM item i JOIN prod p ON p.id = i.pid""",
    "a share of a window total": """SELECT cust_id, MAX(x / t) FROM (SELECT cust_id, x, SUM(x) OVER (PARTITION BY cust_id) AS t
        FROM ord) s GROUP BY cust_id""",
    "a total per customer, then their average": """SELECT AVG(t) FROM (SELECT c.id, (SELECT SUM(o.x) FROM ord o
        WHERE o.cust_id = c.id) AS t FROM cust c) s""",
    "shares of the grand total, added up": """SELECT SUM(s.x / s.t) FROM (SELECT cust_id, SUM(x) AS x, SUM(SUM(x)) OVER () AS t
        FROM ord GROUP BY cust_id) s""",
    "one row for each total, then added up": """SELECT SUM(s.t) FROM (SELECT DISTINCT cust_id, SUM(x) OVER (PARTITION BY cust_id) AS t
        FROM ord) s""",
    "distinct cities of each month, counted": """SELECT s.month, COUNT(s.city) FROM (SELECT DISTINCT k.month, c.city FROM ord o
        JOIN cal k ON k.day = o.day JOIN cust c ON c.id = o.cust_id) s GROUP BY s.month""",
    "a price kept as a key, times the quantity": """SELECT SUM(s.price * s.q) FROM (SELECT p.id, p.price, i.oid, SUM(i.q) AS q
        FROM item i JOIN prod p ON p.id = i.pid GROUP BY p.id, p.price, i.oid) s""",
    "a price kept as a key, one row for each product": """SELECT AVG(s.price) FROM (SELECT p.id, p.price, SUM(i.q) AS q FROM item i
        JOIN prod p ON p.id = i.pid GROUP BY p.id, p.price) s""",
    "a number written as text": """SELECT SUM(c.score) FROM cust c JOIN (SELECT cust_code, SUM(n) AS n
        FROM note GROUP BY cust_code) s ON s.cust_code = CAST(c.id AS VARCHAR)""",
    "a union of two facts": "SELECT SUM(x) FROM (SELECT x FROM ord UNION ALL SELECT q FROM item) u",
}

REFUSED = {
    "the one side, added up": "SELECT SUM(c.score) FROM cust c JOIN ord o ON o.cust_id = c.id",
    "the one side, passed on and then added up": """SELECT SUM(s.score) FROM (SELECT c.score, o.id FROM cust c JOIN ord o
        ON o.cust_id = c.id) s""",
    "the same inside a union": """SELECT SUM(u.v) FROM (SELECT c.score AS v, o.id FROM cust c JOIN ord o ON o.cust_id = c.id
        UNION ALL SELECT x, id FROM ord) u""",
    "two facts through their shared parent": "SELECT SUM(i.q) FROM item i JOIN snap s ON s.pid = i.pid",
    "grouped on two keys, joined on one": """SELECT SUM(p.price) FROM prod p JOIN (SELECT pid, day, SUM(lvl) AS l FROM snap
        GROUP BY pid, day) s ON s.pid = p.id""",
    "a key of the many side only": "SELECT SUM(a.x) FROM ord a JOIN item b ON a.id = b.oid",
    "a day that several products share": """WITH e AS (SELECT pid, MAX(day) AS day FROM snap GROUP BY pid)
        SELECT SUM(k.month) FROM cal k JOIN e ON e.day = k.day""",
    "ties for first place": """SELECT SUM(c.score) FROM cust c JOIN (SELECT cust_id, RANK() OVER (PARTITION BY cust_id
        ORDER BY day) AS n FROM ord) f ON f.cust_id = c.id AND f.n = 1""",
    "a UNION ALL joined on all its columns": """SELECT SUM(c.score) FROM cust c JOIN (SELECT id FROM cust UNION ALL
        SELECT id FROM cust) u ON u.id = c.id""",
    "a left join that only some rows can match": """SELECT SUM(c.score) FROM cust c JOIN (SELECT o.cust_id, k.id AS found,
        SUM(o.x) AS x FROM ord o LEFT JOIN cust k ON k.id = o.cust_id AND o.flag = 1 GROUP BY o.cust_id, k.id) s
        ON s.cust_id = c.id""",
    "a constant on the side a left join can leave out": """SELECT SUM(p.price) FROM prod p CROSS JOIN (SELECT c.city, COUNT(*) AS n
        FROM ord o LEFT JOIN cust c ON c.id = o.cust_id AND c.city = 'x' GROUP BY c.city) s""",
    "a condition a left join does not enforce": """SELECT SUM(p.price) FROM prod p CROSS JOIN (SELECT o.flag, COUNT(*) AS n
        FROM ord o LEFT JOIN cust c ON c.id = o.cust_id AND o.flag = 1 GROUP BY o.flag) s""",
    "one row, or none, beside a left join": """SELECT SUM(p.price) FROM prod p CROSS JOIN (SELECT m.day, COUNT(*) AS n FROM ord o
        LEFT JOIN (SELECT MAX(day) AS day FROM ord) m ON m.day = o.day GROUP BY m.day) s""",
    "a full join, from the side that has no match": """SELECT SUM(p.price) FROM prod p JOIN (SELECT b.id, a.cust_id, COUNT(*) AS n
        FROM ord a FULL JOIN prod b ON a.id = b.id GROUP BY b.id, a.cust_id) s ON s.id = p.id""",
    "a window total, added up again": """SELECT SUM(t) FROM (SELECT id, SUM(x) OVER (PARTITION BY cust_id) AS t FROM ord) s""",
    "a total asked for by each row, added up again": """SELECT SUM(t) FROM (SELECT o.id, (SELECT SUM(b.x) FROM ord b
        WHERE b.cust_id = o.cust_id) AS t FROM ord o) s""",
    "a window total with a filter, added up again": """SELECT SUM(t) FROM (SELECT id, SUM(x) FILTER (WHERE flag = 1)
        OVER (PARTITION BY cust_id) AS t FROM ord) s""",
    "the grand total beside each group, added up": """SELECT SUM(s.t) FROM (SELECT cust_id, SUM(SUM(x)) OVER () AS t FROM ord
        GROUP BY cust_id) s""",
    "subtotals added to their parts": """SELECT SUM(s.x) FROM (SELECT cust_id, SUM(x) AS x FROM ord GROUP BY ROLLUP (cust_id)) s""",
    "subtotals counted with their parts": """SELECT COUNT(*) FROM (SELECT cust_id, SUM(x) AS x FROM ord
        GROUP BY GROUPING SETS ((cust_id), ())) s""",
    "a one-side number kept as a group key": """SELECT SUM(s.score) FROM (SELECT c.id, c.score, o.flag, SUM(o.x) AS x
        FROM cust c JOIN ord o ON o.cust_id = c.id GROUP BY c.id, c.score, o.flag) s""",
    "a one-side number kept by DISTINCT": """SELECT SUM(s.score) FROM (SELECT DISTINCT c.id, c.score, o.flag FROM cust c
        JOIN ord o ON o.cust_id = c.id) s""",
    "two outputs with one name": """SELECT SUM(s.v) FROM (SELECT c.score AS v, o.x AS v FROM ord o JOIN cust c
        ON c.id = o.cust_id) s""",
    "ones over two facts": """SELECT SUM(s.one) FROM (SELECT 1 AS one, i.q, n.lvl FROM item i JOIN snap n ON n.pid = i.pid
        WHERE i.q > n.lvl) s""",
    "a first value that skips nulls": """SELECT SUM(c.score) FROM cust c JOIN (SELECT DISTINCT cust_id, FIRST_VALUE(x IGNORE NULLS)
        OVER (PARTITION BY cust_id ORDER BY day) AS f FROM ord) s ON s.cust_id = c.id""",
    "text codes that are one number ('1' and '01')": """SELECT SUM(c.score) FROM cust c JOIN (SELECT cust_code, SUM(n) AS n
        FROM note GROUP BY cust_code) s ON s.cust_code = c.id""",
    "LIMIT 1 for each": """SELECT SUM(o.x) FROM ord o CROSS JOIN (SELECT id FROM prod LIMIT 1 BY cat) t""",
    "GROUP BY ALL with a key inside an output": """SELECT SUM(c.score) FROM cust c CROSS JOIN (SELECT flag + SUM(x) AS t FROM ord
        GROUP BY ALL) s""",
    "joins in parentheses": "SELECT SUM(o.x) FROM (ord o JOIN item i ON i.oid = o.id)",
    "a table function in the SELECT": "SELECT SUM(x) FROM (SELECT UNNEST([1, 2]) AS n, x FROM ord) s",
    "columns no key relates": "SELECT c.id FROM cust c JOIN prod p ON p.id = c.id WHERE p.price > 1",
    "totals joined on their totals": """WITH a AS (SELECT cust_id, SUM(flag) AS n FROM ord GROUP BY cust_id),
        b AS (SELECT day, SUM(flag) AS n FROM ord GROUP BY day) SELECT a.cust_id, b.day FROM a JOIN b ON a.n = b.n""",
    "a month beside every month of the other years": """WITH a AS (SELECT k.year, k.month, SUM(o.x) AS x FROM ord o JOIN cal k
        ON k.day = o.day GROUP BY k.year, k.month) SELECT SUM(a.x) FROM a JOIN a b ON a.month = b.month""",
}


@pytest.mark.parametrize("name", SERVED)
def test_everyday_business_queries_are_served(name: str) -> None:
    validate_sql(SERVED[name], CATALOG)


@pytest.mark.parametrize("name", REFUSED)
def test_wrong_totals_are_refused(name: str) -> None:
    with pytest.raises(SqlValidationFailed):
        validate_sql(REFUSED[name], CATALOG)


@pytest.mark.parametrize("keyed", [False, True])
def test_no_served_random_query_adds_a_row_up_twice(keyed: bool) -> None:
    seen, wrong = random_queries.run(0, 500, keyed=keyed)
    assert not wrong
    assert seen["served"] > 150 and seen["with rows"] > 500  # it does try something


def test_a_long_chain_of_subqueries_is_checked_quickly() -> None:
    """Each reads the one before twice, so their facts double at every step; past a limit they count as unknown."""
    chain = ["c0 AS (SELECT cust_id AS k, SUM(x) AS x FROM ord GROUP BY cust_id)"]
    chain += [f"c{i} AS (SELECT a.k, a.x + b.x AS x FROM c{i - 1} a JOIN c{i - 1} b ON a.k = b.k)" for i in range(1, 25)]
    validate_sql(f"WITH {', '.join(chain[:5])} SELECT SUM(x) FROM c4", CATALOG)
    with pytest.raises(SqlValidationFailed):  # would take years without the limit
        validate_sql(f"WITH {', '.join(chain)} SELECT SUM(x) FROM c24", CATALOG)
