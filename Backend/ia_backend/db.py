"""Databricks SQL warehouse access: connection pool, TTL cache, JSON-friendly results."""
from __future__ import annotations

import hashlib
import json
import logging
import queue
import threading
import time
from collections import OrderedDict
from dataclasses import dataclass, field
from decimal import Decimal
from typing import Any

from .config import Settings
from .errors import DatabaseError
from .request_context import request_id

log = logging.getLogger(__name__)


@dataclass
class QueryResult:
    columns: list[str]
    rows: list[dict[str, Any]]
    fields: list[dict] = field(default_factory=list)   # display metadata per column
    meta: dict = field(default_factory=dict)
    column_types: list[str | None] = field(default_factory=list)  # e.g. "string", "double" (not sent to clients)

    def as_dict(self) -> dict:
        out = {"columns": self.columns, "fields": self.fields, "rows": self.rows}
        if self.meta:
            out["meta"] = self.meta
        return out

    def to_dataframe(self):
        """For Dash / Streamlit / notebooks (requires pandas)."""
        import pandas as pd
        return pd.DataFrame(self.rows, columns=self.columns)


def _plain(value: Any) -> Any:
    """Decimal -> int/float so JSON and charts get numbers, not strings."""
    if isinstance(value, Decimal):
        return int(value) if value == value.to_integral_value() else float(value)
    return value


def mask_params(params: dict[str, Any]) -> dict[str, str]:
    """Parameter names and types only: values can be patient IDs."""
    return {k: f"<{type(v).__name__}>" for k, v in params.items()}


def _ms(started: float) -> float:
    return round((time.perf_counter() - started) * 1000, 1)


def _log_query(cache: str, started: float, result: QueryResult, sql: str, params: dict[str, Any]) -> None:
    """One INFO line per query (request ID, cache hit/miss, duration); SQL text at DEBUG."""
    if log.isEnabledFor(logging.INFO):
        log.info(json.dumps({
            "event": "query", "request_id": request_id.get(), "cache": cache, "duration_ms": _ms(started),
            "rows": len(result.rows), "sql_id": hashlib.sha1(sql.encode()).hexdigest()[:12]}))
    if log.isEnabledFor(logging.DEBUG):
        log.debug("SQL:\n%s\nparams=%s", sql, mask_params(params))


class _TTLCache:
    """Thread-safe result cache: entries expire after `ttl_seconds`; when full, the least
    recently used entry is evicted (a hit makes an entry the most recently used)."""

    def __init__(self, ttl_seconds: int, max_entries: int = 512):
        self.ttl = ttl_seconds
        self.max_entries = max_entries
        self._data: OrderedDict[Any, tuple[float, QueryResult]] = OrderedDict()
        self._lock = threading.Lock()

    def get(self, key):
        if self.ttl <= 0:
            return None
        with self._lock:
            hit = self._data.get(key)
            if hit is None:
                return None
            if hit[0] <= time.monotonic():
                del self._data[key]
                return None
            self._data.move_to_end(key)
            return hit[1]

    def set(self, key, value: QueryResult) -> None:
        if self.ttl <= 0:
            return
        with self._lock:
            now = time.monotonic()
            self._data[key] = (now + self.ttl, value)
            self._data.move_to_end(key)
            if len(self._data) > self.max_entries:
                for stale in [k for k, (expires, _) in self._data.items() if expires <= now]:
                    del self._data[stale]
            while len(self._data) > self.max_entries:
                self._data.popitem(last=False)

    def clear(self) -> None:
        with self._lock:
            self._data.clear()

    def __len__(self) -> int:
        with self._lock:
            return len(self._data)


class DatabricksClient:
    """Runs parameterized SQL on a Databricks SQL warehouse.

    Auth: DATABRICKS_TOKEN if set, otherwise the Databricks SDK default chain
    (this is what a Databricks App's service principal uses automatically).
    """

    def __init__(self, settings: Settings):
        self.settings = settings
        self._pool: queue.LifoQueue = queue.LifoQueue(maxsize=settings.pool_size)
        self.cache = _TTLCache(settings.cache_ttl_seconds)

    # ---- connections --------------------------------------------------- #
    def _connect(self):
        self.settings.require_connection_settings()
        from databricks import sql  # imported lazily so the rest of the package works without it

        kwargs: dict[str, Any] = {
            "server_hostname": self.settings.server_hostname,
            "http_path": self.settings.http_path,
        }
        if self.settings.token:
            kwargs["access_token"] = self.settings.token
        else:
            from databricks.sdk.core import Config
            cfg = Config()
            kwargs["credentials_provider"] = lambda: cfg.authenticate
        return sql.connect(**kwargs)

    def _acquire(self):
        try:
            return self._pool.get_nowait(), True
        except queue.Empty:
            return self._connect(), False

    def _release(self, conn) -> None:
        try:
            self._pool.put_nowait(conn)
        except queue.Full:
            self._discard(conn)

    @staticmethod
    def _discard(conn) -> None:
        try:
            conn.close()
        except Exception:  # noqa: BLE001 - closing a broken connection may fail
            pass

    def close(self) -> None:
        while True:
            try:
                self._discard(self._pool.get_nowait())
            except queue.Empty:
                break

    # ---- queries ------------------------------------------------------- #
    def query(self, sql: str, params: dict[str, Any] | None = None,
              use_cache: bool = True, max_rows: int | None = None) -> QueryResult:
        """`max_rows` stops reading after that many rows (meta.truncated says so)."""
        params = params or {}
        key = (sql, tuple(sorted(params.items())), max_rows)
        started = time.perf_counter()
        if use_cache and (cached := self.cache.get(key)) is not None:
            _log_query("hit", started, cached, sql, params)
            return cached
        result = self._execute(sql, params, max_rows)
        if use_cache:
            self.cache.set(key, result)
        _log_query("miss" if use_cache else "bypass", started, result, sql, params)
        return result

    @staticmethod
    def _fetch(conn, sql: str, params: dict[str, Any], max_rows: int | None) -> QueryResult:
        with conn.cursor() as cursor:
            cursor.execute(sql, parameters=params or None)
            columns = [d[0] for d in cursor.description or []]
            types = [str(d[1]).lower() if d[1] else None for d in cursor.description or []]
            raw = cursor.fetchall() if max_rows is None else cursor.fetchmany(max_rows + 1)
        truncated = max_rows is not None and len(raw) > max_rows
        rows = [{c: _plain(v) for c, v in zip(columns, row)} for row in raw[:max_rows]]
        return QueryResult(columns, rows, column_types=types, meta={"truncated": True} if truncated else {})

    def _execute(self, sql: str, params: dict[str, Any], max_rows: int | None = None) -> QueryResult:
        for attempt in (1, 2):
            conn, reused = self._acquire()
            started = time.perf_counter()
            try:
                result = self._fetch(conn, sql, params, max_rows)
            except Exception as exc:  # noqa: BLE001
                self._discard(conn)
                if attempt == 1 and reused:  # pooled connection may have expired: retry once
                    log.info("Retrying query on a fresh connection after: %s", exc)
                    continue
                log.error("%s\nSQL:\n%s\nparams=%s", json.dumps({
                    "event": "query_failed", "request_id": request_id.get(),
                    "duration_ms": _ms(started), "error": str(exc)}), sql, mask_params(params))
                raise DatabaseError(str(exc)) from exc
            self._release(conn)
            return result
        raise DatabaseError("Query failed after retry.")  # pragma: no cover
