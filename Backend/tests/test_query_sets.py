"""Item 7: /api/query-sets (GROUPING SETS) returns, per grouping, exactly what separate
/api/query calls return. Runs on DuckDB (SQLite has no GROUPING SETS)."""
from __future__ import annotations

import itertools
import math
import pathlib
import sys

import pytest

duckdb = pytest.importorskip("duckdb")
pytest.importorskip("sqlglot")

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[1]))
sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))

from duck import duck_service, load_table  # noqa: E402
from ia_backend.errors import QueryError  # noqa: E402
from ia_backend.semantic_model import DERIVED_SOURCE_COLUMNS  # noqa: E402
from ia_backend.service import InsightAcceleratorService  # noqa: E402
from test_backend import COLUMNS, ROWS  # noqa: E402

MEASURES = ["new_patients_written", "pct_initiate_paid", "pct_initiate_sp_excludes_ft",
            "avg_days_between_fills", "pct_discontinued"]
DIMS = ["enrolling_hcp_region", "src_table", "prgrm_nm", "current_status", "enrollment_by_month"]
FILTERS = [
    {},
    {"enrolling_hcp_region": ["East", None]},
    {"prgrm_nm": {"not_in": ["PAP"]}, "enrollment_date": {"between": ["2025-03-01", "2025-08-31"]}},
    {"src_table": "SD"},
]


@pytest.fixture(scope="module")
def conn():
    c = duckdb.connect()
    load_table(c, "sample_data", [col for col in COLUMNS if col not in DERIVED_SOURCE_COLUMNS], ROWS, text=True)
    return c


def _svc(conn, **flags) -> InsightAcceleratorService:
    return duck_service(conn, "sample_data", **flags)


def _same(a, b) -> bool:
    if isinstance(a, float) and isinstance(b, float):
        return math.isclose(a, b, rel_tol=1e-12, abs_tol=1e-12)
    return a == b


def _assert_rows_equal(new: list[dict], old: list[dict], where: str):
    assert len(new) == len(old), where
    for i, (n, o) in enumerate(zip(new, old)):
        assert n.keys() == o.keys(), where
        assert all(_same(n[k], o[k]) for k in n), f"{where} row {i}: {n} != {o}"


def _matrix_sets(rows: list[str], column: str | None, measure: str) -> list[dict]:
    """The groupings a matrix visual asks for (levels, row totals, column totals, grand total),
    each with a total order so both paths must agree row by row."""
    def spec(dims):
        return {"dimensions": dims, "order_by": [f"-{measure}", *dims]}
    col = [column] if column else []
    sets = [spec(rows[:n] + col) for n in range(1, len(rows) + 1)]
    if column:
        sets += [spec(rows[:n]) for n in range(1, len(rows) + 1)] + [spec(col)]
    return sets + [{"dimensions": [], "order_by": []}]


CASES = [
    (["enrolling_hcp_region"], None),
    (["enrolling_hcp_region", "prgrm_nm"], "src_table"),
    (["src_table", "current_status", "prgrm_nm"], "enrolling_hcp_region"),
    (["enrollment_by_month"], "src_table"),
    (["prgrm_nm", "enrolling_hcp_region", "current_status", "enrollment_by_month"], "src_table"),
]


@pytest.mark.parametrize("filters", FILTERS)
@pytest.mark.parametrize("rows,column", CASES)
def test_each_set_matches_a_separate_query(conn, rows, column, filters):
    svc = _svc(conn)
    measures = MEASURES[:3] if column else MEASURES
    sets = _matrix_sets(rows, column, measures[0])
    dims = rows + ([column] if column else [])
    got = svc.query_sets(measures, dims, sets, filters, limit=5000)
    assert [s["dimensions"] for s in got["sets"]] == [s["dimensions"] for s in sets]
    assert [f["name"] for f in got["fields"]] == [*dims, *measures]
    for spec, result in zip(sets, got["sets"]):
        old = svc.query(measures, spec["dimensions"], filters, spec["order_by"], 5000 if spec["dimensions"] else None)
        _assert_rows_equal(result["rows"], old.rows, f"set {spec['dimensions']}")
        assert result["truncated"] is False


def test_frontend_order_by_first_measure_only(conn):
    """The frontend orders by the first measure alone: rows tie, so compare the order of the
    sort key and the rows as a whole."""
    svc = _svc(conn)
    measures = ["new_patients_written", "pct_initiate_paid"]
    sets = [["prgrm_nm", "src_table"], ["prgrm_nm"], ["src_table"], []]
    got = svc.query_sets(measures, ["prgrm_nm", "src_table"], sets, {}, ["-new_patients_written"], 5000)
    for dims, result in zip(sets, got["sets"]):
        old = svc.query(measures, dims, {}, ["-new_patients_written"] if dims else None).rows
        key = [r["new_patients_written"] for r in result["rows"]]
        assert all(_same(a, r["new_patients_written"]) for a, r in zip(key, old)) and len(key) == len(old)
        assert all(a >= b - 1e-9 for a, b in zip(key, key[1:]))  # largest first

        def canon(rows):  # rows as a whole, tied rows in any order
            return sorted(rows, key=lambda r: tuple(repr(r[d]) for d in dims))
        _assert_rows_equal(canon(result["rows"]), canon(old), str(dims))


def test_real_blanks_are_kept_apart_from_subtotals(conn):
    svc = _svc(conn)
    got = svc.query_sets(["new_patients_written"], ["enrolling_hcp_region", "prgrm_nm"],
                         [["enrolling_hcp_region", "prgrm_nm"], ["enrolling_hcp_region"], []], {}, limit=5000)
    by_region = got["sets"][1]["rows"]
    assert None in [r["enrolling_hcp_region"] for r in by_region]  # "(Blank)" region is a real row
    assert all(set(r) == {"enrolling_hcp_region", "new_patients_written"} for r in by_region)
    assert got["sets"][2]["rows"] == [{"new_patients_written": pytest.approx(
        sum(r["new_patients_written"] for r in by_region))}]
    blank_detail = [r for r in got["sets"][0]["rows"] if r["enrolling_hcp_region"] is None and r["prgrm_nm"] is None]
    assert blank_detail  # (Blank) x (Blank) exists and is not mistaken for a subtotal


def test_each_set_keeps_its_own_limit_and_reports_truncation(conn):
    svc = _svc(conn)
    sets = [{"dimensions": ["enrollment_by_month", "src_table"], "order_by": ["enrollment_by_month", "src_table"]},
            {"dimensions": ["src_table"], "order_by": ["src_table"]}]
    got = svc.query_sets(["new_patients_written"], ["enrollment_by_month", "src_table"], sets, {}, limit=4)
    detail, small = got["sets"]
    old = svc.query(["new_patients_written"], ["enrollment_by_month", "src_table"], {},
                    ["enrollment_by_month", "src_table"], 4).rows
    _assert_rows_equal(detail["rows"], old, "detail")
    assert detail["truncated"] is True and len(detail["rows"]) == 4
    assert small["truncated"] is False and len(small["rows"]) == 3  # SP, HUB, SD


def test_flag_off_runs_one_query_per_set_with_the_same_result(conn):
    on, off = _svc(conn), _svc(conn, use_grouping_sets=False)
    sets = _matrix_sets(["enrolling_hcp_region", "prgrm_nm"], "src_table", "new_patients_written")
    args = (MEASURES[:3], ["enrolling_hcp_region", "prgrm_nm", "src_table"], sets, FILTERS[2])
    a, b = on.query_sets(*args, limit=5000), off.query_sets(*args, limit=5000)
    for x, y in zip(a["sets"], b["sets"]):
        _assert_rows_equal(x["rows"], y["rows"], str(x["dimensions"]))
        assert x["truncated"] == y["truncated"]
    queries_before = len(on.client.queries)
    on.query_sets(*args, limit=5000)
    assert len(on.client.queries) - queries_before == 1  # one warehouse query for all 7 sets


def test_every_row_number_is_ordered(conn):
    """Databricks rejects ROW_NUMBER() without ORDER BY (DuckDB accepts it), so sets sent
    without a sort order, like the grand total, still rank by something."""
    svc = _svc(conn)
    sets = [{"dimensions": ["enrolling_hcp_region"], "order_by": ["-new_patients_written"]},
            {"dimensions": ["src_table"], "order_by": []}, {"dimensions": [], "order_by": []}]
    result = svc.query_sets(["new_patients_written"], ["enrolling_hcp_region", "src_table"], sets, limit=5000)
    sql, _ = svc.client.queries[-1]
    windows = sql.split("ROW_NUMBER()")[1:]
    assert len(windows) == 3 and all(w.split(")", 1)[0].count("ORDER BY") == 1 for w in windows)
    assert [len(s["rows"]) for s in result["sets"]][2] == 1


def test_filter_values_are_parameters(conn):
    svc = _svc(conn)
    svc.query_sets(["new_patients_written"], ["src_table"], [["src_table"]], {"prgrm_nm": "x'); DROP TABLE t; --"})
    sql, params = svc.client.queries[-1]
    assert "DROP" not in sql and "DROP TABLE" in list(params.values())[0]


@pytest.mark.parametrize("call", [
    lambda s: s.query_sets(["new_patients_written"], DIMS + ["enrolling_hcp_area", "enrolling_hcp_territory"], [[]]),
    lambda s: s.query_sets(["new_patients_written"], ["src_table"], [["src_table"]] * 17),
    lambda s: s.query_sets(["new_patients_written"], ["src_table"], [["prgrm_nm"]]),
    lambda s: s.query_sets(["new_patients_written"], ["src_table"], []),
    lambda s: s.query_sets(["new_patients_written"], ["src_table; DROP"], [[]]),
    lambda s: s.query_sets(["new_patients_written"], ["src_table", "prgrm_nm"],
                           [{"dimensions": ["src_table"], "order_by": ["prgrm_nm"]}]),
])
def test_rejects_invalid_requests(conn, call):
    with pytest.raises(QueryError):
        call(_svc(conn))


def test_every_combination_of_three_dimensions(conn):
    svc = _svc(conn)
    measures = ["new_patients_written", "pct_initiate_therapy"]
    for dims in itertools.combinations(DIMS, 3):
        dims = list(dims)
        sets = [{"dimensions": list(c), "order_by": list(c)}
                for n in range(len(dims) + 1) for c in itertools.combinations(dims, n)]
        got = svc.query_sets(measures, dims, sets, FILTERS[1], limit=5000)
        for spec, result in zip(sets, got["sets"]):
            old = svc.query(measures, spec["dimensions"], FILTERS[1], spec["order_by"] or None).rows
            _assert_rows_equal(result["rows"], old, f"{dims} -> {spec['dimensions']}")
