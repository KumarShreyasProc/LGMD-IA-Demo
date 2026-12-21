"""The warehouse connection pool: idle timeout, maximum lifetime, background cleanup.
Fake connections and an injected clock, so nothing sleeps or needs Databricks."""
from __future__ import annotations

import itertools
import logging
import pathlib
import sys
import threading

import pytest

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[1]))

from ia_backend.config import Settings  # noqa: E402
from ia_backend.db import DatabricksClient  # noqa: E402
from ia_backend.errors import ConfigError, DatabaseError  # noqa: E402

IDLE, LIFETIME = 300, 1800


class FakeCursor:
    def __init__(self, conn):
        self.conn = conn
        self.description = [("n", "int")]

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def execute(self, sql, parameters=None):
        if self.conn.broken:
            raise RuntimeError("session expired")
        self.conn.queries += 1

    def fetchall(self):
        return [(1,)]


class FakeConn:
    ids = itertools.count(1)

    def __init__(self):
        self.id = next(self.ids)
        self.closed = False
        self.broken = False
        self.queries = 0

    def cursor(self):
        return FakeCursor(self)

    def close(self):
        self.closed = True


class Clock:
    def __init__(self):
        self.now = 1000.0

    def __call__(self):
        return self.now


@pytest.fixture
def pool():
    clock = Clock()
    client = DatabricksClient(Settings(pool_size=4, pool_idle_timeout_seconds=IDLE,
                                       pool_max_lifetime_seconds=LIFETIME, cache_ttl_seconds=0),
                              clock=clock, cleanup_interval=3600)
    opened: list[FakeConn] = []

    def connect():
        conn = FakeConn()
        opened.append(conn)
        return conn

    client._connect = connect
    yield client, clock, opened
    client.close()


def test_idle_connection_is_closed_and_replaced(pool):
    client, clock, opened = pool
    client.query("SELECT 1")
    first = opened[0]
    clock.now += IDLE + 1
    client.query("SELECT 1")
    assert first.closed and first.queries == 1
    assert len(opened) == 2 and opened[1].queries == 1
    assert client.stats["closed_idle"] == 1 and client.stats["reused"] == 0


def test_connection_younger_than_the_timeout_is_reused(pool):
    client, clock, opened = pool
    client.query("SELECT 1")
    clock.now += IDLE - 1
    client.query("SELECT 1")
    assert len(opened) == 1 and opened[0].queries == 2 and not opened[0].closed
    assert client.stats["reused"] == 1


def test_idle_clock_restarts_on_each_use(pool):
    client, clock, opened = pool
    for _ in range(5):  # used every 200 s: never idle 300 s, though 1000 s pass
        client.query("SELECT 1")
        clock.now += 200
    assert len(opened) == 1


def test_connection_past_max_lifetime_is_closed_on_release(pool):
    client, clock, opened = pool
    conn, reused = client._acquire()
    clock.now += LIFETIME + 1  # a long-running query: busy, but too old to pool again
    client._release(conn)
    assert conn.closed and client.pool_stats()["idle"] == 0
    assert client.stats["closed_lifetime"] == 1


def test_old_connection_in_the_pool_is_not_handed_out(pool):
    client, clock, opened = pool
    for _ in range(8):  # used every 290 s: never idle; the 8th use (2,030 s old) is past its lifetime
        client.query("SELECT 1")
        clock.now += 290
    assert opened[0].closed and len(opened) == 2
    assert client.stats["closed_lifetime"] == 1


def test_acquire_skips_every_stale_entry(pool):
    client, clock, opened = pool
    conns = [client._acquire()[0] for _ in range(3)]
    for c in conns:
        client._release(c)
    clock.now += IDLE + 1
    fresh, reused = client._acquire()
    assert not reused and fresh is opened[3] and all(c.closed for c in conns)
    assert client.pool_stats()["idle"] == 0


def test_cleanup_closes_idle_pooled_connections_but_never_borrowed_ones(pool, caplog):
    client, clock, opened = pool
    pooled = [client._acquire()[0] for _ in range(2)]
    borrowed, _ = client._acquire()
    for c in pooled:
        client._release(c)
    clock.now += IDLE + 1
    with caplog.at_level(logging.DEBUG, logger="ia_backend.db"):
        assert client.cleanup() == 2
    assert all(c.closed for c in pooled) and not borrowed.closed
    assert any("Pool cleanup closed 2" in r.getMessage() for r in caplog.records)
    client._release(borrowed)  # returned after the cleanup: young, just used, so it is pooled
    assert client.pool_stats()["idle"] == 1 and not borrowed.closed


def test_cleanup_keeps_fresh_connections(pool):
    client, clock, opened = pool
    conn, _ = client._acquire()
    client._release(conn)
    clock.now += IDLE - 1
    assert client.cleanup() == 0 and not conn.closed and client.pool_stats()["idle"] == 1


def test_background_thread_runs_cleanup_and_survives_errors(caplog):
    clock = Clock()
    client = DatabricksClient(Settings(), clock=clock, cleanup_interval=0.01)
    ran = threading.Event()
    calls = []

    def flaky_cleanup():
        calls.append(1)
        if len(calls) == 1:
            raise RuntimeError("boom")
        ran.set()
        return 0

    client.cleanup = flaky_cleanup
    with caplog.at_level(logging.ERROR, logger="ia_backend.db"):
        assert ran.wait(2), "cleanup thread stopped after an error"
    assert any("cleanup failed" in r.getMessage() for r in caplog.records)
    client.close()
    assert not client._cleaner.is_alive()


def test_close_stops_the_thread_and_closes_the_pool(pool):
    client, clock, opened = pool
    conns = [client._acquire()[0] for _ in range(3)]
    borrowed = conns.pop()
    for c in conns:
        client._release(c)
    client.close()
    assert not client._cleaner.is_alive() and client._stop.is_set()
    assert all(c.closed for c in conns) and client.pool_stats()["idle"] == 0
    client._release(borrowed)  # a query that finishes during shutdown is closed, not pooled
    assert borrowed.closed and client.pool_stats()["idle"] == 0


def test_stale_reused_connection_is_retried_on_a_fresh_one(pool):
    client, clock, opened = pool
    client.query("SELECT 1")
    opened[0].broken = True  # the warehouse dropped the session; within the idle timeout
    assert client.query("SELECT 1").rows == [{"n": 1}]
    assert opened[0].closed and len(opened) == 2 and opened[1].queries == 1
    assert client.stats["closed_error"] == 1


def test_a_new_connection_that_fails_is_not_retried(pool):
    client, clock, opened = pool
    original = client._connect

    def broken():
        conn = original()
        conn.broken = True
        return conn

    client._connect = broken
    with pytest.raises(DatabaseError):
        client.query("SELECT 1")
    assert len(opened) == 1 and opened[0].closed


def test_pool_size_still_caps_idle_connections(pool):
    client, clock, opened = pool
    conns = [client._acquire()[0] for _ in range(6)]
    for c in conns:
        client._release(c)
    assert client.pool_stats()["idle"] == 4 and sum(c.closed for c in conns) == 2
    assert client.stats["closed_pool_full"] == 2


def test_health_reports_the_pool(pool):
    from test_backend import _service
    client, _, _ = pool
    svc = _service()
    svc.client.pool_stats = client.pool_stats
    assert svc.health_check()["pool"] == {"idle": 0, "opened": 0, "reused": 0, "closed_idle": 0,
                                          "closed_lifetime": 0}


@pytest.mark.parametrize("name,value", [("IA_POOL_IDLE_TIMEOUT_SECONDS", "0"),
                                        ("IA_POOL_MAX_LIFETIME_SECONDS", "-5"),
                                        ("IA_POOL_IDLE_TIMEOUT_SECONDS", "soon")])
def test_settings_must_be_positive_numbers(monkeypatch, name, value):
    monkeypatch.setenv(name, value)
    with pytest.raises(ConfigError):
        Settings.from_env()


def test_settings_defaults(monkeypatch):
    monkeypatch.delenv("IA_POOL_IDLE_TIMEOUT_SECONDS", raising=False)
    monkeypatch.delenv("IA_POOL_MAX_LIFETIME_SECONDS", raising=False)
    s = Settings.from_env()
    assert (s.pool_idle_timeout_seconds, s.pool_max_lifetime_seconds) == (300, 1800)
