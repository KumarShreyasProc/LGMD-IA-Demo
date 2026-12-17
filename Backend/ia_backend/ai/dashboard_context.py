"""
What the Claude assistant knows about the dashboard.

* `schema_reference()` – static: the source table, every measure (name, definition, SQL expression)
  and dimension, built from the semantic model the dashboard itself uses. Sent once per request
  in the system prompt.
* `describe()` – per question: the page the user is on, the filters that page applies, the selected
  fields/measures, and the headline KPIs for exactly those filters, from the dashboard's own
  `service.kpis()` (usually a cache hit, so no extra warehouse work).

Filters on protected identifier columns (e.g. the Detailed Table's patient ID search) are not shared:
they are left out of the context, the KPIs and the filters the assistant is told to reuse.
"""
from __future__ import annotations

import json
from typing import Any

from pydantic import BaseModel, Field

from ..errors import DatabaseError, QueryError
from ..service import KPI_MEASURES, InsightAcceleratorService
from .sql_guard import PROTECTED_COLUMNS

DASHBOARD_NAME = "Welgemda Insights Accelerator"
# The dashboard's KPI cards, minus refresh_timestamp (the time of the query, not of the data).
CONTEXT_KPIS = [m for m in KPI_MEASURES if m != "refresh_timestamp"]


class AppliedFilter(BaseModel):
    id: str = Field("", max_length=100)   # dimension name, or the dashboard's patient ID search
    label: str = Field(max_length=200)
    text: str = Field(max_length=2000)


class DashboardContext(BaseModel):
    """Sent by the browser with each Claude question (all optional)."""
    page: str = Field("", max_length=100)
    filters: dict[str, Any] = Field(default_factory=dict, description="Backend filter object the page applies")
    applied: list[AppliedFilter] = Field(default_factory=list, max_length=50)
    not_applied: list[AppliedFilter] = Field(default_factory=list, max_length=50)
    fields: list[str] = Field(default_factory=list, max_length=50)
    measures: list[str] = Field(default_factory=list, max_length=50)


_PATIENT_SEARCH = "patient_id_search"  # the Detailed Table View's patient ID box (filters crx_ptnt_id)


def is_protected(name: str) -> bool:
    return str(name).strip().lower() in PROTECTED_COLUMNS | {_PATIENT_SEARCH}


def schema_reference(service: InsightAcceleratorService) -> str:
    model = service.model
    measures = "\n".join(
        f"- {m.name} ({m.label}; {m.format}): {m.description}. SQL: {m.expr}" for m in model.measures.values())
    dimensions = "\n".join(
        f"- {d.name} ({d.kind}): {d.label}" + (" [protected: COUNT only]" if is_protected(d.name) else "")
        for d in model.dimensions.values() if not d.derived)
    periods = ", ".join(d.name for d in model.dimensions.values() if d.derived)
    return (
        f"Source table: {service.settings.source_table} (one row per patient; SP/HUB program data).\n"
        f"Measure SQL expressions use the table alias `source`, so write `FROM {service.settings.source_table} AS source` "
        "to reuse them verbatim.\n\n"
        f"Measures (use these definitions; they are the dashboard's own):\n{measures}\n\n"
        f"Columns / dimensions:\n{dimensions}\n\n"
        f"Period dimensions (query_dashboard_metrics only): {periods}"
    )


def _format(value: Any, meta: dict) -> str:
    if value is None:
        return "(no value)"
    if meta.get("format") == "percentage":
        return f"{float(value) * 100:.{meta.get('decimals', 1)}f}%"
    if isinstance(value, float):
        return f"{value:,.{meta.get('decimals', 0)}f}"
    return f"{value:,}" if isinstance(value, int) else str(value)


def shareable_filters(filters: dict[str, Any]) -> dict[str, Any]:
    return {k: v for k, v in filters.items() if not is_protected(k)}


def describe(service: InsightAcceleratorService, ctx: DashboardContext) -> str:
    filters = shareable_filters(ctx.filters)
    withheld = len(filters) != len(ctx.filters)
    applied = [f for f in ctx.applied if not is_protected(f.id)]
    not_applied = [f for f in ctx.not_applied if not is_protected(f.id)]
    withheld = withheld or len(applied) != len(ctx.applied)
    lines = [f"Dashboard: {DASHBOARD_NAME}", f"Current page: {ctx.page or 'unknown'}"]
    lines.append("Filters applied on this page: " + ("; ".join(f"{f.label}: {f.text}" for f in applied) or "none (all data)"))
    if withheld:
        lines.append("A patient/HCP identifier filter is active on the page; it is not shared with you, "
                     "and the numbers below do not apply it.")
    if not_applied:
        lines.append("Saved filters that this page does NOT apply: " + "; ".join(f"{f.label}: {f.text}" for f in not_applied))
    lines.append("Filters as a tool argument (pass this to query_dashboard_metrics to respect the dashboard filters): "
                 + json.dumps(filters, default=str))
    if ctx.fields:
        lines.append("Fields selected on the page (rows): " + ", ".join(ctx.fields))
    if ctx.measures:
        lines.append("Measures selected on the page: " + ", ".join(ctx.measures))
    try:
        kpis = service.kpis(filters, CONTEXT_KPIS)
        fields = {f["name"]: f for f in kpis["fields"]}
        values = "\n".join(f"- {fields.get(k, {}).get('label', k)} [{k}]: {_format(v, fields.get(k, {}))}"
                           for k, v in kpis["values"].items())
        lines.append(f"Headline KPIs for these filters (from the dashboard's own queries):\n{values}")
    except (QueryError, DatabaseError) as exc:
        lines.append(f"Headline KPIs are unavailable for these filters: {exc}")
    return "\n".join(lines)
