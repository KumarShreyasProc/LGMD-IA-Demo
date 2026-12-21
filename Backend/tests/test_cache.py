"""The backend's result cache: least-recently-used eviction with a TTL."""
from __future__ import annotations

import pathlib
import sys
import threading

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[1]))

from ia_backend import db  # noqa: E402
from ia_backend.db import QueryResult, _TTLCache  # noqa: E402


class _Clock:
    def __init__(self):
        self.now = 1000.0

    def __call__(self):
        return self.now


def _cache(monkeypatch, ttl=60, size=3):
    clock = _Clock()
    monkeypatch.setattr(db.time, "monotonic", clock)
    return _TTLCache(ttl, max_entries=size), clock


def _result(n):
    return QueryResult(["n"], [{"n": n}])


def test_hit_refreshes_recency(monkeypatch):
    cache, _ = _cache(monkeypatch)
    for k in "abc":
        cache.set(k, _result(k))
    assert cache.get("a").rows == [{"n": "a"}]  # "a" is now the most recent
    cache.set("d", _result("d"))
    assert cache.get("a") is not None and cache.get("b") is None


def test_least_recently_used_is_evicted(monkeypatch):
    cache, _ = _cache(monkeypatch)
    for k in "abcd":
        cache.set(k, _result(k))
    assert cache.get("a") is None
    assert [cache.get(k).rows[0]["n"] for k in "bcd"] == ["b", "c", "d"]
    assert len(cache) == 3


def test_expired_entries_are_not_returned(monkeypatch):
    cache, clock = _cache(monkeypatch, ttl=60)
    cache.set("a", _result("a"))
    clock.now += 59
    assert cache.get("a") is not None
    clock.now += 2
    assert cache.get("a") is None and len(cache) == 0


def test_expired_entries_go_before_live_ones_when_full(monkeypatch):
    cache, clock = _cache(monkeypatch, ttl=60, size=2)
    cache.set("old", _result(1))
    clock.now += 30
    cache.set("live", _result(2))
    cache.get("old")  # most recent, but about to expire
    clock.now += 31
    cache.set("new", _result(3))
    assert cache.get("live") is not None and cache.get("new") is not None and cache.get("old") is None


def test_zero_ttl_disables_the_cache(monkeypatch):
    cache, _ = _cache(monkeypatch, ttl=0)
    cache.set("a", _result("a"))
    assert cache.get("a") is None and len(cache) == 0


def test_thread_safe_under_concurrent_use():
    cache = _TTLCache(60, max_entries=50)

    def work(offset):
        for i in range(2000):
            key = (offset + i) % 120
            if cache.get(key) is None:
                cache.set(key, _result(key))

    threads = [threading.Thread(target=work, args=(n * 7,)) for n in range(8)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert len(cache) <= 50
