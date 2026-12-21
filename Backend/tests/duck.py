"""DuckDB stand-in for the Databricks SQL warehouse, for parity tests of query paths SQLite
can't run (GROUPING SETS, typed tables). The app's Databricks SQL is translated with sqlglot.

Dev-only dependencies: pip install -r requirements-dev.txt
"""
from __future__ import annotations

import threading

import duckdb
import sqlglot

from ia_backend.db import QueryResult
from ia_backend.errors import DatabaseError

# DuckDB type -> the name Databricks reports, as the app's schema check expects.
_TYPES = {"VARCHAR": "string", "DOUBLE": "double", "DATE": "date", "TIMESTAMP": "timestamp",
          "BIGINT": "bigint", "INTEGER": "int", "DECIMAL": "decimal"}


def _databricks_type(duck_type) -> str:
    name = str(duck_type).upper()
    return _TYPES.get(name.split("(")[0], name.lower())


def to_duckdb(sql: str) -> str:
    return sqlglot.transpile(sql, read="databricks", write="duckdb")[0]


class DuckClient:
    """Same .query() contract as DatabricksClient."""

    def __init__(self, conn: duckdb.DuckDBPyConnection):
        self.conn = conn
        self.lock = threading.Lock()
        self.queries: list[tuple[str, dict]] = []

    def query(self, sql, params=None, use_cache=True, max_rows=None):
        params = dict(params or {})
        with self.lock:
            self.queries.append((sql, params))
            try:
                cur = self.conn.execute(to_duckdb(sql), params or None)
            except duckdb.Error as exc:
                raise DatabaseError(str(exc)) from exc
            cols = [d[0] for d in cur.description]
            types = [_databricks_type(d[1]) for d in cur.description]
            rows = cur.fetchall() if max_rows is None else cur.fetchmany(max_rows + 1)
        return QueryResult(cols, [dict(zip(cols, r)) for r in rows], column_types=types)


def load_table(conn, name: str, columns: list[str], rows: list[dict], text: bool) -> None:
    """Creates `name` with `rows`. text=True stores every value as VARCHAR, with the literal
    'null' for some missing values, like a CSV upload."""
    if not text:
        raise ValueError("only text tables are loaded directly; typed tables come from the generated SQL")
    conn.execute(f'CREATE TABLE "{name}" ({", ".join(f'"{c}" VARCHAR' for c in columns)})')
    values = [[_as_text(r.get(c), i) for c in columns] for i, r in enumerate(rows)]
    marks = ", ".join("?" for _ in columns)
    conn.executemany(f'INSERT INTO "{name}" VALUES ({marks})', values)


def _as_text(value, i: int):
    if value is None:
        return "null" if i % 2 else None
    return str(value)


def duckdb_sorted_values(expr: str, cond: str, limit: int) -> str:
    """QueryBuilder.sorted_values for DuckDB: list(DISTINCT) keeps NULLs, so they are filtered out."""
    where = f"{expr} IS NOT NULL" + (f" AND {cond}" if cond else "")
    return f"list_slice(list_sort(list(DISTINCT {expr}) FILTER (WHERE {where})), 1, {limit})"


def duck_service(conn, source_table: str = "sample_data", **flags):
    """A service on DuckDB, source resolved, with the DuckDB slicer-scan dialect hook."""
    from ia_backend.config import Settings
    from ia_backend.service import InsightAcceleratorService

    svc = InsightAcceleratorService(DuckClient(conn), Settings(source_table=source_table, **flags))
    svc.resolve_source()
    svc.builder.sorted_values = duckdb_sorted_values
    return svc
