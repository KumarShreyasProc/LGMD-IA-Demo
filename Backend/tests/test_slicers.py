"""Item 8: slicer values in one scan return exactly what one DISTINCT query per slicer returns
(values, sort order, blanks, the limit). Runs on DuckDB with the dialect hook in duck.py."""
from __future__ import annotations

import logging
import pathlib
import sys

import pytest

duckdb = pytest.importorskip("duckdb")
pytest.importorskip("sqlglot")

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[1]))
sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))

from duck import duck_service, load_table  # noqa: E402
from ia_backend.semantic_model import DERIVED_SOURCE_COLUMNS, MODEL  # noqa: E402
from test_backend import COLUMNS, ROWS, _service  # noqa: E402

SLICERS = ["enrolling_hcp_region", "prgrm_nm", "src_table", "current_status", "crx_ptnt_id", "initiated_therapy"]
FILTERS = [
    {},
    {"enrolling_hcp_region": ["East"], "src_table": ["SD"]},
    {"prgrm_nm": {"not_in": ["PAP", None]}, "enrollment_date": {"between": ["2025-03-01", "2025-08-31"]}},
    {"current_status": {"contains": "disc"}, "enrolling_hcp_region": [None, "West"]},
    {"crx_ptnt_id": {"is_null": False}, "initiated_therapy": 1},
    {"enrolling_hcp_region": {"is_null": True}},
    {"first_fill_date": {"is_null": True}, "prgrm_nm": "Commercial"},
]


@pytest.fixture(scope="module")
def services():
    conn = duckdb.connect()
    load_table(conn, "sample_data", [c for c in COLUMNS if c not in DERIVED_SOURCE_COLUMNS], ROWS, text=True)
    return duck_service(conn), duck_service(conn, use_single_scan_slicers=False)


@pytest.mark.parametrize("limit", [500, 3, 2, 1])
@pytest.mark.parametrize("filters", FILTERS)
def test_one_scan_matches_one_query_per_slicer(services, filters, limit):
    scan, separate = services
    got = scan.filter_options(SLICERS, filters, limit)
    expected = separate.filter_options(SLICERS, filters, limit)
    assert list(got) == SLICERS and got == expected


def test_blank_comes_last_and_only_within_the_limit(services):
    scan, _ = services
    regions = scan.filter_options(["enrolling_hcp_region"], {}, 500)["enrolling_hcp_region"]
    assert regions == ["Central", "East", "West", None]
    assert scan.filter_options(["enrolling_hcp_region"], {}, 3)["enrolling_hcp_region"] == ["Central", "East", "West"]


def test_one_query_for_ordinary_slicers_and_one_per_id_slicer(services):
    scan, _ = services
    before = len(scan.client.queries)
    scan.filter_options(SLICERS, FILTERS[1])
    sql = [q for q, _ in scan.client.queries[before:]]
    assert len(sql) == 2  # the shared scan + crx_ptnt_id (high cardinality)
    assert sum("collect_set" in q or "list(DISTINCT" in q for q in sql) == 1
    assert MODEL.dimension("crx_ptnt_id").high_cardinality and not MODEL.dimension("prgrm_nm").high_cardinality


def test_filter_values_are_parameters(services):
    scan, _ = services
    scan.filter_options(["prgrm_nm", "src_table"], {"prgrm_nm": "x'); DROP TABLE t; --"})
    sql, params = scan.client.queries[-1]
    assert "DROP" not in sql and "DROP TABLE" in list(params.values())[0]


def test_rejected_scan_falls_back_to_one_query_per_slicer(caplog):
    svc = _service()  # SQLite: no collect_set
    with caplog.at_level(logging.WARNING, logger="ia_backend.service"):
        first = svc.filter_options(["enrolling_hcp_region", "src_table"])
    assert any("Single-scan slicer query failed" in r.getMessage() for r in caplog.records)
    assert first["src_table"] == sorted({r["src_table"] for r in ROWS})
    before = len(svc.client.queries)
    svc.filter_options(["enrolling_hcp_region", "src_table"])
    assert len(svc.client.queries) - before == 2  # no second attempt at the scan


def test_scan_accepts_numpy_arrays_like_the_databricks_connector():
    """databricks-sql-connector returns ARRAY columns as numpy arrays (seen in production)."""
    import datetime as dt

    import numpy as np

    from ia_backend.db import DatabricksClient, _plain
    from ia_backend.config import Settings

    assert _plain(np.array(["b", "a"], dtype=object)) == ["b", "a"]
    assert _plain(np.array([1.0, 2.0])) == [1.0, 2.0] and type(_plain(np.array([1.0]))[0]) is float
    assert _plain(np.array(["2025-01-01"], dtype="datetime64[D]")) == [dt.date(2025, 1, 1)]
    assert _plain(np.array([], dtype=object)) == []

    class Cursor:
        description = [("prgrm_nm__values", "array"), ("prgrm_nm__blank", "int"),
                       ("src_table__values", "array"), ("src_table__blank", "int")]

        def __enter__(self):
            return self

        def __exit__(self, *exc):
            return False

        def execute(self, sql, parameters=None):
            pass

        def fetchall(self):
            return [(np.array(["Commercial", "PAP"], dtype=object), 1, np.array([], dtype=object), 0)]

    class Conn:
        def cursor(self):
            return Cursor()

        def close(self):
            pass

    client = DatabricksClient(Settings(cache_ttl_seconds=0))
    client._connect = Conn
    svc = _service()
    svc.resolve_source()
    svc.client = client
    try:
        assert svc.filter_options(["prgrm_nm", "src_table"]) == {"prgrm_nm": ["Commercial", "PAP", None],
                                                                 "src_table": []}
    finally:
        client.close()
