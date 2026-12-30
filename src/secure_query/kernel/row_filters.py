"""Put the caller's row filters into a validated query, at every table it reads."""

from __future__ import annotations

from collections.abc import Sequence

from sqlglot import exp

from secure_query.kernel.catalog import Catalog, TableSpec
from secure_query.kernel.errors import SqlValidationFailed, ValidationError, sql_error
from secure_query.kernel.filters import Filter, compile_filter, exists_through
from secure_query.kernel.joins import approved_path


def inject_row_filters(
    tree: exp.Expression, tables: dict[str, TableSpec], row_filters: Sequence[Filter], catalog: Catalog
) -> None:
    """Restrict every base table the query reads to rows the principal may see.

    A filtered table X becomes (SELECT * FROM X WHERE <filters>). Any other
    table T is restricted through its approved join path to X with an EXISTS
    semi-join (no row duplication in either direction). A table with no approved
    path to X cannot be filtered and is rejected.
    """
    by_table: dict[str, list[Filter]] = {}
    for filt in row_filters:
        canonical = tables[filt.column.table_id.lower()].name
        by_table.setdefault(canonical, []).append(filt)
    if not by_table:
        return
    errors: list[ValidationError] = []
    for table in list(tree.find_all(exp.Table)):
        spec = tables.get(table.name.lower())
        if spec is None:
            continue  # CTE reference: its body is rewritten through its own tables
        outer = "_rf_row"
        inner = exp.select("*").from_(
            exp.Table(this=exp.to_identifier(spec.name, quoted=True), alias=exp.TableAlias(this=exp.to_identifier(outer, quoted=True)))
        )
        for target, filters in by_table.items():
            if target == spec.name:
                for filt in filters:
                    inner = inner.where(_requalify(compile_filter(filt), spec.name, outer))
                continue
            try:
                path = approved_path(catalog, spec.name, target)
            except ValueError as exc:
                errors.append(sql_error("sql.row_filter_ambiguous", str(exc)))
                continue
            if path is None:
                errors.append(
                    sql_error(
                        "sql.row_filter_unreachable",
                        f"{spec.name} has no approved join path to {target}, so the "
                        "principal's row filter cannot be applied",
                    )
                )
                continue
            inner = inner.where(exists_through(path, filters, outer))
        alias = table.alias or spec.name
        table.replace(
            exp.Subquery(this=inner, alias=exp.TableAlias(this=exp.to_identifier(alias, quoted=True)))
        )
    if errors:
        raise SqlValidationFailed(errors)


def _requalify(node: exp.Expression, table: str, alias: str) -> exp.Expression:
    for col in node.find_all(exp.Column):
        if col.table == table:
            col.set("table", exp.to_identifier(alias, quoted=True))
    return node
