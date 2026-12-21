"""Item 4: a typed copy of the source table (Backend/sql/create_typed_table.sql) is read directly,
with no casting subquery, and returns exactly what the casting fallback returns."""
from __future__ import annotations

import logging
import pathlib
import sys

import pytest

duckdb = pytest.importorskip("duckdb")
pytest.importorskip("sqlglot")

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[1]))
sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))

from duck import DuckClient, load_table, to_duckdb  # noqa: E402
from ia_backend.config import Settings  # noqa: E402
from ia_backend.semantic_model import DERIVED_SOURCE_COLUMNS  # noqa: E402
from ia_backend.service import InsightAcceleratorService  # noqa: E402
from ia_backend.typed_table import template_plan  # noqa: E402
from test_backend import COLUMNS, ROWS, SQLITE_SAFE_MEASURES  # noqa: E402

TEXT_COLUMNS = [c for c in COLUMNS if c not in DERIVED_SOURCE_COLUMNS]  # a CSV upload lacks them


def _create_typed_copy(conn, sql: str) -> None:
    """Runs the generated CREATE TABLE … CLUSTER BY … AS SELECT on DuckDB (no CLUSTER BY there)."""
    head, select = sql.split("\nAS\n", 1)
    assert head.endswith("CLUSTER BY (enrollment_date, src_table, enrolling_hcp_region)")
    conn.execute("CREATE TABLE sample_data_typed AS " + to_duckdb(select.strip().rstrip(";")))


@pytest.fixture(scope="module")
def services():
    conn = duckdb.connect()
    load_table(conn, "sample_data", TEXT_COLUMNS, ROWS, text=True)
    fallback = InsightAcceleratorService(DuckClient(conn), Settings(source_table="sample_data"))
    fallback.resolve_source()
    _create_typed_copy(conn, fallback.source_plan.typed_table_sql("sample_data_typed"))
    typed = InsightAcceleratorService(DuckClient(conn), Settings(source_table="sample_data_typed"))
    typed.resolve_source()
    return fallback, typed


def test_typed_table_is_read_without_casting(services):
    fallback, typed = services
    assert "TRY_CAST" in fallback.builder.source_from and fallback.schema_info["typed_at_source"] is False
    assert typed.source_plan.fixes == {} and typed.schema_info["typed_at_source"] is True
    assert "CAST" not in typed.builder.source_from.split(" FROM ")[0].split("DATEDIFF")[0]
    # only the two date-dependent columns are still computed per query
    assert sorted(typed.source_plan.to_derive) == ["SP_Start_60d_include_rule", "SP_Start_60d_threshold"]


def test_fallback_logs_a_warning(caplog):
    conn = duckdb.connect()
    load_table(conn, "sample_data", TEXT_COLUMNS, ROWS[:5], text=True)
    svc = InsightAcceleratorService(DuckClient(conn), Settings(source_table="sample_data"))
    with caplog.at_level(logging.WARNING, logger="ia_backend.service"):
        svc.resolve_source()
    assert any("fallback in use" in r.getMessage() and r.levelno == logging.WARNING for r in caplog.records)


FILTERS = [
    {},
    {"enrolling_hcp_region": ["East", None]},
    {"prgrm_nm": {"not_in": ["PAP"]}, "enrollment_date": {"between": ["2025-03-01", "2025-08-31"]}},
    {"src_table": ["SP", "HUB"], "first_fill_date": {"is_null": False}},
    {"current_status": {"contains": "disc"}},
]


@pytest.mark.parametrize("filters", FILTERS)
def test_typed_table_returns_what_the_fallback_returns(services, filters):
    fallback, typed = services
    calls = [
        lambda s: s.kpis(filters, SQLITE_SAFE_MEASURES),
        lambda s: s.breakdown("enrolling_hcp_region", ["new_patients_written", "pct_initiate_paid"], filters).rows,
        lambda s: s.query(["new_patients_written", "pct_initiate_sp_excludes_ft"], ["prgrm_nm", "src_table"],
                          filters, ["prgrm_nm", "src_table"]).rows,
        lambda s: s.trend("enrollment", "month", ["new_patients_written"], filters).rows,
        lambda s: s.trend("first_fill", "quarter", ["new_patients_filled"], filters).rows,
        lambda s: s.query(["new_patients_written"], ["SP_Start_60d_include_rule", "EnrollmentQuarterStartDate"],
                          filters, ["EnrollmentQuarterStartDate", "SP_Start_60d_include_rule"]).rows,
        lambda s: s.patients(["crx_ptnt_id", "enrollment_date", "prgrm_nm"], filters,
                             ["crx_ptnt_id"], limit=40, offset=10),
        lambda s: s.filter_options(["prgrm_nm", "enrolling_hcp_region", "src_table"], filters),
    ]
    for call in calls:
        assert call(typed) == call(fallback)


def test_committed_sql_matches_the_generator():
    path = pathlib.Path(__file__).resolve().parents[1] / "sql" / "create_typed_table.sql"
    committed = path.read_text(encoding="utf-8")
    generated = template_plan("workspace.default.sample_data").typed_table_sql("workspace.default.sample_data_typed")
    assert committed.replace("\r\n", "\n").endswith(generated)


def test_text_column_holding_literal_null_keeps_its_nullif(services):
    conn = services[1].client.conn
    conn.execute("CREATE OR REPLACE TABLE typed_with_null AS SELECT * FROM sample_data_typed")
    conn.execute("UPDATE typed_with_null SET prgrm_nm = 'null' WHERE crx_ptnt_id = (SELECT MIN(crx_ptnt_id) FROM typed_with_null)")
    svc = InsightAcceleratorService(DuckClient(conn), Settings(source_table="typed_with_null"))
    svc.resolve_source()
    assert list(svc.source_plan.fixes) == ["prgrm_nm"] and svc.schema_info["typed_at_source"] is False
