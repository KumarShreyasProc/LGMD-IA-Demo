"""Item 6: the startup cache preload."""
from __future__ import annotations

import logging
import pathlib
import re
import sys

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[1]))
sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))

from ia_backend.preload import (CHART_SLICERS, DETAIL_SLICERS, SLICER_REQUESTS, SUMMARY_SLICER_GROUPS,  # noqa: E402
                                warm_cache)
from test_backend import _service  # noqa: E402

MODEL_TS = pathlib.Path(__file__).resolve().parents[2] / "Frontend" / "src" / "config" / "model.ts"


def _block(source: str, name: str) -> str:
    start = source.index(f"export const {name}")
    return source[start:source.index("];", start)]


def test_preload_lists_match_the_frontend():
    ts = MODEL_TS.read_text(encoding="utf-8")
    groups = [re.findall(r"\{ id: '([^']+)'", g)
              for g in re.findall(r"filters: \[(.*?)\]", _block(ts, "FILTER_GROUPS") + "]", re.S)]
    assert [g for g in groups if g] == SUMMARY_SLICER_GROUPS
    detail = [d for line in re.findall(r"filters: \[([^\]]*)\]", _block(ts, "DETAIL_FILTER_GROUPS"))
              for d in re.findall(r"'([^']+)'", line)]
    assert detail == DETAIL_SLICERS
    assert re.findall(r"\{ id: '([^']+)'", _block(ts, "CHART_FILTERS")) == CHART_SLICERS


def test_warm_cache_runs_the_frontend_requests():
    svc = _service()
    calls = []
    svc.filter_options = lambda dims, filters: calls.append(("slicers", list(dims), filters))
    real_kpis = svc.kpis
    svc.kpis = lambda filters, measures: calls.append(("kpis", list(measures), filters)) or real_kpis(filters, measures)
    warm_cache(svc)
    assert [c[1] for c in calls if c[0] == "slicers"] == SLICER_REQUESTS
    assert ["data_refresh_date"] in [c[1] for c in calls if c[0] == "kpis"]
    assert all(c[2] == {} for c in calls)


def test_warm_cache_never_raises(caplog):
    svc = _service()

    def boom(*args, **kwargs):
        raise RuntimeError("warehouse down")

    svc.filter_options = svc.kpis = boom
    with caplog.at_level(logging.WARNING, logger="ia_backend.preload"):
        warm_cache(svc)  # must not raise
    assert sum("Cache preload failed" in r.getMessage() for r in caplog.records) == len(SLICER_REQUESTS) + 3
