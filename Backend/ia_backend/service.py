"""
Dashboard service: one method per kind of visual.

Framework-agnostic: the FastAPI routes in api.py call these methods, and a Dash
or Streamlit app can import and call them directly, e.g.

    service = InsightAcceleratorService(DatabricksClient(settings), settings)
    df = service.breakdown("enrolling_hcp_region").to_dataframe()
"""
from __future__ import annotations

import dataclasses
import datetime as dt
import logging
import threading
from concurrent.futures import ThreadPoolExecutor
from typing import Any, Iterable, Mapping

from .config import Settings, check_table_name, quote_table
from .db import QueryResult
from .errors import DatabaseError
from .request_context import submit
from .query_builder import (LEVEL, MAX_AGGREGATE_ROWS, MAX_DETAIL_ROWS, GroupingSet, QueryBuilder, SqlQuery,
                            grouping_level, merge_filters, quote_ident)
from .semantic_model import DATE_BASES, DERIVED_SOURCE_COLUMNS, MODEL, QUERY_TIME_COLUMNS, SemanticModel

log = logging.getLogger(__name__)

Filters = Mapping[str, Any] | None

# ---- Dashboard defaults (edit to match your report pages) ------------------- #
KPI_MEASURES = [
    "new_patients_written", "new_patients_filled", "total_shipments",
    "pct_initiate_therapy", "pct_initiated_not_ft", "pct_initiate_sp", "pct_initiate_paid",
    "pct_initiate_paid_exclude_ft", "pct_initiate_sp_excludes_ft",
    "refresh_timestamp", "data_refresh_date",
]
CHART_MEASURES = [
    "new_patients_written", "new_patients_filled",
    "pct_initiate_therapy", "pct_initiated_not_ft", "pct_initiate_paid",
]
SLICERS = [
    "src_table", "prgrm_nm", "enrolling_hcp_area", "enrolling_hcp_region",
    "enrolling_hcp_territory", "enrollment_pyr_typ", "enrolling_hcp_specialty",
    "enrolling_hcp_segment", "enrolling_hcp_priority", "enrolling_hcp_trgt",
    "current_status", "enrollment_pharmacy",
]
PATIENT_COLUMNS = [
    "crx_ptnt_id", "src_table", "prgrm_nm", "enrollment_date", "enrolling_hcp_name",
    "enrolling_hcp_specialty", "enrolling_hcp_territory", "enrollment_pyr_nm",
    "enrollment_pyr_typ", "first_fill_date", "first_paid_fill_date", "current_status",
    "current_sub_status", "last_shipment_date", "total_shipments",
]
DEFAULT_PATIENT_ORDER = ["-enrollment_date", "crx_ptnt_id"]
FUNNEL_STAGES = [
    ("Written", "new_patients_written"),
    ("Initiated therapy", "initiated_therapy_count"),
    ("Initiated non-free-trial", "initiated_not_ft_count"),
    ("Initiated paid", "initiated_paid_count"),
]


# A table loaded from text (e.g. a CSV upload) can store numbers and dates as strings,
# with the literal 'null' for missing values. Such columns are converted to the type the
# model expects, so the metric-view formulas (SUM, dates, IS NULL) behave as designed.
_TEXT_TYPES = {"string", "varchar", "char"}
_TEXT_FIXES = {
    "string": "NULLIF({col}, 'null')",
    "number": "TRY_CAST({col} AS DOUBLE)",
    "date": "TRY_CAST({col} AS DATE)",
    "timestamp": "TRY_CAST({col} AS TIMESTAMP)",
}
_DATETIME_TYPES = {"date", "timestamp", "timestamp_ntz"}


def _type_fix(column: str, table_type: str, kind: str) -> str | None:
    """SQL that gives `column` the type and text form the model (and the dashboard) expect, or None
    if it already has them. Text columns are cast (above). Typed tables can also store the model's
    text columns as dates or numbers: months then read 'Jan 2026' and years '2026', as in a text
    load; and a timestamp holding a calendar date becomes a DATE."""
    col = quote_ident(column)
    if table_type in _TEXT_TYPES:
        return _TEXT_FIXES[kind].format(col=col)
    if kind == "string" and table_type in _DATETIME_TYPES:
        pattern = "MMM yyyy" if column.lower().endswith("_month") else "yyyy-MM-dd"
        return f"DATE_FORMAT({col}, '{pattern}')"
    if kind == "string":
        return f"CAST({col} AS STRING)"
    if kind == "date" and table_type in _DATETIME_TYPES - {"date"}:
        return f"CAST({col} AS DATE)"
    return None


@dataclasses.dataclass(frozen=True)
class SourcePlan:
    """How a source table is read: which columns need a cast and which calculated columns
    are computed because the table lacks them. Shared by the app and the typed-table SQL."""
    name: str
    columns: list[str]               # as in the table
    fixes: dict[str, str]            # column -> SQL that gives it the model's type and form
    to_derive: dict[str, str]        # calculated column the table lacks -> expression
    missing: list[str]
    retyped: list[str]               # text columns cast to a number or date
    converted: list[str]             # typed columns put in the model's form

    def source_from(self) -> str:
        """The FROM item the queries read (alias `source`)."""
        table = quote_table(self.name)
        select_typed = None
        if self.fixes:
            names = ", ".join(quote_ident(c) for c in self.fixes)
            fixed = ", ".join(f"{expr} AS {quote_ident(c)}" for c, expr in self.fixes.items())
            select_typed = f"SELECT * EXCEPT ({names}), {fixed} FROM {table}"
        if self.to_derive:  # computed from the typed columns
            extra = ", ".join(f"{expr} AS {quote_ident(name)}" for name, expr in self.to_derive.items())
            inner = f"({select_typed}) AS typed" if select_typed else table
            return f"(SELECT *, {extra} FROM {inner}) AS source"
        return f"({select_typed}) AS source" if select_typed else f"{table} AS source"

    def typed_table_sql(self, target: str) -> str:
        """CREATE TABLE statement for a copy of this table with the model's types and the stored
        calculated columns, built from the same expressions the app uses in queries. Columns that
        depend on today's date (QUERY_TIME_COLUMNS) are not stored: the app keeps computing them."""
        check_table_name(target)
        stored = {n: e for n, e in self.to_derive.items() if n not in QUERY_TIME_COLUMNS}
        inner = [f"{self.fixes[c]} AS {quote_ident(c)}" if c in self.fixes else quote_ident(c) for c in self.columns]
        outer = ["*", *(f"{expr} AS {quote_ident(n)}" for n, expr in stored.items())]
        return "\n".join([
            f"CREATE OR REPLACE TABLE {quote_table(target)}",
            "CLUSTER BY (enrollment_date, src_table, enrolling_hcp_region)",
            "AS",
            "SELECT\n  " + ",\n  ".join(outer),
            "FROM (",
            "  SELECT\n    " + ",\n    ".join(inner),
            f"  FROM {quote_table(self.name)}",
            ") AS typed;",
            "",
        ])


def plan_source(name: str, columns: list[str], column_types: list[str | None],
                model: SemanticModel = MODEL) -> SourcePlan:
    existing = {c.lower() for c in columns}
    to_derive = {n: e for n, e in DERIVED_SOURCE_COLUMNS.items() if n.lower() not in existing}
    available = existing | {n.lower() for n in to_derive}
    missing = sorted({d.column for d in model.dimensions.values() if d.column.lower() not in available})
    kinds = {d.column.lower(): d.kind for d in model.dimensions.values() if not d.derived}
    types = {c: str(t).lower() for c, t in zip(columns, column_types)}
    fixes = {c: fix for c, t in types.items() if c.lower() in kinds
             if (fix := _type_fix(c, t, kinds[c.lower()])) is not None}
    return SourcePlan(
        name=name, columns=list(columns), fixes=fixes, to_derive=to_derive, missing=missing,
        retyped=sorted(c for c in fixes if types[c] in _TEXT_TYPES and kinds[c.lower()] != "string"),
        converted=sorted(c for c in fixes if types[c] not in _TEXT_TYPES))


def _number(value: Any) -> float | None:
    return None if value is None else float(value)


class InsightAcceleratorService:
    def __init__(self, client, settings: Settings, model: SemanticModel = MODEL):
        self.client = client          # DatabricksClient (or anything with .query(sql, params))
        self.settings = settings
        self.model = model
        self.schema_info: dict | None = None
        self.source_plan: SourcePlan | None = None
        self._source_table: str | None = None
        self._builder: QueryBuilder | None = None
        self._lock = threading.Lock()
        self._single_scan_works = True  # set to False if the warehouse rejects the slicer scan

    # ---- source table ---------------------------------------------------- #
    @property
    def builder(self) -> QueryBuilder:
        if self._builder is None:
            with self._lock:
                if self._builder is None:
                    self._builder = QueryBuilder(self.model, self._resolve_source())
        return self._builder

    @property
    def source_table(self) -> str:
        """The table in use: the first of IA_SOURCE_TABLE's candidates that could be read."""
        _ = self.builder
        return self._source_table

    def _resolve_source(self) -> str:
        """Pick the first readable candidate table, then inspect it once: type text-stored
        columns, and compute the 4 calculated columns if it lacks them."""
        failures = []
        for name in self.settings.source_tables:
            try:
                schema = self.client.query(f"SELECT * FROM {quote_table(name)} LIMIT 0", use_cache=False)
            except DatabaseError as exc:  # not in this workspace, or no access: try the next one
                failures.append(f"{name}: {exc}")
                continue
            if failures:
                log.info("Using source table %s (not readable: %s)", name, "; ".join(failures))
            self._source_table = name
            return self._source_from(name, schema)
        raise DatabaseError("None of the source tables in IA_SOURCE_TABLE could be read. " + " | ".join(failures))

    def resolve_source(self) -> str:
        """Pick and inspect the source table now (at startup) instead of on the first request."""
        return self.source_table

    def _source_from(self, name: str, schema: QueryResult) -> str:
        plan = self.source_plan = self._drop_unneeded_nullif(
            plan_source(name, schema.columns, schema.column_types, self.model))
        self.schema_info = {
            "table": name,
            "columns_found": len(plan.columns),
            "computed_in_backend": sorted(plan.to_derive),
            "text_columns_typed_in_backend": plan.retyped,
            "typed_columns_converted_in_backend": plan.converted,
            "missing_columns": plan.missing,
            "typed_at_source": not plan.fixes,
        }
        if plan.missing:
            log.warning("%s is missing columns used by the model: %s", name, ", ".join(plan.missing))
        if plan.fixes:
            log.warning("%s: fallback in use, every query casts these columns to the model's types, which "
                        "blocks Delta data skipping: %s. Create a typed copy with Backend/sql/create_typed_table.sql "
                        "and list it first in IA_SOURCE_TABLE.", name, ", ".join(sorted(plan.fixes)))
        return plan.source_from()

    def _drop_unneeded_nullif(self, plan: SourcePlan) -> SourcePlan:
        """A typed table's text columns get NULLIF(col, 'null') only to undo a CSV load's literal
        'null'. When that is the only fix left, check once which columns really hold 'null' and
        keep the fix for those alone (same results), so a typed table is read directly."""
        nullif_only = set(plan.fixes) - set(plan.retyped) - set(plan.converted)
        if not plan.fixes or nullif_only != set(plan.fixes):
            return plan
        probe = ", ".join(f"MAX(CASE WHEN {quote_ident(c)} = 'null' THEN 1 ELSE 0 END) AS {quote_ident(c)}"
                          for c in plan.fixes)
        try:
            row = self.client.query(f"SELECT {probe} FROM {quote_table(plan.name)}", use_cache=False).rows[0]
        except DatabaseError as exc:
            log.warning("Could not check %s for 'null' text; keeping NULLIF on its text columns: %s", plan.name, exc)
            return plan
        return dataclasses.replace(plan, fixes={c: e for c, e in plan.fixes.items() if row.get(c)})

    def _run(self, query: SqlQuery, **meta) -> QueryResult:
        result = self.client.query(query.sql, query.params)
        # copy so the cached object is never mutated
        return dataclasses.replace(
            result, fields=[self.model.field_meta(c) for c in result.columns], meta=meta)

    # ---- metadata / health ----------------------------------------------- #
    def meta(self) -> dict:
        return {
            **self.model.describe(),
            "source_table": self._source_table,  # None until the first query picks one
            "source_table_candidates": self.settings.source_tables,
            "schema": self.schema_info,
            "defaults": {"kpi_measures": KPI_MEASURES, "chart_measures": CHART_MEASURES,
                         "slicers": SLICERS, "patient_columns": PATIENT_COLUMNS},
        }

    def health_check(self) -> dict:
        self.client.query("SELECT 1 AS ok", use_cache=False)
        _ = self.builder  # forces the schema check
        out = {"status": "ok", "schema": self.schema_info}
        if hasattr(self.client, "pool_stats"):
            out["pool"] = self.client.pool_stats()
        return out

    # ---- visuals ------------------------------------------------------------ #
    def query(self, measures: Iterable[str] = (), dimensions: Iterable[str] = (),
              filters: Filters = None, order_by: Iterable[str] | None = None,
              limit: int | None = None) -> QueryResult:
        """Generic: any measures grouped by any dimensions (tables, matrices, custom charts)."""
        return self._run(self.builder.aggregate(measures, dimensions, filters, order_by, limit))

    def query_sets(self, measures: Iterable[str], dimensions: Iterable[str], sets: Iterable[Any],
                   filters: Filters = None, order_by: Iterable[str] | None = None,
                   limit: int | None = None) -> dict:
        """Several groupings of the same measures (a matrix's levels, subtotals and grand total)
        in one query (GROUPING SETS). Each set returns what query(measures, set, filters, order,
        limit) returns, and `truncated` when that grouping had more than `limit` rows. Ratios are
        computed by SQL per grouping, never added up here."""
        builder = self.builder
        meas, dims, parsed = builder.parse_sets(measures, dimensions, sets, order_by)
        if self.settings.use_grouping_sets:
            per_set = self._sets_in_one_query(meas, dims, parsed, filters, order_by, limit)
        else:
            per_set = self._sets_one_by_one(meas, parsed, filters, limit)
        return {"fields": [self.model.field_meta(c) for c in [*dims, *meas]],
                "sets": [{"dimensions": gs.dimensions, "rows": rows, "truncated": cut}
                         for gs, (rows, cut) in zip(parsed, per_set)]}

    def _sets_in_one_query(self, meas, dims, parsed, filters, order_by, limit) -> list[tuple[list, bool]]:
        sets = [{"dimensions": gs.dimensions, "order_by": gs.order_by} for gs in parsed]
        result = self.client.query(*dataclasses.astuple(
            self.builder.grouping_sets(meas, dims, sets, filters, order_by, limit)))
        by_level: dict[int, list[dict]] = {}
        for row in result.rows:  # GROUPING_ID, not NULL checks, says which grouping a row is
            by_level.setdefault(int(row[LEVEL]), []).append(row)
        out = []
        for gs in parsed:
            rows = by_level.get(grouping_level(gs.dimensions, dims), [])
            cut = limit is not None and len(rows) > limit
            keep = rows[:limit] if limit is not None else rows
            out.append(([{**{d: r[d] for d in gs.dimensions}, **{m: r[m] for m in meas}} for r in keep], cut))
        return out

    def _sets_one_by_one(self, meas, parsed, filters, limit) -> list[tuple[list, bool]]:
        """IA_USE_GROUPING_SETS=false: one query per grouping, as before, run concurrently."""
        probe = limit + 1 if limit is not None and limit < MAX_AGGREGATE_ROWS else limit

        def load(gs: GroupingSet) -> tuple[list, bool]:
            rows = self._run(self.builder.aggregate(meas, gs.dimensions, filters, gs.order_by, probe)).rows
            cut = limit is not None and (len(rows) > limit or (probe == limit and len(rows) >= limit))
            return (rows[:limit] if limit is not None else rows), cut

        with ThreadPoolExecutor(max_workers=min(len(parsed), self.settings.pool_size)) as pool:
            jobs = [submit(pool, load, gs) for gs in parsed]
            return [job.result() for job in jobs]

    def kpis(self, filters: Filters = None, measures: Iterable[str] | None = None) -> dict:
        """One row of headline numbers for the KPI cards."""
        result = self._run(self.builder.aggregate(measures or KPI_MEASURES, (), filters))
        return {"values": result.rows[0] if result.rows else {}, "fields": result.fields}

    def breakdown(self, dimension: str, measures: Iterable[str] | None = None,
                  filters: Filters = None, top_n: int | None = 25,
                  order_by: Iterable[str] | None = None) -> QueryResult:
        """Bar/table by one dimension (region, territory, payer type, specialty...)."""
        measures = list(measures or CHART_MEASURES)
        order = list(order_by or [f"-{measures[0]}"])
        query = self.builder.aggregate(measures, [dimension], filters, order, top_n)
        return self._run(query, dimension=self.model.dimension(dimension).name)

    def trend(self, date_basis: str = "enrollment", grain: str = "month",
              measures: Iterable[str] | None = None, filters: Filters = None,
              start: Any = None, end: Any = None) -> QueryResult:
        """Time series by enrollment / first fill / first paid ... date at week|month|quarter|year."""
        period = self.model.period_dimension(date_basis, grain)
        filters = merge_filters(filters, period.name, {"is_null": False})
        date_range = {k: v for k, v in (("gte", start), ("lte", end)) if v}
        if date_range:
            filters = merge_filters(filters, DATE_BASES[date_basis][0], date_range)
        query = self.builder.aggregate(measures or CHART_MEASURES, [period.name], filters,
                                       order_by=[period.name])
        return self._run(query, period_field=period.name, date_basis=date_basis, grain=grain)

    def funnel(self, filters: Filters = None) -> list[dict]:
        """Written -> initiated -> initiated non-FT -> initiated paid."""
        result = self._run(self.builder.aggregate([m for _, m in FUNNEL_STAGES], (), filters))
        row = result.rows[0] if result.rows else {}
        written = _number(row.get("new_patients_written")) or 0.0
        stages = []
        for label, measure in FUNNEL_STAGES:
            value = _number(row.get(measure))
            stages.append({"stage": label, "measure": measure, "value": value,
                           "pct_of_written": (value / written) if written and value is not None else None})
        return stages

    def patients(self, columns: Iterable[str] | None = None, filters: Filters = None,
                 order_by: Iterable[str] | None = None, limit: int = 100,
                 offset: int = 0) -> dict:
        """Patient-level detail table with paging. The page and the total count run concurrently."""
        detail = self.builder.detail(list(columns or PATIENT_COLUMNS), filters,
                                     list(order_by or DEFAULT_PATIENT_ORDER), limit, offset)
        count = self.builder.count(filters)
        with ThreadPoolExecutor(max_workers=2) as pool:
            page_job = submit(pool, self._run, detail)
            count_job = submit(pool, self.client.query, count.sql, count.params)
            page, total = page_job.result(), count_job.result().rows[0]["row_count"]
        return {**page.as_dict(), "total": int(total or 0), "limit": limit, "offset": offset}

    def patients_export(self, columns: Iterable[str] | None = None, filters: Filters = None,
                        order_by: Iterable[str] | None = None) -> QueryResult:
        """Patient rows for a CSV export: the first MAX_DETAIL_ROWS in the table's order."""
        return self._run(self.builder.detail(list(columns or PATIENT_COLUMNS), filters,
                                             list(order_by or DEFAULT_PATIENT_ORDER), MAX_DETAIL_ROWS, 0))

    def filter_options(self, dimensions: Iterable[str] | None = None, filters: Filters = None,
                       limit: int = 500) -> dict[str, list]:
        """Values for slicer dropdowns. Each slicer respects the *other* active filters."""
        names = [self.model.dimension(d).name for d in (dimensions or SLICERS)]
        if not names:
            return {}
        builder = self.builder
        active = dict(filters or {})

        def load(name: str) -> tuple[str, list]:
            others = {k: v for k, v in active.items() if self.model.dimension(k).name != name}
            q = builder.distinct_values(name, others, limit)
            return name, [row["value"] for row in self.client.query(q.sql, q.params).rows]

        def load_scan(scan: list[str]) -> list[tuple[str, list]]:
            q = builder.slicer_values(scan, active, limit)
            row = self.client.query(q.sql, q.params).rows[0]
            out = []
            for name in scan:
                values = row[f"{name}__values"]
                values = [] if values is None else list(values)
                if row[f"{name}__blank"] and len(values) < limit:
                    values.append(None)  # like ORDER BY value NULLS LAST LIMIT n: blank last
                out.append((name, values))
            return out

        scan = [n for n in names if not self.model.dimension(n).high_cardinality] \
            if self.settings.use_single_scan_slicers and self._single_scan_works else []
        alone = [n for n in names if n not in scan]
        with ThreadPoolExecutor(max_workers=min(len(names), self.settings.pool_size)) as pool:
            scan_job = submit(pool, load_scan, scan) if scan else None
            jobs = [submit(pool, load, name) for name in alone]
            found = dict(job.result() for job in jobs)
            if scan_job:
                try:
                    found.update(scan_job.result())
                except DatabaseError as exc:  # e.g. an engine without collect_set: use the per-slicer path
                    log.warning("Single-scan slicer query failed; using one query per slicer from now on: %s", exc)
                    self._single_scan_works = False
                    found.update(dict(job.result() for job in [submit(pool, load, name) for name in scan]))
        return {name: found[name] for name in names}

    def patients_on_drug(self, filters: Filters = None) -> dict:
        """Monthly patients on drug (new + continuing), discontinuations, the monthly
        discontinuation rate and the launch cohort's cumulative discontinuation.

        sample_data has one row per patient, so a patient is on drug from the month of their
        first fill until the month they were discontinued (current status Discontinued, dated
        by status_change_date, else latest_status_date). The launch cohort is every patient
        whose first fill falls in the first LAUNCH_COHORT_MONTHS months of the whole table.
        """
        has_fill = {"is_null": False}
        q = self.builder.aggregate(
            ["initiated_therapy_count"], _PATIENT_TIMELINE,
            merge_filters(filters, "first_fill_date", has_fill))
        first = self.builder.aggregate([], ["first_fill_date"], {"first_fill_date": has_fill},
                                       order_by=["first_fill_date"], limit=1)
        launch_rows = self.client.query(first.sql, first.params).rows
        launch = _month_start(launch_rows[0]["first_fill_date"]) if launch_rows else None

        starts: dict[dt.date, float] = {}
        stops: dict[dt.date, float] = {}
        cohort_starts: dict[dt.date, float] = {}
        cohort_stops: dict[dt.date, float] = {}
        cohort_end = _add_months(launch, LAUNCH_COHORT_MONTHS - 1) if launch else None
        for row in self.client.query(q.sql, q.params).rows:
            weight = _number(row["initiated_therapy_count"]) or 0.0
            start = _month_start(row["first_fill_date"])
            stop = None
            if str(row["current_status"] or "").strip().lower() == "discontinued":
                stop = _month_start(row["status_change_date"] or row["latest_status_date"]) or start
                stop = max(stop, start)  # can't stop before the first fill
            starts[start] = starts.get(start, 0.0) + weight
            if stop:
                stops[stop] = stops.get(stop, 0.0) + weight
            if launch and launch <= start <= cohort_end:
                cohort_starts[start] = cohort_starts.get(start, 0.0) + weight
                if stop:
                    cohort_stops[stop] = cohort_stops.get(stop, 0.0) + weight

        rows = []
        if starts:
            month, last = min(starts), max([*starts, *stops])
            started = stopped_before = cohort_started = cohort_stopped = 0.0
            while month <= last:
                started += starts.get(month, 0.0)
                on_drug = started - stopped_before            # stopped in this month still count
                new = starts.get(month, 0.0)
                stopped = stops.get(month, 0.0)
                cohort_started += cohort_starts.get(month, 0.0)
                cohort_stopped += cohort_stops.get(month, 0.0)
                rows.append({
                    "month": month.isoformat(),
                    "patients_on_drug": on_drug,
                    "new_patients_on_drug": new,
                    "continuing_patients_on_drug": on_drug - new,
                    "discontinued_patients": stopped,
                    "discontinuation_rate": stopped / on_drug if on_drug else None,
                    "launch_cohort_cum_discontinuation":
                        cohort_stopped / cohort_started if launch and month >= launch and cohort_started else None,
                })
                stopped_before += stopped
                month = _add_months(month, 1)

        columns = list(_ON_DRUG_FIELDS)
        return {
            "columns": columns,
            "fields": [self.model.field_meta(c) if c in self.model.measures else
                       {"name": c, "type": "measure" if c != "month" else "dimension", **_ON_DRUG_FIELDS[c]}
                       for c in columns],
            "rows": rows,
            "meta": {"launch_month": launch.isoformat() if launch else None,
                     "launch_cohort_months": LAUNCH_COHORT_MONTHS},
        }


# ---- patients on drug ------------------------------------------------------- #
LAUNCH_COHORT_MONTHS = 4  # "month 0-3 launch cohort"
_PATIENT_TIMELINE = ["first_fill_date", "current_status", "status_change_date", "latest_status_date"]
_ON_DRUG_FIELDS: dict[str, dict] = {
    "month": {"label": "Month", "format": "date"},
    "patients_on_drug": {},
    "new_patients_on_drug": {"label": "New patients on drug", "format": "number", "decimals": 0},
    "continuing_patients_on_drug": {"label": "Continuing patients on drug", "format": "number", "decimals": 0},
    "discontinued_patients": {},
    "discontinuation_rate": {"label": "Monthly discontinuation rate", "format": "percentage", "decimals": 1},
    "launch_cohort_cum_discontinuation": {"label": "Launch cohort cumulative discontinuation",
                                          "format": "percentage", "decimals": 1},
}


def _month_start(value: Any) -> dt.date | None:
    if value is None or value == "":
        return None
    day = value if isinstance(value, dt.date) else dt.date.fromisoformat(str(value)[:10])
    return dt.date(day.year, day.month, 1)


def _add_months(month: dt.date, n: int) -> dt.date:
    index = month.year * 12 + month.month - 1 + n
    return dt.date(index // 12, index % 12 + 1, 1)
