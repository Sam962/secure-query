"""Databricks warehouse execute + Unity Catalog catalog draft.

Execute prefers the **end-user** warehouse token (OAuth / Databricks Apps
on-behalf-of / per-principal PAT). A shared service token is only allowed when
`SECURE_QUERY_DATABRICKS_AUTH=shared` (demo). Unity Catalog remains the last
line of defense (grants, RLS, column masks). Catalog drafts come from
information_schema; a human still approves the Catalog before it is the
planner allowlist.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from concurrent.futures import TimeoutError as FuturesTimeout
from typing import Any, Literal

from secure_query.auth import Principal
from secure_query.engine.execute import (
    ExecuteOptions,
    ExecutionError,
    ExecutionResult,
    WarehouseUnavailable,
    _await_stop,
    _safe_close,
    run_with_policy,
)
from secure_query.kernel.catalog import Catalog, ColumnSpec, JoinKey, TableSpec
from secure_query.kernel.errors import SourceUnavailable
from secure_query.kernel.query import CompiledQuery
from secure_query.settings import setting

_DTYPE_MAP: dict[str, str] = {
    "bigint": "int",
    "long": "int",
    "int": "int",
    "integer": "int",
    "smallint": "int",
    "tinyint": "int",
    "double": "float",
    "float": "float",
    "real": "float",
    "decimal": "float",
    "numeric": "float",
    "string": "str",
    "varchar": "str",
    "char": "str",
    "text": "str",
    "boolean": "bool",
    "bool": "bool",
    "timestamp": "datetime",
    "timestamptz": "datetime",
    "timestamp_ntz": "datetime",
    "date": "datetime",
    "json": "json",
}

_PII_TAGS = frozenset({"pii", "pii_high", "sensitive", "email", "phone", "ssn"})
_PII_CLEAR_TAGS = frozenset({"pii_none", "public", "not_pii", "non_pii"})
# Fail-closed name heuristics when UC tags are missing.
_SENSITIVE_NAME_RE = re.compile(
    r"(^|_)(email|e[_-]?mail|phone|mobile|fax|ssn|social|password|passwd|secret|"
    r"address|street|postal|zip|dob|birth|tax[_-]?id|passport|iban|credit[_-]?card)(_|$)",
    re.IGNORECASE,
)

DatabricksAuthMode = Literal["user", "shared"]


def map_uc_dtype(data_type: str) -> str:
    """Map a Unity Catalog / Spark type name onto Catalog ColumnDtype."""
    raw = data_type.strip().lower()
    base = raw.split("(", 1)[0].strip()
    return _DTYPE_MAP.get(base, "str")


def pii_risk_from_tags(
    tags: list[str] | tuple[str, ...] | None,
    *,
    column_name: str | None = None,
) -> str:
    """PII risk for a draft column.

    Explicit clear tags (`public`, `pii_none`, …) win. Otherwise any PII-ish tag
    or a sensitive column name → `high`. Untagged non-sensitive names stay `none`.
    """
    lowered = {t.strip().lower() for t in (tags or []) if str(t).strip()}
    if lowered & _PII_CLEAR_TAGS:
        return "none"
    if lowered & _PII_TAGS or any("pii" in t for t in lowered):
        return "high"
    if column_name and _SENSITIVE_NAME_RE.search(column_name.replace(" ", "_")):
        return "high"
    return "none"


def databricks_auth_mode() -> DatabricksAuthMode:
    """`user` (default): execute as the caller. `shared`: demo service PAT only."""
    raw = setting("SECURE_QUERY_DATABRICKS_AUTH", "user").lower()
    if raw not in ("user", "shared"):
        raise ExecutionError(
            "SECURE_QUERY_DATABRICKS_AUTH must be 'user' or 'shared', "
            f"got {raw!r}"
        )
    return raw  # type: ignore[return-value]


def draft_catalog(
    *,
    tenant_id: str,
    columns: list[dict[str, Any]],
    foreign_keys: list[dict[str, Any]] | None = None,
    display_columns: dict[str, str] | None = None,
    table_comments: dict[str, str] | None = None,
    max_limit: int = 1000,
    require_limit: bool = True,
) -> Catalog:
    """Build a Catalog from information_schema-shaped rows (no live warehouse).

    `columns` items: table_name, column_name, data_type, optional tags (list[str]) and comment.
    Warehouse comments become draft descriptions, which the owner reviews like everything else.
    `foreign_keys` items: left_table, left_column, right_table, right_column.
    """
    by_table: dict[str, list[ColumnSpec]] = {}
    for row in columns:
        table = str(row["table_name"])
        col_name = str(row["column_name"])
        tags = row.get("tags") or []
        spec = ColumnSpec(
            name=col_name,
            dtype=map_uc_dtype(str(row["data_type"])),  # type: ignore[arg-type]
            pii_risk=pii_risk_from_tags(tags, column_name=col_name),  # type: ignore[arg-type]
            description=str(row.get("comment") or "").strip(),
        )
        by_table.setdefault(table, []).append(spec)

    display = display_columns or {}
    comments = table_comments or {}
    tables = [
        TableSpec(
            name=name,
            description=str(comments.get(name) or "").strip(),
            columns=cols,
            display_column=display.get(name),
        )
        for name, cols in by_table.items()
    ]
    join_keys = [
        JoinKey(
            left_table=str(fk["left_table"]),
            left_column=str(fk["left_column"]),
            right_table=str(fk["right_table"]),
            right_column=str(fk["right_column"]),
        )
        for fk in (foreign_keys or [])
    ]
    return Catalog(
        tenant_id=tenant_id,
        tables=tables,
        join_keys=join_keys,
        max_limit=max_limit,
        require_limit=require_limit,
        sql_dialect="databricks",
    )


# Databricks adds this column when it loads a table from files (Auto Loader, COPY INTO,
# read_files): input that did not fit the schema. No question is about it.
_RESCUED_DATA = "_rescued_data"


def fetch_unity_catalog_draft(
    connection: Any,
    *,
    tenant_id: str,
    catalog_name: str,
    schema_name: str,
    max_limit: int = 1000,
) -> Catalog:
    """Query Unity Catalog information_schema and return an unapproved draft Catalog.

    The result is a draft: a data owner must review PII flags and join keys
    before this object is used as the planner allowlist.
    """
    cur = connection.cursor()
    cur.execute(
        """
        SELECT table_name, column_name, data_type, comment
        FROM system.information_schema.columns
        WHERE table_catalog = :cat AND table_schema = :sch
        ORDER BY table_name, ordinal_position
        """,
        {"cat": catalog_name, "sch": schema_name},
    )
    col_rows = [
        {"table_name": r[0], "column_name": r[1], "data_type": r[2], "comment": r[3] if len(r) > 3 else None}
        for r in cur.fetchall()
        if r[1] != _RESCUED_DATA
    ]
    table_comments: dict[str, str] = {}
    try:
        cur.execute(
            """
            SELECT table_name, comment
            FROM system.information_schema.tables
            WHERE table_catalog = :cat AND table_schema = :sch
            """,
            {"cat": catalog_name, "sch": schema_name},
        )
        table_comments = {str(r[0]): str(r[1]) for r in cur.fetchall() if r[1]}
    except Exception:  # noqa: BLE001 — comments are optional; draft still useful
        pass
    try:
        cur.execute(
            """
            SELECT table_name, column_name, tag_name
            FROM system.information_schema.column_tags
            WHERE catalog_name = :cat AND schema_name = :sch
            """,
            {"cat": catalog_name, "sch": schema_name},
        )
        tags_by_col: dict[tuple[str, str], list[str]] = {}
        for table_name, column_name, tag_name in cur.fetchall():
            tags_by_col.setdefault((table_name, column_name), []).append(str(tag_name))
        for row in col_rows:
            row["tags"] = tags_by_col.get((row["table_name"], row["column_name"]), [])
    except Exception:  # noqa: BLE001 — tags are optional; draft still useful
        pass

    # Real UC FK surface: referential_constraints + key/constraint column usage.
    # Do not swallow failures — empty join_keys would silently ban every join.
    fks = _fetch_foreign_keys(cur, catalog_name=catalog_name, schema_name=schema_name)

    return draft_catalog(
        tenant_id=tenant_id,
        columns=col_rows,
        foreign_keys=fks,
        table_comments=table_comments,
        max_limit=max_limit,
    )


def _fetch_foreign_keys(
    cursor: Any, *, catalog_name: str, schema_name: str
) -> list[dict[str, Any]]:
    """Load FK edges for a UC schema. Raises ExecutionError on query failure."""
    sql = """
        SELECT
            fk.table_name AS left_table,
            fk.column_name AS left_column,
            pk.table_name AS right_table,
            pk.column_name AS right_column
        FROM system.information_schema.referential_constraints AS rc
        JOIN system.information_schema.key_column_usage AS fk
          ON rc.constraint_catalog = fk.constraint_catalog
         AND rc.constraint_schema = fk.constraint_schema
         AND rc.constraint_name = fk.constraint_name
        JOIN system.information_schema.constraint_column_usage AS pk
          ON rc.unique_constraint_catalog = pk.constraint_catalog
         AND rc.unique_constraint_schema = pk.constraint_schema
         AND rc.unique_constraint_name = pk.constraint_name
        WHERE fk.table_catalog = :cat
          AND fk.table_schema = :sch
        ORDER BY left_table, left_column, right_table, right_column
        """
    try:
        cursor.execute(sql, {"cat": catalog_name, "sch": schema_name})
        rows = cursor.fetchall()
    except Exception as exc:  # noqa: BLE001 — surface as draft failure
        raise ExecutionError(
            f"Unity Catalog foreign-key draft failed for {catalog_name}.{schema_name}: {exc}"
        ) from exc
    fks: list[dict[str, Any]] = []
    for left_table, left_col, right_table, right_col in rows:
        if not all((left_table, left_col, right_table, right_col)):
            continue
        fks.append(
            {
                "left_table": left_table,
                "left_column": left_col,
                "right_table": right_table,
                "right_column": right_col,
            }
        )
    return fks


def databricks_settings_from_env(
    *,
    access_token: str | None = None,
    require_token: bool = True,
) -> dict[str, str]:
    """Connection settings, including the catalog and schema the approved tables live in.

    The validator only accepts unqualified table names, so the session's default
    catalog/schema decides which `Invoice` a query reads; it must be set explicitly.

    `access_token` overrides the shared env PAT when executing as an end user.
    """
    host = os.environ.get("DATABRICKS_HOST") or os.environ.get("DATABRICKS_SERVER_HOSTNAME")
    http_path = os.environ.get("DATABRICKS_HTTP_PATH")
    token = access_token or os.environ.get("DATABRICKS_TOKEN") or os.environ.get("DATABRICKS_ACCESS_TOKEN")
    catalog, _, schema = setting("SECURE_QUERY_DATABRICKS_SCHEMA").partition(".")
    missing = [
        name
        for name, val in (
            ("DATABRICKS_HOST", host),
            ("DATABRICKS_HTTP_PATH", http_path),
            ("DATABRICKS_TOKEN (or end-user token)", token if require_token else True),
            ("SECURE_QUERY_DATABRICKS_SCHEMA (catalog.schema)", catalog and schema),
        )
        if not val
    ]
    if missing:
        raise ExecutionError("missing Databricks settings: " + ", ".join(missing))
    return {
        "host": host.rstrip("/"),  # type: ignore[union-attr]
        "http_path": http_path,  # type: ignore[dict-item]
        "access_token": token or "",
        "catalog": catalog,
        "schema": schema,
    }


def resolve_warehouse_token(principal: Principal | None) -> str:
    """Pick the Databricks SQL token for this ask.

    Auth modes (`SECURE_QUERY_DATABRICKS_AUTH`):
    - `user` (default): require `principal.warehouse_token` (Apps OBO / registry).
      Never fall back to the shared service PAT.
    - `shared`: demo only — use DATABRICKS_TOKEN from the environment.
    """
    mode = databricks_auth_mode()
    if mode == "shared":
        token = os.environ.get("DATABRICKS_TOKEN") or os.environ.get("DATABRICKS_ACCESS_TOKEN")
        if not token:
            raise ExecutionError("shared Databricks auth requires DATABRICKS_TOKEN")
        return token
    user_token = (principal.warehouse_token if principal is not None else None) or None
    if not user_token:
        raise ExecutionError(
            "end-user Databricks identity required: send the caller's token in "
            "X-Forwarded-Access-Token (Databricks Apps does, with user authorization on) or "
            "X-Databricks-Access-Token, or set SECURE_QUERY_DATABRICKS_AUTH=shared for demo only"
        )
    return user_token


def execute_databricks(
    compiled: CompiledQuery,
    *,
    question: str | None = None,
    principal: Principal | None = None,
    options: ExecuteOptions | None = None,
    connection: Any | None = None,
) -> ExecutionResult:
    """Run compiled SQL on a Databricks SQL warehouse as the caller's identity.

    Default auth is end-user (`SECURE_QUERY_DATABRICKS_AUTH=user`): UC RLS/masks
    apply to the person asking. The warehouse principal must hold SELECT-only
    privileges; `databricks_grant_check` verifies that at /ready. On timeout the
    running statement is cancelled and the worker joined.
    """
    opts = options or ExecuteOptions()
    if opts.max_rows < 1:
        raise ValueError("max_rows must be >= 1")
    if opts.timeout_seconds <= 0:
        raise ValueError("timeout_seconds must be > 0")

    owns_connection = connection is None
    settings: dict[str, str] = {}
    if connection is None:
        try:
            token = resolve_warehouse_token(principal)
            settings = databricks_settings_from_env(access_token=token)
            connection = _POOL.borrow(settings)
        except Exception as exc:  # noqa: BLE001 — no session was opened, so no query was judged
            raise WarehouseUnavailable(str(exc)) from exc

    def _runner() -> tuple[list[str], list[tuple[Any, ...]], bool]:
        cursor = connection.cursor()
        pool = ThreadPoolExecutor(max_workers=1, thread_name_prefix="sq-databricks")
        fut = pool.submit(_execute_once, cursor, compiled.sql, opts.max_rows)
        healthy, stopping = False, None
        try:
            try:
                result = fut.result(timeout=opts.timeout_seconds)
            except FuturesTimeout:
                # Not on this thread: the connector holds one lock per connection while it
                # waits to retry (up to 15 minutes), and cancel needs that lock.
                stopping = threading.Thread(target=_cancel, args=(cursor,), name="sq-databricks-cancel", daemon=True)
                stopping.start()
                _await_stop(fut, "databricks")
                raise
            healthy = True
            return result
        finally:
            pool.shutdown(wait=fut.done())
            if stopping is not None:
                # Closing needs the same lock, and must come after the cancel.
                threading.Thread(
                    target=_close_after,
                    args=(stopping, cursor, connection if owns_connection else None),
                    name="sq-databricks-close",
                    daemon=True,
                ).start()
            else:
                _safe_close(cursor)
                if owns_connection:
                    # A failed statement leaves the session in an unknown state.
                    if healthy:
                        _POOL.give_back(settings, connection)
                    else:
                        _safe_close(connection)

    return run_with_policy(
        compiled,
        question=question,
        principal=principal,
        options=opts,
        backend="databricks",
        runner=_runner,
    )


def _cancel(cursor: Any) -> None:
    cancel = getattr(cursor, "cancel", None)
    if cancel is not None:
        try:
            cancel()
        except Exception:  # noqa: BLE001 — the timeout is reported either way
            pass


def _close_after(stopping: threading.Thread, cursor: Any, connection: Any | None) -> None:
    """Close what a timed-out statement used, once its cancel has gone through."""
    stopping.join()
    _safe_close(cursor)
    if connection is not None:
        _safe_close(connection)


class _ConnectionPool:
    """Idle warehouse connections, kept per credential, lent to one thread at a time.

    One ask runs several statements (value lookups, the two readings, the reviewed query);
    without reuse each opens a new session. A connection is only ever reused for the same
    host, warehouse, catalog, schema and access token, so one person's session never
    serves another. SECURE_QUERY_DATABRICKS_POOL_IDLE_SECONDS (default 300; 0 = no reuse).
    """

    _MAX_IDLE_PER_KEY = 4
    _MAX_KEYS = 256

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._idle: dict[str, list[tuple[Any, float]]] = {}

    @staticmethod
    def _key(settings: dict[str, str]) -> str:
        return hashlib.sha256(json.dumps(settings, sort_keys=True).encode()).hexdigest()

    @staticmethod
    def _idle_seconds() -> float:
        return float(os.environ.get("SECURE_QUERY_DATABRICKS_POOL_IDLE_SECONDS") or 300)

    def borrow(self, settings: dict[str, str]) -> Any:
        limit, now, stale = self._idle_seconds(), time.monotonic(), []
        found = None
        with self._lock:
            waiting = self._idle.get(self._key(settings), [])
            while waiting and found is None:
                connection, since = waiting.pop()
                if now - since <= limit:
                    found = connection
                else:
                    stale.append(connection)
        for connection in stale:
            _safe_close(connection)
        return found if found is not None else _connect(**settings)

    def give_back(self, settings: dict[str, str], connection: Any) -> None:
        if self._idle_seconds() <= 0:
            _safe_close(connection)
            return
        key, evicted = self._key(settings), []
        with self._lock:
            if key not in self._idle and len(self._idle) >= self._MAX_KEYS:
                oldest = min(self._idle, key=lambda k: max((s for _, s in self._idle[k]), default=0.0))
                evicted = [c for c, _ in self._idle.pop(oldest)]
            waiting = self._idle.setdefault(key, [])
            if len(waiting) >= self._MAX_IDLE_PER_KEY:
                evicted.append(connection)
            else:
                waiting.append((connection, time.monotonic()))
        for old in evicted:
            _safe_close(old)

    def close_all(self) -> None:
        with self._lock:
            connections = [c for waiting in self._idle.values() for c, _ in waiting]
            self._idle.clear()
        for connection in connections:
            _safe_close(connection)


_POOL = _ConnectionPool()


def _connect(*, host: str, http_path: str, access_token: str, catalog: str, schema: str) -> Any:
    try:
        from databricks import sql as dbsql
    except ImportError as exc:
        raise ExecutionError(
            "Install the databricks extra: pip install -e '.[databricks]'"
        ) from exc
    hostname = host.replace("https://", "").replace("http://", "")
    return dbsql.connect(
        server_hostname=hostname,
        http_path=http_path,
        access_token=access_token,
        catalog=catalog,
        schema=schema,
    )


def _execute_once(
    cursor: Any, sql: str, max_rows: int
) -> tuple[list[str], list[tuple[Any, ...]], bool]:
    try:
        cursor.execute(sql)
    except Exception as exc:
        if any(c.__name__ == "RequestError" for c in type(exc).__mro__):  # the connector's own: no reply to a request
            raise SourceUnavailable(str(exc)) from exc
        raise
    cols = [d[0] for d in (cursor.description or [])]
    fetched = cursor.fetchmany(max_rows + 1)
    truncated = len(fetched) > max_rows
    rows = [tuple(r) for r in fetched[:max_rows]]
    return cols, rows, truncated


# Privileges that let the warehouse principal change data or metadata.
_WRITE_PRIVILEGES = frozenset(
    {
        "ALL PRIVILEGES", "ALL_PRIVILEGES", "MODIFY", "CREATE", "CREATE TABLE", "CREATE_TABLE",
        "CREATE SCHEMA", "CREATE_SCHEMA", "CREATE FUNCTION", "CREATE_FUNCTION",
        "CREATE VOLUME", "CREATE_VOLUME", "CREATE MATERIALIZED VIEW", "CREATE_MATERIALIZED_VIEW",
        "WRITE VOLUME", "WRITE_VOLUME", "WRITE FILES", "WRITE_FILES", "APPLY TAG", "APPLY_TAG",
        "MANAGE", "OWNERSHIP", "OWN",
    }
)


def databricks_grant_check(connection: Any | None = None) -> dict[str, str]:
    """Is the shared warehouse principal SELECT-only on SECURE_QUERY_DATABRICKS_SCHEMA?

    Returns {"status": "select_only" | "write_privileges" | "unchecked", "detail"}.
    "select_only" needs a direct SELECT grant, no direct write grant, and the principal not
    owning the schema (an owner can write without any grant). Grants through groups are not
    visible to SHOW GRANTS, so a principal with no direct grants is "unchecked", not passed.
    """
    schema = setting("SECURE_QUERY_DATABRICKS_SCHEMA")
    if not schema:
        return {"status": "unchecked", "detail": "SECURE_QUERY_DATABRICKS_SCHEMA not set"}
    owns = connection is None
    if connection is None:
        connection = _connect(**databricks_settings_from_env())
    cursor = connection.cursor()
    try:
        cursor.execute("SELECT current_user()")
        user = str(cursor.fetchone()[0])
        quoted = ".".join(f"`{part.replace('`', '``')}`" for part in schema.split("."))
        cursor.execute(f"SHOW GRANTS ON SCHEMA {quoted}")
        cols = [d[0].lower() for d in (cursor.description or [])]
        grants = [dict(zip(cols, row, strict=False)) for row in cursor.fetchall()]
        cursor.execute(f"DESCRIBE SCHEMA EXTENDED {quoted}")
        owner = next((str(r[1]) for r in cursor.fetchall() if str(r[0]).strip().lower() == "owner"), "")
    finally:
        _safe_close(cursor)
        if owns:
            _safe_close(connection)
    mine = {
        str(g.get("actiontype") or g.get("privilege") or "").upper()
        for g in grants
        if str(g.get("principal") or "") == user
    }
    write = sorted(mine & _WRITE_PRIVILEGES)
    if owner == user:
        write = sorted({*write, "OWNERSHIP"})
    if write:
        return {"status": "write_privileges", "detail": f"{user} has {', '.join(write)} on {schema}"}
    if "SELECT" not in mine:
        return {"status": "unchecked", "detail": f"{user}: no direct read grant seen; group grants are not visible"}
    return {"status": "select_only", "detail": f"{user}: {', '.join(sorted(mine))}"}


def missing_catalog_tables(catalog_tables: list[str], connection: Any | None = None) -> list[str]:
    """Approved tables that SECURE_QUERY_DATABRICKS_SCHEMA does not hold (names compare case-insensitively)."""
    settings = databricks_settings_from_env()
    owns = connection is None
    if connection is None:
        connection = _connect(**settings)
    cursor = connection.cursor()
    try:
        quoted = ".".join(f"`{p.replace('`', '``')}`" for p in (settings["catalog"], settings["schema"]))
        cursor.execute(f"SHOW TABLES IN {quoted}")
        cols = [d[0].lower() for d in (cursor.description or [])]
        at = cols.index("tablename") if "tablename" in cols else 1
        present = {str(r[at]).lower() for r in cursor.fetchall()}
    finally:
        _safe_close(cursor)
        if owns:
            _safe_close(connection)
    return sorted(t for t in catalog_tables if t.lower() not in present)
