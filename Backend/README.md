# Welgemda Insights Accelerator – Backend

Python backend that serves the Insight Accelerator dashboard from
`workspace.default.sample_data`, using the same dimensions and measures as the
Databricks metric view (originally migrated from `Insight Accelerator.pbit`).
It exposes a REST API (FastAPI) and can also be imported directly by a Dash,
Streamlit or notebook frontend.

## Layout

```
Backend/
├── main.py                  FastAPI app (uvicorn main:app); also serves ../Frontend/dist at /
├── app.yaml                 Databricks Apps config (optional)
├── requirements.txt
├── .env.example             local settings template
├── ia_backend/
│   ├── semantic_model.py    dimensions + measures ported from the metric view
│   ├── query_builder.py     whitelisted, parameterized SQL generation + filters
│   ├── service.py           KPIs, breakdowns, trends, funnel, patient table, slicers
│   ├── db.py                Databricks SQL connection pool + result cache
│   ├── api.py               REST routes
│   ├── config.py            settings from env vars
│   └── errors.py
├── sql/create_typed_table.sql  typed copy of the source table (see "Typed source table")
└── tests/                   offline tests: test_backend.py (every measure's math, SQLite);
                             parity tests on DuckDB need `pip install -r requirements-dev.txt`
```

## Quick start (local)

```bash
cd Backend
python -m venv .venv && source .venv/bin/activate      # Windows: .venv\Scripts\activate
pip install -r requirements.txt
cp .env.example .env        # fill in host, HTTP path and token from your SQL warehouse
uvicorn main:app --reload
```

Open http://localhost:8000/docs for interactive API docs, and hit
`GET /api/health/db` first: it checks the warehouse connection and reports any
columns the model expects that `sample_data` doesn't have, plus the connection
pool (`pool`: idle connections, opened, reused, closed idle, closed at lifetime).

Run the tests (no Databricks needed): `python tests/test_backend.py` or `pytest tests`.

## Measures

Measures keep the metric view's formulas; the API uses snake_case keys, but the
original names are accepted too (e.g. `"%_Initiate_Paid"`).

| Metric view name | API key | Formula | Format |
|---|---|---|---|
| new patients filled | `new_patients_filled` | SUM(new_ptnt_filled) | number |
| total shipments | `total_shipments` | SUM(total_shipments) | number |
| new patients written | `new_patients_written` | SUM(new_ptnt_written) | number |
| % Initiated_not_FT | `pct_initiated_not_ft` | initiated_not_free_trial_therapy / written | % (0 dp) |
| %_Initiate_Paid | `pct_initiate_paid` | initiated_paid_therapy / written | % (1 dp) |
| %_Initiate_SP | `pct_initiate_sp` | initiated_not_free_trial_therapy / written | % (1 dp) |
| %_Initiate_Therapy | `pct_initiate_therapy` | initiated_therapy / written | % (1 dp) |
| %_Initiate_Paid_Exclude_FT | `pct_initiate_paid_exclude_ft` | paid / written, program not blank and LOWER ≠ 'free trial' | % (1 dp) |
| %_Initiate_SP_Excludes_FT | `pct_initiate_sp_excludes_ft` | not-FT / written, program not blank and LOWER(TRIM) ≠ 'free trial' | % (1 dp) |
| Refresh Date | `refresh_timestamp` | CURRENT_TIMESTAMP() | timestamp |

All ratios return `null` when written = 0, like the metric view. Added for the
app (not in the metric view): `initiated_therapy_count`, `initiated_not_ft_count`,
`initiated_paid_count` (funnel stages) and `data_refresh_date` = MAX(refresh_date).

Also added, for the persistence and demand charts (current status "Discontinued" is matched
case- and space-insensitively):

| API key | Formula | Format |
|---|---|---|
| `patients_on_drug` | SUM(initiated_therapy) where status is not Discontinued | number |
| `discontinued_patients` | SUM(initiated_therapy) where status is Discontinued | number |
| `pct_discontinued` | discontinued / SUM(initiated_therapy) | % (1 dp) |
| `avg_days_between_fills` | SUM(DATEDIFF(last_shipment_date, first_fill_date)) / SUM(total_shipments − 1), patients with 2+ shipments | number (1 dp) |
| `trx_per_patient` | SUM(total_days_supplied) / 28 / SUM(new_ptnt_filled) | number (1 dp) |

Ratios are returned as fractions (0.734); format them with the `format` and
`decimals` in each response's `fields`.

## Endpoints

All POST bodies accept `filters` (see below).

| Endpoint | Use for | Body example |
|---|---|---|
| `GET /api/meta` | dimension/measure lists, formats, default slicers | – |
| `POST /api/kpis` | KPI cards | `{"filters": {...}}` |
| `POST /api/breakdown` | bar charts / tables by one dimension | `{"dimension": "enrolling_hcp_region", "top_n": 20}` |
| `POST /api/trend` | time series | `{"date_basis": "enrollment", "grain": "month", "start": "2025-01-01"}` |
| `POST /api/funnel` | written → initiated → non-FT → paid | `{"filters": {...}}` |
| `POST /api/patients` | patient detail table (paged) | `{"limit": 100, "offset": 0}` |
| `POST /api/query-sets` | several groupings in one query (matrix levels, subtotals, grand total) | `{"measures": [...], "dimensions": ["a", "b"], "sets": [{"dimensions": ["a", "b"]}, {"dimensions": ["a"]}, {"dimensions": []}], "limit": 5000}` |
| `POST /api/patients/export` | CSV of the patient table (first 10,000 rows) | `{"columns": [...], "filters": {...}, "order_by": ["-enrollment_date"], "labels": {"crx_ptnt_id": "Patient ID"}}` |
| `POST /api/filter-options` | slicer dropdown values (cascading) | `{"dimensions": ["prgrm_nm", "enrolling_hcp_area"]}` |
| `POST /api/query` | anything else (matrix, custom chart) | `{"measures": [...], "dimensions": [...], "order_by": ["-new_patients_written"]}` |
| `POST /api/patients-on-drug` | monthly patients on drug (new + continuing), discontinuations, monthly discontinuation rate, launch-cohort (first 4 months of first fills) cumulative discontinuation | `{"filters": {...}}` |
| `POST /api/cache/clear` | drop cached results after a data refresh | – |

`date_basis`: `enrollment`, `first_fill`, `first_not_ft`, `first_paid`,
`status_change`. `grain`: `week` (uses the table's week-ending columns, so weeks
match Power BI), `month`, `quarter`, `year`.

### Filters

Keyed by dimension name; every endpoint uses the same format:

```json
{
  "filters": {
    "enrolling_hcp_region": ["East", "West"],
    "prgrm_nm": {"not_in": ["Free Trial"]},
    "enrollment_date": {"between": ["2025-01-01", "2025-06-30"]},
    "enrollment_pyr_typ": ["Commercial", null],
    "first_fill_date": {"is_null": false},
    "enrolling_hcp_name": {"contains": "smith"}
  }
}
```

A list means IN, a single value means equals, and `null` means (Blank).
Operators: `eq ne gt gte lt lte in not_in between is_null contains`. Like a
Power BI "exclude" selection, `not_in` keeps blank rows unless `null` is in the list.

The Power BI measures `Chart Title`, `Filters_In_Use` and `DateFilters_In_Use`
were skipped in the metric view because they read slicer state. The frontend
already knows its active filters, so build those labels there.

## Using it from Dash / Streamlit (no HTTP)

```python
from ia_backend import create_service

service = create_service()                       # reads .env / environment
kpis = service.kpis({"src_table": ["SP", "HUB"]})["values"]
by_region = service.breakdown("enrolling_hcp_region").to_dataframe()
trend = service.trend("first_fill", "month").to_dataframe()
```

## Deploying as a Databricks App

1. Create an app with its source pointed at the **repo root**. The root `app.yaml`
   runs `python Backend/main.py`, which serves the API under `/api` and the built
   dashboard (`Frontend/dist`, committed) at `/`. (Deploying only this `Backend`
   folder with `Backend/app.yaml` also works, but then there is no dashboard.)
2. Add a SQL warehouse resource with key `sql-warehouse` (permission: Can use).
3. Grant the app's service principal `USE CATALOG` on `workspace`, `USE SCHEMA`
   on `workspace.default` and `SELECT` on `workspace.default.sample_data`.

`app.yaml` starts the app; host and credentials are injected automatically,
so no token is needed.

## Typed source table (faster queries)

If the source table stores numbers and dates as text (typical of a CSV upload), the app
casts them in every query (`TRY_CAST` in a subquery). That works, but it stops Delta from
skipping files on filters. A typed copy of the table removes the casting:

1. Run [`sql/create_typed_table.sql`](sql/create_typed_table.sql) in a Databricks SQL editor
   (change the source and target names at the top of the statement if yours differ). It is
   generated for a table that stores every column as text. For any other table, generate the
   statement from its real columns, with the same `.env` settings the app uses:
   `python -m ia_backend.typed_table workspace.default.sample_data_typed > typed.sql`
2. Put the new table first in `IA_SOURCE_TABLE` in the root `app.yaml`, keeping the old one
   as a fallback: `workspace.default.sample_data_typed,workspace.default.sample_data`
3. Grant the app's service principal `SELECT` on the new table, then redeploy.
4. `GET /api/health/db` should report `"typed_at_source": true`. If it is `false`, the app
   logs a WARNING at startup naming the columns it still casts.

The copy is a snapshot: rerun the statement whenever the source table is refreshed (for
example as the last step of the job that loads it). It stores the two quarter-start columns;
`SP_Start_60d_threshold` and `SP_Start_60d_include_rule` depend on today's date, so the app
keeps computing them in every query. The source table is resolved once, at startup.

## Configuration

| Variable | Default | Notes |
|---|---|---|
| `DATABRICKS_SERVER_HOSTNAME` / `DATABRICKS_HOST` | – | warehouse host |
| `DATABRICKS_HTTP_PATH` / `DATABRICKS_WAREHOUSE_ID` | – | one of the two |
| `DATABRICKS_TOKEN` | – | if empty, Databricks SDK auth is used |
| `IA_SOURCE_TABLE` | `workspace.default.sample_data,catalog1.default.welgemda_sample_data` | one table, or comma-separated candidates: the first one the workspace can read is used, so the same app runs on either account |
| `IA_CACHE_TTL_SECONDS` | 900 | 0 disables caching |
| `IA_POOL_SIZE` | 4 | warehouse connections kept open |
| `IA_POOL_IDLE_TIMEOUT_SECONDS` | 300 | a pooled connection idle longer than this is closed (checked when borrowed, and every 60 s in the background) |
| `IA_POOL_MAX_LIFETIME_SECONDS` | 1800 | a connection older than this is closed when it is next borrowed or returned |
| `IA_CORS_ORIGINS` | `*` | comma-separated frontend URLs |
| `IA_USE_GROUPING_SETS` | `true` | `/api/query-sets` runs one GROUPING SETS query; `false` = one query per grouping |
| `IA_USE_SINGLE_SCAN_SLICERS` | `true` | `/api/filter-options` reads all slicers in one scan (ID slicers keep their own query); `false` = one query per slicer |

Both flags only switch between query paths that return the same results (tests/test_query_sets.py,
tests/test_slicers.py); set one to `false` in `app.yaml` and restart the app to go back.
`/api/query` without a `limit` returns at most 5,000 rows.

## Things to verify against the native dashboard

- **Calculated columns.** The metric view's source view materialized four DAX
  columns (`SP_Start_60d_threshold`, `SP_Start_60d_include_rule`,
  `EnrollmentQuarterStartDate`, `FFQuarterStartDate`). If `sample_data` has them
  they're used as-is; otherwise the backend computes them
  (`ia_backend/semantic_model.py`, `DERIVED_SOURCE_COLUMNS`). The threshold is
  computed as days from enrollment to today minus 1; if the DAX used
  `refresh_date` instead of today, change it there.
- **Text-stored columns.** If `sample_data` stores numbers or dates as text with the
  literal `'null'` for missing values (typical of a CSV upload), the backend casts
  them to the model's type with `TRY_CAST` and turns `'null'` text into NULL.
  `GET /api/health/db` lists them under `text_columns_typed_in_backend`. Loading the
  table with proper types removes the need for this.
- **Duplicate formulas.** `% Initiated_not_FT` and `%_Initiate_SP` are the same
  formula in the metric view (only the decimals differ), so they return the same value.
- **Exclude-FT difference.** `%_Initiate_Paid_Exclude_FT` compares `LOWER(prgrm_nm)`,
  `%_Initiate_SP_Excludes_FT` compares `LOWER(TRIM(prgrm_nm))`, preserved as in the metric view.
- **Default slicers, KPI list and patient-table columns** are in the top of
  `ia_backend/service.py`; adjust them to match your report pages.
