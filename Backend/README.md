# LGMD Insight Accelerator – Backend

Python backend that serves the Insight Accelerator dashboard from
`workspace.default.sample_data_attruby`, using the same dimensions and measures as the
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
│   ├── errors.py
│   └── ai/                  Ask Genie / Ask Claude (see "AI assistants")
│       ├── genie_service.py     Genie Conversation API
│       ├── claude_service.py    Claude on Databricks Model Serving + tool loop
│       ├── sql_guard.py         validation of Claude's SQL
│       ├── dashboard_context.py what Claude is told about the dashboard
│       ├── jobs.py              background answers the browser polls
│       └── routes.py            /api/ai/*
└── tests/                   offline tests (SQLite): test_backend.py (every measure's math), test_ai.py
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
columns the model expects that `sample_data_attruby` doesn't have.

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
   on `workspace.default` and `SELECT` on `workspace.default.sample_data_attruby`.

`app.yaml` starts the app; host and credentials are injected automatically,
so no token is needed.

## AI assistants (Ask Genie / Ask Claude)

Two header buttons open a right-hand drawer. Both assistants run **inside Databricks** with the
app's own credentials (the token locally, the app's service principal when deployed); no data or
credential is sent to any other service.

| | Ask Genie | Ask Claude |
|---|---|---|
| Runs on | the Genie Space `GENIE_SPACE_ID` (Genie Conversation API) | the Model Serving endpoint `CLAUDE_MODEL_ENDPOINT` (Databricks-hosted Claude, Foundation Model chat API) |
| SQL | written and run by Genie on the Space's warehouse | two backend tools: `query_dashboard_metrics` (the dashboard's semantic model) and `execute_databricks_sql` (checked by `ai/sql_guard.py`, run on the existing `DatabricksClient`) |
| Endpoints | `POST /api/ai/genie/chat`, `GET /api/ai/genie/conversations/{c}/messages/{m}` | `POST /api/ai/claude/chat`, `GET /api/ai/claude/jobs/{id}` |

`GET /api/ai/health` says which assistant is configured. Answers can take longer than a Databricks
App request may stay open, so each call returns `{"status": "running", ...}` after ~15 s and the
browser polls until `"status": "done"`. There is no browser-facing SQL endpoint.

Claude's SQL guard (parsed with sqlglot): one read-only SELECT; only the source table (rewritten to
the same typed source the dashboard queries); no writes, DDL, commands, `*`, other tables, file
paths, time travel, or functions that read secrets/files/network or call models; protected identifier
columns (`PROTECTED_COLUMNS`: patient IDs, year of birth, gender, HCP NPI/address/zip) only inside
`COUNT(...)`; at most 200 rows; 120 s warehouse statement timeout (set on a separate small connection pool, never on the dashboard's). At most
8 tool calls per question. Logs record tool name, row count, duration and a SQL hash, not results.

Setup:
1. App resources: **Genie space** (key `genie-space`, Can run) and **Serving endpoint** (key
   `claude-endpoint`, Can query), plus the existing `sql-warehouse`.
2. Grant the app's service principal access to the Genie Space's tables (USE CATALOG/SCHEMA, SELECT)
   and Can use on the Genie Space's warehouse.
3. Locally, set `GENIE_SPACE_ID` and `CLAUDE_MODEL_ENDPOINT` in `.env`.

## Configuration

| Variable | Default | Notes |
|---|---|---|
| `DATABRICKS_SERVER_HOSTNAME` / `DATABRICKS_HOST` | – | warehouse host |
| `DATABRICKS_HTTP_PATH` / `DATABRICKS_WAREHOUSE_ID` | – | one of the two |
| `DATABRICKS_TOKEN` | – | if empty, Databricks SDK auth is used |
| `IA_SOURCE_TABLE` | `workspace.default.sample_data_attruby` | |
| `IA_CACHE_TTL_SECONDS` | 300 | 0 disables caching |
| `IA_POOL_SIZE` | 4 | warehouse connections kept open |
| `IA_CORS_ORIGINS` | `*` | comma-separated frontend URLs |
| `GENIE_SPACE_ID` | – | Ask Genie's Genie Space (app resource `genie-space`) |
| `CLAUDE_MODEL_ENDPOINT` | – | Ask Claude's Databricks serving endpoint (app resource `claude-endpoint`) |

## Things to verify against the native dashboard

- **Calculated columns.** The metric view's source view materialized four DAX
  columns (`SP_Start_60d_threshold`, `SP_Start_60d_include_rule`,
  `EnrollmentQuarterStartDate`, `FFQuarterStartDate`). If `sample_data_attruby` has them
  they're used as-is; otherwise the backend computes them
  (`ia_backend/semantic_model.py`, `DERIVED_SOURCE_COLUMNS`). The threshold is
  computed as days from enrollment to today minus 1; if the DAX used
  `refresh_date` instead of today, change it there.
- **Text-stored columns.** If `sample_data_attruby` stores numbers or dates as text with the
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
