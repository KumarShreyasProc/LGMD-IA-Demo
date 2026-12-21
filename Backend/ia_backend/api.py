"""REST API for the dashboard frontend. Interactive docs at /docs once running."""
from __future__ import annotations

import csv
import logging
import datetime as dt
import io
from typing import Any, Iterable, Iterator, Literal

from fastapi import APIRouter, FastAPI, Request
from fastapi.responses import JSONResponse, StreamingResponse
from pydantic import BaseModel, Field

from .errors import ConfigError, DatabaseError, QueryError
from .query_builder import MAX_AGGREGATE_ROWS
from .request_context import request_id
from .service import InsightAcceleratorService

log = logging.getLogger(__name__)
router = APIRouter(prefix="/api", tags=["Insight Accelerator"])

DEFAULT_QUERY_LIMIT = 5_000  # /api/query rows when the request gives no limit

FILTER_HELP = (
    'Keyed by dimension name, e.g. {"enrolling_hcp_region": ["East", "West"], '
    '"enrollment_date": {"between": ["2025-01-01", "2025-06-30"]}, "prgrm_nm": {"not_in": ["Free Trial"]}}. '
    "Operators: eq ne gt gte lt lte in not_in between is_null contains. Use null for (Blank)."
)


def _service(request: Request) -> InsightAcceleratorService:
    return request.app.state.service


class Filtered(BaseModel):
    filters: dict[str, Any] = Field(default_factory=dict, description=FILTER_HELP)


class QueryRequest(Filtered):
    measures: list[str] = Field(default_factory=list)
    dimensions: list[str] = Field(default_factory=list)
    order_by: list[str] = Field(default_factory=list, description='"-name" or "name desc" for descending')
    limit: int | None = Field(None, ge=1, description=f"Defaults to {DEFAULT_QUERY_LIMIT}; at most {MAX_AGGREGATE_ROWS}")


class GroupingSetSpec(BaseModel):
    dimensions: list[str] = Field(default_factory=list)
    order_by: list[str] | None = Field(None, description="Default: the request's order_by")


class QuerySetsRequest(Filtered):
    measures: list[str] = Field(default_factory=list)
    dimensions: list[str] = Field(default_factory=list, description="Every dimension any set uses (at most 6)")
    sets: list[GroupingSetSpec] = Field(..., description="Groupings to return (at most 16); [] = grand total")
    order_by: list[str] = Field(default_factory=list)
    limit: int | None = Field(None, ge=1, description=f"Rows per set; defaults to {DEFAULT_QUERY_LIMIT}")


class KpiRequest(Filtered):
    measures: list[str] | None = None


class BreakdownRequest(Filtered):
    dimension: str
    measures: list[str] | None = None
    order_by: list[str] | None = None
    top_n: int | None = Field(25, ge=1)


class TrendRequest(Filtered):
    date_basis: Literal["enrollment", "first_fill", "first_not_ft", "first_paid", "status_change"] = "enrollment"
    grain: Literal["week", "month", "quarter", "year"] = "month"
    measures: list[str] | None = None
    start: dt.date | None = None
    end: dt.date | None = None


class PatientsRequest(Filtered):
    columns: list[str] | None = None
    order_by: list[str] | None = None
    limit: int = Field(100, ge=1, le=10_000)
    offset: int = Field(0, ge=0)


class PatientsExportRequest(Filtered):
    columns: list[str] | None = None
    order_by: list[str] | None = None
    labels: dict[str, str] = Field(default_factory=dict, description="Header text per column (default: column name)")


class FilterOptionsRequest(Filtered):
    dimensions: list[str] | None = None
    limit: int = Field(500, ge=1, le=10_000)


@router.get("/health")
def health():
    return {"status": "ok"}


@router.get("/health/db")
def health_db(request: Request):
    """Checks the warehouse connection and that the source table has the expected columns."""
    return _service(request).health_check()


@router.get("/meta")
def meta(request: Request):
    """All dimensions, measures (with formats) and dashboard defaults."""
    return _service(request).meta()


@router.post("/query")
def query(body: QueryRequest, request: Request):
    return _service(request).query(body.measures, body.dimensions, body.filters,
                                   body.order_by, body.limit or DEFAULT_QUERY_LIMIT).as_dict()


@router.post("/query-sets")
def query_sets(body: QuerySetsRequest, request: Request):
    """Several groupings in one query (matrix levels, subtotals, grand total). Each set's rows are
    what /api/query returns for that grouping; `truncated` = it had more than `limit` rows."""
    sets = [s.model_dump(exclude_none=True) for s in body.sets]
    return _service(request).query_sets(body.measures, body.dimensions, sets, body.filters,
                                        body.order_by, body.limit or DEFAULT_QUERY_LIMIT)


@router.post("/kpis")
def kpis(body: KpiRequest, request: Request):
    return _service(request).kpis(body.filters, body.measures)


@router.post("/breakdown")
def breakdown(body: BreakdownRequest, request: Request):
    return _service(request).breakdown(body.dimension, body.measures, body.filters,
                                       body.top_n, body.order_by).as_dict()


@router.post("/trend")
def trend(body: TrendRequest, request: Request):
    return _service(request).trend(body.date_basis, body.grain, body.measures, body.filters,
                                   body.start, body.end).as_dict()


@router.post("/funnel")
def funnel(body: Filtered, request: Request):
    return {"stages": _service(request).funnel(body.filters)}


@router.post("/patients")
def patients(body: PatientsRequest, request: Request):
    return _service(request).patients(body.columns, body.filters, body.order_by,
                                      body.limit, body.offset)


@router.post("/patients/export")
def patients_export(body: PatientsExportRequest, request: Request):
    """CSV of the patient table for these filters and columns (first 10,000 rows)."""
    result = _service(request).patients_export(body.columns, body.filters, body.order_by)
    header = [body.labels.get(c, c) for c in result.columns]
    return StreamingResponse(
        csv_lines(header, ([row[c] for c in result.columns] for row in result.rows)),
        media_type="text/csv; charset=utf-8",
        headers={"Content-Disposition": 'attachment; filename="patient-detail.csv"'})


# Spreadsheet apps run a cell that starts with one of these as a formula (CSV injection).
_FORMULA_START = ("=", "+", "-", "@", "\t", "\r")


def csv_cell(value: Any) -> str:
    """One CSV value: blanks empty, dates ISO, and a leading formula character neutralised with '."""
    if value is None:
        return ""
    text = value.isoformat() if isinstance(value, (dt.date, dt.datetime)) else str(value)
    return "'" + text if text.startswith(_FORMULA_START) else text


def csv_lines(header: list[str], rows: Iterable[list[Any]]) -> Iterator[str]:
    buffer = io.StringIO()
    writer = csv.writer(buffer, lineterminator="\n")

    def line(values) -> str:
        writer.writerow([csv_cell(v) for v in values])
        text = buffer.getvalue()
        buffer.seek(0)
        buffer.truncate()
        return text

    yield "\ufeff" + line(header)  # BOM: Excel then reads the file as UTF-8
    for row in rows:
        yield line(row)


@router.post("/filter-options")
def filter_options(body: FilterOptionsRequest, request: Request):
    return {"options": _service(request).filter_options(body.dimensions, body.filters, body.limit)}


@router.post("/patients-on-drug")
def patients_on_drug(body: Filtered, request: Request):
    """Monthly patients on drug, discontinuations and launch-cohort cumulative discontinuation."""
    return _service(request).patients_on_drug(body.filters)


@router.post("/cache/clear")
def clear_cache(request: Request):
    """Call after the table is refreshed to drop cached results immediately."""
    client = _service(request).client
    if hasattr(client, "cache"):
        client.cache.clear()
    return {"status": "cleared"}


def register_error_handlers(app: FastAPI) -> None:
    @app.exception_handler(QueryError)
    async def _query_error(_: Request, exc: QueryError):
        return JSONResponse(status_code=400, content={"error": "invalid_request", "detail": str(exc)})

    # Server-side failures: the full error goes to the log, the browser gets a generic message
    # and the request ID to quote (warehouse errors can echo SQL and filter values).
    @app.exception_handler(DatabaseError)
    async def _database_error(_: Request, exc: DatabaseError):
        log.error("Databricks error (request %s): %s", request_id.get(), exc)
        return server_error(502, "databricks_error", "The data warehouse could not run the query.")

    @app.exception_handler(ConfigError)
    async def _config_error(_: Request, exc: ConfigError):
        log.error("Configuration error (request %s): %s", request_id.get(), exc)
        return server_error(500, "configuration", "The app is not configured correctly.")


def server_error(status: int, error: str, message: str) -> JSONResponse:
    rid = request_id.get()
    return JSONResponse(status_code=status, content={
        "error": error, "detail": f"{message} Reference: {rid}" if rid else message, "request_id": rid})
