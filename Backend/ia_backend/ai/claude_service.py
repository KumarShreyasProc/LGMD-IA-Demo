"""
Ask Claude: an analytics assistant on a Databricks Model Serving endpoint hosting Claude.

The model is called through the Databricks SDK (`POST /serving-endpoints/{endpoint}/invocations`,
the Foundation Model APIs chat format) with the app's own Databricks credentials, so prompts and
data stay inside the Databricks workspace. The model never receives credentials: it can only ask
for one of two backend tools, which run here and return their results to it:

* query_dashboard_metrics – the dashboard's own semantic model (InsightAcceleratorService.query):
  same measure formulas, filters and cache as the visuals, and no SQL from the model.
* execute_databricks_sql – a read-only SELECT on the dashboard's source table, checked by
  sql_guard and run on the existing DatabricksClient with a row cap and a statement timeout.

The loop allows at most MAX_TOOL_CALLS tool calls per question, then asks for a final answer.
"""
from __future__ import annotations

import hashlib
import json
import logging
import time
from typing import Any

from ..errors import ConfigError, DatabaseError, QueryError
from ..service import InsightAcceleratorService
from . import AIError, WorkspaceClients
from .dashboard_context import DASHBOARD_NAME, DashboardContext, describe, is_protected, schema_reference
from .sql_guard import SqlRejected, prepare_sql

log = logging.getLogger(__name__)

MAX_TOOL_CALLS = 8
MAX_ROWS = 200                 # rows a tool returns (to the model and the browser)
MAX_RESULT_CHARS = 30_000      # tool result size sent back to the model
SQL_TIMEOUT_SECONDS = 120
MAX_TOKENS = 4096
HISTORY_MESSAGES = 20
HISTORY_CHARS = 8_000          # per earlier message

SYSTEM_PROMPT = """You are the analytics assistant built into the {dashboard} dashboard, used by a commercial \
analytics team at a biopharmaceutical company. You explain KPI changes, trends, anomalies and segment \
differences in patient and HCP metrics, and write concise, management-ready answers.

How you work:
- Each question comes with the current dashboard context: page, active filters and headline KPIs. Start from it.
- When the context is not enough, get data with your tools. Prefer query_dashboard_metrics: it uses the \
dashboard's own measure definitions, so its numbers match the visuals. Use execute_databricks_sql only for \
questions the measures and dimensions cannot express.
- Respect the active dashboard filters: pass the context's filter object to query_dashboard_metrics (or apply \
the same conditions in SQL) unless the user asks about other data, and say which filters your numbers use.
- If a tool returns an error, fix the request and try again, or explain what could not be retrieved.

Accuracy rules (these matter more than anything else):
- Use only numbers from the dashboard context or from tool results in this conversation. Never estimate, \
round-trip from memory or invent a number.
- Never say a query was run unless a tool result shows it. Say where each number comes from: \
"dashboard context" or "warehouse query".
- Separate facts (what the data shows) from hypotheses (possible drivers); label hypotheses as such and \
say what data would confirm them.
- If the data cannot answer the question, say so and say what is missing.
- Percentages from tools are fractions (0.734 = 73.4%).

Privacy: never try to list or identify individual patients or HCP contact details. Patient and HCP \
identifier columns may only be counted (e.g. COUNT(DISTINCT crx_ptnt_id)); the tools reject anything else.

Format answers in Markdown: a one-line answer first, then supporting points or a small table. Keep SQL out \
of the answer text; the user can see every query you ran.

{schema}"""

FILTER_HELP = (
    'Object keyed by dimension name, e.g. {"enrolling_hcp_region": ["East", "West"], '
    '"enrollment_date": {"between": ["2025-01-01", "2025-06-30"]}, "prgrm_nm": {"not_in": ["Free Trial"]}}. '
    "A list means IN (null = blank). Operators: eq ne gt gte lt lte in not_in between is_null contains."
)

TOOLS = [
    {
        "type": "function",
        "function": {
            "name": "query_dashboard_metrics",
            "description": (
                "Aggregate the dashboard's measures, optionally grouped by dimensions, with the dashboard's "
                "filter format. Uses exactly the formulas the dashboard visuals use. For trends, group by a "
                "period dimension such as enrollment_by_month or first_fill_by_quarter."),
            "parameters": {
                "type": "object",
                "properties": {
                    "measures": {"type": "array", "items": {"type": "string"}, "description": "Measure names, e.g. new_patients_written"},
                    "dimensions": {"type": "array", "items": {"type": "string"}, "description": "Dimension names to group by (may be empty)"},
                    "filters": {"type": "object", "description": FILTER_HELP},
                    "order_by": {"type": "array", "items": {"type": "string"}, "description": "Selected names; prefix with - for descending"},
                    "limit": {"type": "integer", "description": f"Maximum rows (at most {MAX_ROWS})"},
                },
                "required": ["measures"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "execute_databricks_sql",
            "description": (
                "Run one read-only Databricks SQL SELECT on the dashboard's source table (named in the system prompt). "
                "Other tables, writes, * and protected identifier columns (except inside COUNT) are rejected. "
                f"At most {MAX_ROWS} rows are returned."),
            "parameters": {
                "type": "object",
                "properties": {
                    "sql": {"type": "string", "description": "A single SELECT statement"},
                    "purpose": {"type": "string", "description": "One short line: what this query checks (shown to the user)"},
                },
                "required": ["sql", "purpose"],
            },
        },
    },
]


class ToolFailed(Exception):
    """A tool call could not run; the message goes back to the model."""


def _text(content: Any) -> str:
    """Message content may be a string or a list of parts (Claude: reasoning + text parts)."""
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        return "\n".join(p.get("text", "") for p in content if isinstance(p, dict) and p.get("type") == "text")
    return ""


def _clean_history(history: list[dict]) -> list[dict]:
    """Earlier turns as alternating user/assistant text, starting with a user turn."""
    out: list[dict] = []
    for turn in history[-HISTORY_MESSAGES:]:
        role, content = turn.get("role"), str(turn.get("content") or "").strip()[:HISTORY_CHARS]
        if role not in ("user", "assistant") or not content:
            continue
        if out and out[-1]["role"] == role:
            out[-1]["content"] += "\n\n" + content
        else:
            out.append({"role": role, "content": content})
    while out and out[0]["role"] != "user":
        out.pop(0)
    if out and out[-1]["role"] == "user":  # the new question is added as a user turn after this
        out.append({"role": "assistant", "content": "(no answer)"})
    return out


class ClaudeService:
    def __init__(self, clients: WorkspaceClients, endpoint: str, service: InsightAcceleratorService):
        self.clients = clients
        self.endpoint = endpoint
        self.service = service
        self._system: str | None = None

    @property
    def configured(self) -> bool:
        return bool(self.endpoint)

    def answer(self, question: str, history: list[dict], context: DashboardContext) -> dict:
        if not self.endpoint:
            raise ConfigError("Ask Claude is not configured: set CLAUDE_MODEL_ENDPOINT in app.yaml (or .env locally).")
        if self._system is None:
            self._system = SYSTEM_PROMPT.format(dashboard=DASHBOARD_NAME, schema=schema_reference(self.service))
        messages: list[dict] = [{"role": "system", "content": self._system}, *_clean_history(history),
                                {"role": "user", "content": f"<dashboard_context>\n{describe(self.service, context)}\n"
                                                            f"</dashboard_context>\n\n{question}"}]
        queries: list[dict] = []
        calls = 0
        while True:
            budget_left = calls < MAX_TOOL_CALLS
            reply = self._invoke(messages, tool_choice="auto" if budget_left else "none")
            choice = (reply.get("choices") or [{}])[0]
            message = choice.get("message") or {}
            tool_calls = message.get("tool_calls") or []
            if not tool_calls or not budget_left:
                text = _text(message.get("content")).strip() or "I could not produce an answer."
                if choice.get("finish_reason") == "length":
                    text += "\n\n_(The answer was cut off at the length limit.)_"
                return {"status": "done", "answer": text, "queries": queries}
            messages.append(message)  # echoed back unchanged (keeps any reasoning parts)
            for call in tool_calls:
                calls += 1
                result, shown = self._run_tool(call)
                if shown:
                    queries.append(shown)
                messages.append({"role": "tool", "tool_call_id": call.get("id"), "content": result})
            if calls >= MAX_TOOL_CALLS:
                messages.append({"role": "user", "content": "Tool limit reached for this question. Answer now with the "
                                                            "data you have and say what is still missing."})

    # ---- model endpoint ------------------------------------------------------------------- #
    def _invoke(self, messages: list[dict], tool_choice: str) -> dict:
        body = {"messages": messages, "tools": TOOLS, "tool_choice": tool_choice,
                "max_tokens": MAX_TOKENS, "stream": False}
        started = time.perf_counter()
        try:
            reply = self.clients.get().api_client.do(
                "POST", f"/serving-endpoints/{self.endpoint}/invocations", body=body)
        except ConfigError:
            raise
        except Exception as exc:  # noqa: BLE001 - SDK raises typed DatabricksError subclasses
            raise AIError(f"The Claude endpoint '{self.endpoint}' failed: {exc}") from exc
        usage = reply.get("usage") or {}
        log.info("Claude call: %.1fs, %s input / %s output tokens", time.perf_counter() - started,
                 usage.get("prompt_tokens"), usage.get("completion_tokens"))
        return reply

    # ---- tools ---------------------------------------------------------------------------- #
    def _run_tool(self, call: dict) -> tuple[str, dict | None]:
        fn = call.get("function") or {}
        name = fn.get("name")
        try:
            raw = fn.get("arguments") or {}
            args = json.loads(raw) if isinstance(raw, str) else dict(raw)
            if not isinstance(args, dict):
                raise ValueError("arguments must be an object")
        except (ValueError, TypeError) as exc:
            return json.dumps({"error": f"Invalid tool arguments: {exc}"}), None
        started = time.perf_counter()
        try:
            if name == "query_dashboard_metrics":
                shown, result = self._metrics(args)
            elif name == "execute_databricks_sql":
                shown, result = self._sql(args)
            else:
                return json.dumps({"error": f"Unknown tool {name}"}), None
        except ToolFailed as exc:
            log.info("Claude tool %s rejected: %s", name, exc)
            shown = getattr(exc, "shown", None) or {"title": str(name)}
            shown["error"] = str(exc)
            return json.dumps({"error": str(exc)}), shown
        log.info("Claude tool %s: %d rows in %.2fs (sql %s)", name, len(result["rows"]),
                 time.perf_counter() - started, hashlib.sha256((shown.get("sql") or "").encode()).hexdigest()[:12])
        shown.update(result)
        return _result_for_model(result), shown

    def _metrics(self, args: dict) -> tuple[dict, dict]:
        measures = [str(m) for m in args.get("measures") or []]
        dimensions = [str(d) for d in args.get("dimensions") or []]
        filters = args.get("filters") or {}
        order_by = [str(o) for o in args.get("order_by") or []]
        title = "Dashboard metrics: " + ", ".join(measures) + (f" by {', '.join(dimensions)}" if dimensions else "")
        shown = {"title": title}
        try:
            limit = min(int(args.get("limit") or MAX_ROWS), MAX_ROWS)
            if not isinstance(filters, dict):
                raise QueryError("filters must be an object keyed by dimension name.")
            protected = [n for n in [*dimensions, *filters, *(o.lstrip("-").split()[0] for o in order_by if o.strip())]
                         if is_protected(n)]
            if protected:
                raise QueryError(f"{', '.join(sorted(set(protected)))} identify individual patients or HCPs and cannot "
                                 "be grouped, filtered or sorted on. Use execute_databricks_sql with COUNT(DISTINCT ...) to count them.")
            query = self.service.builder.aggregate(measures, dimensions, filters, order_by, limit + 1)
            shown["sql"] = query.sql + (f"\n-- parameters: {json.dumps(query.params, default=str)}" if query.params else "")
            result = self.service.query(measures, dimensions, filters, order_by, limit + 1)
        except (QueryError, ValueError, TypeError) as exc:
            raise _failed(exc, shown)
        except DatabaseError as exc:
            raise _failed(f"The warehouse query failed: {exc}", shown)
        return shown, _rows(result.columns, result.rows, limit)

    def _sql(self, args: dict) -> tuple[dict, dict]:
        sql = str(args.get("sql") or "").strip()
        shown = {"title": str(args.get("purpose") or "Warehouse query")[:200], "sql": sql}
        try:
            source = self.service.builder.source_from
            source_sql = source[: -len(" AS source")] if source.endswith(" AS source") else source
            statement = prepare_sql(sql, self.service.settings.source_table, source_sql, MAX_ROWS)
            result = self.service.client.query(statement, use_cache=False, max_rows=MAX_ROWS,
                                               timeout_seconds=SQL_TIMEOUT_SECONDS)
        except SqlRejected as exc:
            raise _failed(f"Query rejected: {exc}", shown)
        except DatabaseError as exc:
            raise _failed(f"The warehouse query failed: {exc}", shown)
        out = _rows(result.columns, result.rows, MAX_ROWS)
        out["truncated"] = out["truncated"] or bool(result.meta.get("truncated"))
        return shown, out


def _failed(exc: Exception | str, shown: dict) -> ToolFailed:
    err = ToolFailed(str(exc))
    err.shown = shown
    return err


def _rows(columns: list[str], rows: list[dict], limit: int) -> dict:
    return {"columns": columns, "rows": rows[:limit], "row_count": len(rows[:limit]), "truncated": len(rows) > limit}


def _result_for_model(result: dict) -> str:
    """JSON for the model, cut to MAX_RESULT_CHARS by dropping rows (and saying so)."""
    rows = result["rows"]
    payload = {**result}
    text = json.dumps(payload, default=str)
    while len(text) > MAX_RESULT_CHARS and payload["rows"]:
        payload["rows"] = payload["rows"][: len(payload["rows"]) // 2]
        payload["note"] = f"Only the first {len(payload['rows'])} of {len(rows)} rows are shown to keep the result small."
        payload["truncated"] = True
        text = json.dumps(payload, default=str)
    return text
