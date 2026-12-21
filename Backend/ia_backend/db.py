"""Databricks SQL warehouse access: connection pool, TTL cache, JSON-friendly results."""
from __future__ import annotations

import hashlib
import json
import logging
import threading
import time
from collections import OrderedDict
from dataclasses import dataclass, field
from decimal import Decimal
from typing import Any, Callable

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
    """Decimal -> int/float so JSON and charts get numbers, not strings. Arrays (the connector
    returns ARRAY columns as numpy arrays) -> lists of plain Python values."""
    if isinstance(value, Decimal):
        return int(value) if value == value.to_integral_value() else float(value)
    if hasattr(value, "tolist") and not isinstance(value, (str, bytes)):
        value = value.tolist()  # numpy array or scalar -> Python list / value
    if isinstance(value, (list, tuple)):
        return [_plain(v) for v in value]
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

    def __init__(self, settings: Settings, clock: Callable[[], float] = time.monotonic,
                 cleanup_interval: float = 60.0):
        self.settings = settings
        self.cache = _TTLCache(settings.cache_ttl_seconds)
        self._clock = clock
        # Idle connections, most recently returned last (LIFO): (conn, created_at, last_used_at).
        self._pool: list[tuple[Any, float, float]] = []
        self._created: dict[int, float] = {}   # id(conn) -> created_at, for borrowed connections
        self._lock = threading.Lock()
        self._closed = False
        self.stats = {"opened": 0, "reused": 0, "closed_idle": 0, "closed_lifetime": 0,
                      "closed_error": 0, "closed_pool_full": 0}
        self._stop = threading.Event()
        self._cleaner = threading.Thread(target=self._cleanup_loop, args=(cleanup_interval,),
                                         name="ia-pool-cleanup", daemon=True)
        self._cleaner.start()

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

    def _expired(self, created_at: float, last_used_at: float, now: float) -> str | None:
        """Why a pooled connection must close ("lifetime" / "idle"), or None if it can be reused."""
        if now - created_at > self.settings.pool_max_lifetime_seconds:
            return "lifetime"
        if now - last_used_at > self.settings.pool_idle_timeout_seconds:
            return "idle"
        return None

    def _acquire(self):
        """A pooled connection that is neither idle too long nor too old (reused=True), else a new one."""
        stale: list[tuple[Any, str]] = []
        found = None
        with self._lock:
            now = self._clock()
            while self._pool:
                conn, created_at, last_used_at = self._pool.pop()
                reason = self._expired(created_at, last_used_at, now)
                if reason:
                    stale.append((conn, reason))
                    continue
                found = (conn, created_at)
                self.stats["reused"] += 1
                break
        for conn, reason in stale:
            self._close(conn, reason)
        if found:
            conn, created_at = found
            with self._lock:
                self._created[id(conn)] = created_at
            return conn, True
        conn = self._connect()
        with self._lock:
            self.stats["opened"] += 1
            self._created[id(conn)] = self._clock()
        return conn, False

    def _release(self, conn) -> None:
        with self._lock:
            now = self._clock()
            created_at = self._created.pop(id(conn), now)
            if self._closed:
                reason = "pool_full"  # shutting down: nothing is pooled any more
            elif now - created_at > self.settings.pool_max_lifetime_seconds:
                reason = "lifetime"
            elif len(self._pool) >= self.settings.pool_size:
                reason = "pool_full"
            else:
                self._pool.append((conn, created_at, now))
                return
        self._close(conn, reason)

    def _close(self, conn, reason: str) -> None:
        with self._lock:
            self._created.pop(id(conn), None)
            self.stats[f"closed_{reason}"] += 1
        self._discard(conn)

    @staticmethod
    def _discard(conn) -> None:
        try:
            conn.close()
        except Exception:  # noqa: BLE001 - closing a broken connection may fail
            pass

    def cleanup(self) -> int:
        """Closes pooled connections that sat idle too long or passed their lifetime. Borrowed
        connections are not in the pool, so they are never touched. Returns how many closed."""
        with self._lock:
            now = self._clock()
            keep, stale = [], []
            for entry in self._pool:
                reason = self._expired(entry[1], entry[2], now)
                (stale if reason else keep).append((entry, reason))
            self._pool = [entry for entry, _ in keep]
        for (conn, _, _), reason in stale:
            self._close(conn, reason)
        if stale:
            log.debug("Pool cleanup closed %d connection(s): %s", len(stale),
                      ", ".join(sorted({reason for _, reason in stale})))
        return len(stale)

    def _cleanup_loop(self, interval: float) -> None:
        while not self._stop.wait(interval):
            try:
                self.cleanup()
            except Exception:  # noqa: BLE001 - the cleanup thread must never die
                log.exception("Connection pool cleanup failed")

    def pool_stats(self) -> dict[str, int]:
        with self._lock:
            return {"idle": len(self._pool), "opened": self.stats["opened"], "reused": self.stats["reused"],
                    "closed_idle": self.stats["closed_idle"], "closed_lifetime": self.stats["closed_lifetime"]}

    def close(self) -> None:
        """Stops the cleanup thread, then closes every pooled connection."""
        self._stop.set()
        if self._cleaner.is_alive() and self._cleaner is not threading.current_thread():
            self._cleaner.join(timeout=5)
        with self._lock:
            self._closed = True
            pooled, self._pool = self._pool, []
        for conn, _, _ in pooled:
            self._discard(conn)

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
                self._close(conn, "error")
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
