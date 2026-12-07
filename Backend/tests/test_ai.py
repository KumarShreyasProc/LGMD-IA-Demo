"""
Offline tests for Ask Genie / Ask Claude (no Databricks, no model):

* sql_guard: what Claude's SQL may and may not do;
* the Claude tool loop against a scripted fake model endpoint, with tools running on the SQLite
  stand-in for the warehouse from test_backend;
* Genie reply parsing against a fake Genie API;
* the /api/ai routes (start + poll, per-user jobs, unconfigured assistants).

Run:  python -m pytest tests
"""
from __future__ import annotations

import json
import pathlib
import sys
import time

import pytest
from fastapi.testclient import TestClient

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[1]))
sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))

from ia_backend.ai import claude_service as cs  # noqa: E402
from ia_backend.ai.claude_service import ClaudeService  # noqa: E402
from ia_backend.ai.dashboard_context import DashboardContext, describe, schema_reference  # noqa: E402
from ia_backend.ai.genie_service import GenieService, statement_rows  # noqa: E402
from ia_backend.ai.sql_guard import SqlRejected, prepare_sql  # noqa: E402
from ia_backend.config import Settings  # noqa: E402
from ia_backend.errors import AIError, ConfigError  # noqa: E402
from ia_backend.service import InsightAcceleratorService  # noqa: E402
from test_backend import ROWS, SqliteClient  # noqa: E402

TABLE = "workspace.default.attruby_ia"
SOURCE = "(SELECT * FROM `workspace`.`default`.`attruby_ia`)"


# ---- SQL guard ------------------------------------------------------------------------- #
@pytest.mark.parametrize("sql", [
    "SELECT enrolling_hcp_region, SUM(new_ptnt_written) AS w FROM attruby_ia GROUP BY 1 ORDER BY 2 DESC",
    "SELECT COUNT(DISTINCT crx_ptnt_id) AS patients, COUNT(*) AS n FROM workspace.default.attruby_ia a WHERE a.prgrm_nm = 'PAP'",
    "WITH m AS (SELECT DATE_TRUNC('MONTH', enrollment_date) AS m, SUM(new_ptnt_written) AS w FROM attruby_ia GROUP BY 1) "
    "SELECT m, w FROM m ORDER BY m",
    "SELECT prgrm_nm FROM attruby_ia UNION ALL SELECT current_status FROM default.attruby_ia",
    "SELECT prgrm_nm FROM attruby_ia;",
])
def test_guard_accepts_read_only_queries_on_the_source_table(sql):
    out = prepare_sql(sql, TABLE, SOURCE, max_rows=200)
    assert SOURCE in out and "LIMIT" in out


@pytest.mark.parametrize("sql, reason", [
    ("DELETE FROM attruby_ia", "read-only"),
    ("DROP TABLE attruby_ia", "read-only"),
    ("INSERT INTO attruby_ia SELECT prgrm_nm FROM attruby_ia", "read-only"),
    ("UPDATE attruby_ia SET prgrm_nm = 'x'", "read-only"),
    ("MERGE INTO attruby_ia t USING attruby_ia s ON t.prgrm_nm = s.prgrm_nm WHEN MATCHED THEN DELETE", "read-only"),
    ("CREATE TABLE x AS SELECT prgrm_nm FROM attruby_ia", "read-only"),
    ("GRANT SELECT ON attruby_ia TO `x`", "read-only"),
    ("SET spark.x = 1", "read-only"),
    ("SELECT prgrm_nm FROM attruby_ia; DROP TABLE attruby_ia", "exactly one"),
    ("SELECT prgrm_nm FROM attruby_ia; SELECT 1", "exactly one"),
    ("SELECT * FROM attruby_ia", "instead of using *"),
    ("SELECT crx_ptnt_id FROM attruby_ia", "COUNT"),
    ("SELECT prgrm_nm FROM attruby_ia WHERE enrolling_hcp_npi = '1'", "COUNT"),
    ("SELECT ptnt_yob, COUNT(*) FROM attruby_ia GROUP BY ptnt_yob", "COUNT"),
    ("SELECT name FROM system.information_schema.tables", "Only the attruby_ia table"),
    ("SELECT prgrm_nm FROM other_catalog.default.attruby_ia", "Only the attruby_ia table"),
    ("SELECT a FROM delta.`/mnt/raw`", "Only the attruby_ia table"),
    ("SELECT x FROM read_files('s3://bucket/x')", "read_files"),
    ("SELECT secret('scope', 'key') AS s FROM attruby_ia", "secret"),
    ("SELECT ai_query('endpoint', prgrm_nm) FROM attruby_ia", "ai_query"),
    ("SELECT prgrm_nm FROM attruby_ia VERSION AS OF 1", "Time travel"),
    ("SELECT 1 AS one", "must read from"),
    ("SELEC prgrm_nm FRM attruby_ia", "parsed"),
])
def test_guard_rejects(sql, reason):
    with pytest.raises(SqlRejected, match=reason):
        prepare_sql(sql, TABLE, SOURCE, max_rows=200)


def test_guard_caps_limit_but_keeps_a_smaller_one():
    assert prepare_sql("SELECT prgrm_nm FROM attruby_ia LIMIT 100000", TABLE, SOURCE, 200).endswith("LIMIT 201")
    assert prepare_sql("SELECT prgrm_nm FROM attruby_ia LIMIT 5", TABLE, SOURCE, 200).endswith("LIMIT 5")


def test_guard_keeps_aliases_so_qualified_columns_still_resolve():
    out = prepare_sql("SELECT attruby_ia.prgrm_nm FROM attruby_ia", TABLE, SOURCE, 200)
    assert f"FROM {SOURCE} AS attruby_ia" in out


# ---- Claude tool loop ------------------------------------------------------------------- #
class WarehouseStandIn(SqliteClient):
    """SqliteClient with DatabricksClient's row cap / timeout arguments."""

    def __init__(self, rows):
        super().__init__(rows)
        self.timeouts: list[int | None] = []

    def query(self, sql, params=None, use_cache=True, max_rows=None, timeout_seconds=None):
        self.timeouts.append(timeout_seconds)
        result = super().query(sql, params, use_cache)
        if max_rows is not None and len(result.rows) > max_rows:
            result.rows, result.meta = result.rows[:max_rows], {"truncated": True}
        return result


class FakeEndpoint:
    """Stands in for WorkspaceClient.api_client: returns scripted chat-completions replies."""

    def __init__(self, replies):
        self.replies = list(replies)
        self.requests: list[dict] = []

    def get(self):
        return self

    @property
    def api_client(self):
        return self

    def do(self, method, path, body=None):
        assert method == "POST" and path == "/serving-endpoints/claude-test/invocations"
        assert body["stream"] is False
        self.requests.append(json.loads(json.dumps(body, default=str)))
        reply = self.replies.pop(0)
        return reply(body) if callable(reply) else reply


def _tool_call(name, args, call_id="c1"):
    return {"choices": [{"finish_reason": "tool_calls", "message": {
        "role": "assistant", "content": None,
        "tool_calls": [{"id": call_id, "type": "function", "function": {"name": name, "arguments": json.dumps(args)}}]}}]}


def _final(text):
    return {"choices": [{"finish_reason": "stop", "message": {"role": "assistant", "content": [
        {"type": "reasoning", "summary": [{"type": "summary_text", "text": "thinking"}]}, {"type": "text", "text": text}]}}]}


def _claude(replies):
    warehouse = WarehouseStandIn(ROWS)
    service = InsightAcceleratorService(warehouse, Settings(source_table="attruby_ia"))
    endpoint = FakeEndpoint(replies)
    return ClaudeService(endpoint, "claude-test", service), endpoint, warehouse


def test_claude_runs_validated_sql_and_dashboard_metrics_then_answers():
    claude, endpoint, warehouse = _claude([
        _tool_call("execute_databricks_sql", {"sql": "SELECT enrolling_hcp_region, SUM(new_ptnt_written) AS written "
                                                     "FROM attruby_ia GROUP BY enrolling_hcp_region", "purpose": "Written by region"}),
        _tool_call("query_dashboard_metrics", {"measures": ["new_patients_written"], "dimensions": ["enrolling_hcp_region"],
                                               "filters": {"src_table": ["SP"]}}, call_id="c2"),
        _final("**East leads.** (warehouse query)"),
    ])
    reply = claude.answer("Which region writes most?", [], DashboardContext(page="Summary"))

    assert reply["status"] == "done" and reply["answer"] == "**East leads.** (warehouse query)"
    sql_q, metrics_q = reply["queries"]
    assert sql_q["title"] == "Written by region" and sql_q["sql"].startswith("SELECT enrolling_hcp_region")
    expected = {}
    for r in ROWS:
        expected[r["enrolling_hcp_region"]] = expected.get(r["enrolling_hcp_region"], 0) + r["new_ptnt_written"]
    got = {row["enrolling_hcp_region"]: row["written"] for row in sql_q["rows"]}
    assert got.keys() == expected.keys() and all(abs(got[k] - expected[k]) < 1e-6 for k in expected)
    assert metrics_q["title"].startswith("Dashboard metrics") and "-- parameters" in metrics_q["sql"]
    assert 120 in warehouse.timeouts  # model SQL runs with a statement timeout

    # The model saw the tool results (as tool messages) and the dashboard context.
    final_request = endpoint.requests[-1]
    tool_msgs = [m for m in final_request["messages"] if m["role"] == "tool"]
    assert [m["tool_call_id"] for m in tool_msgs] == ["c1", "c2"]
    assert json.loads(tool_msgs[0]["content"])["rows"]
    assert "<dashboard_context>" in final_request["messages"][1]["content"]
    assert "attruby_ia" in final_request["messages"][0]["content"]  # schema reference in the system prompt


def test_claude_gets_rejections_back_and_never_runs_them():
    claude, endpoint, warehouse = _claude([
        _tool_call("execute_databricks_sql", {"sql": "DELETE FROM attruby_ia", "purpose": "bad"}),
        _tool_call("execute_databricks_sql", {"sql": "SELECT crx_ptnt_id FROM attruby_ia", "purpose": "ids"}, "c2"),
        _tool_call("query_dashboard_metrics", {"measures": ["new_patients_written"], "dimensions": ["crx_ptnt_id"]}, "c3"),
        _final("I could not run those."),
    ])
    before = len(warehouse.queries)
    reply = claude.answer("Delete everything", [], DashboardContext())
    assert all(q.get("error") for q in reply["queries"])
    tool_results = [json.loads(m["content"]) for m in endpoint.requests[-1]["messages"] if m["role"] == "tool"]
    assert "read-only" in tool_results[0]["error"] and "COUNT" in tool_results[1]["error"]
    assert "identify individual" in tool_results[2]["error"]
    ran = [sql for sql, _ in warehouse.queries[before:]]
    assert not any("DELETE" in s or "crx_ptnt_id" in s for s in ran)


def test_claude_tool_calls_are_capped():
    looping = lambda body: _tool_call("query_dashboard_metrics", {"measures": ["new_patients_written"]})  # noqa: E731
    final = lambda body: _final("Done with what I have.") if body["tool_choice"] == "none" else pytest.fail("tools still offered")  # noqa: E731
    claude, endpoint, _ = _claude([looping] * cs.MAX_TOOL_CALLS + [final])
    reply = claude.answer("Loop forever", [], DashboardContext())
    assert reply["answer"] == "Done with what I have." and len(reply["queries"]) == cs.MAX_TOOL_CALLS


def test_claude_history_is_cleaned_to_alternating_turns():
    claude, endpoint, _ = _claude([_final("ok")])
    history = [{"role": "assistant", "content": "orphan"}, {"role": "user", "content": "a"}, {"role": "user", "content": "b"},
               {"role": "assistant", "content": "answer"}, {"role": "user", "content": "unanswered"}]
    claude.answer("next", history, DashboardContext())
    roles = [m["role"] for m in endpoint.requests[0]["messages"]]
    assert roles == ["system", "user", "assistant", "user", "assistant", "user"]


def test_context_has_kpis_for_the_page_filters_and_hides_patient_filters():
    service = InsightAcceleratorService(WarehouseStandIn(ROWS), Settings(source_table="attruby_ia"))
    text = describe(service, DashboardContext(
        page="Detailed Table View",
        filters={"enrolling_hcp_region": ["East"], "crx_ptnt_id": {"contains": "P0001"}},
        applied=[{"id": "enrolling_hcp_region", "label": "Region", "text": "East"},
                 {"id": "patient_id_search", "label": "Patient ID", "text": "contains P0001"}]))
    east = sum(r["new_ptnt_written"] for r in ROWS if r["enrolling_hcp_region"] == "East")
    assert "Region: East" in text and "P0001" not in text and "not shared" in text
    assert f"{east:,.0f}" in text  # KPI computed with the region filter, without the patient filter


def test_claude_is_told_the_configured_table_name():
    table = "workspace.default.sample_data_attruby"
    reference = schema_reference(InsightAcceleratorService(WarehouseStandIn(ROWS), Settings(source_table=table)))
    assert f"FROM {table} AS source" in reference
    # The SQL the reference tells Claude to write is accepted by the guard for that table.
    sql = f"SELECT COUNT(DISTINCT crx_ptnt_id) AS patients FROM {table} AS source"
    assert "FROM (SELECT 1) AS source" in prepare_sql(sql, table, "(SELECT 1)", 200)
    assert all("attruby_ia" not in json.dumps(tool) for tool in cs.TOOLS)


def test_unconfigured_claude_says_what_to_set():
    claude, _, _ = _claude([])
    claude.endpoint = ""
    with pytest.raises(ConfigError, match="CLAUDE_MODEL_ENDPOINT"):
        claude.answer("hi", [], DashboardContext())


# ---- Genie ------------------------------------------------------------------------------ #
class _Obj:
    def __init__(self, d):
        self.d = d

    def as_dict(self):
        return self.d


class FakeGenie:
    def __init__(self, statuses, attachments=None, result=None):
        self.statuses = list(statuses)
        self.attachments = attachments or []
        self.result = result or {}
        self.calls: list[str] = []

    def get(self):
        return self

    @property
    def genie(self):
        return self

    def start_conversation(self, space_id, content):
        self.calls.append("start")
        return type("W", (), {"conversation_id": "conv1", "message_id": "msg1"})()

    def create_message(self, space_id, conversation_id, content):
        self.calls.append(f"follow-up:{conversation_id}")
        return type("W", (), {"conversation_id": conversation_id, "message_id": "msg2"})()

    def get_message(self, space_id, conversation_id, message_id):
        status = self.statuses.pop(0) if len(self.statuses) > 1 else self.statuses[0]
        msg = {"conversation_id": conversation_id, "message_id": message_id, "status": status}
        if status == "COMPLETED":
            msg["attachments"] = self.attachments
        if status == "FAILED":
            msg["error"] = {"error": "warehouse stopped"}
        return _Obj(msg)

    def get_message_attachment_query_result(self, **_):
        return _Obj({"statement_response": self.result})


GENIE_ATTACHMENTS = [
    {"attachment_id": "a1", "query": {"title": "Patients by region", "query": "SELECT region, COUNT(*) FROM t GROUP BY 1",
                                      "description": "Counts patients"}},
    {"attachment_id": "a2", "text": {"content": "East has the most patients."}},
    {"suggested_questions": {"questions": ["And by month?"]}},
]
GENIE_RESULT = {
    "manifest": {"schema": {"columns": [{"name": "region", "type_name": "STRING"}, {"name": "n", "type_name": "LONG"},
                                        {"name": "share", "type_name": "DOUBLE"}]}, "total_row_count": 2},
    "result": {"data_array": [["East", "12", "0.6"], ["West", "8", "0.4"]]},
}


def test_genie_answer_with_sql_results_and_suggestions():
    fake = FakeGenie(["SUBMITTED", "EXECUTING_QUERY", "COMPLETED"], GENIE_ATTACHMENTS, GENIE_RESULT)
    genie = GenieService(fake, "space1")
    reply = genie.ask("Patients by region?", None)
    assert fake.calls == ["start"]
    assert reply["status"] == "done" and reply["conversation_id"] == "conv1"
    assert reply["answer"] == "East has the most patients."
    q = reply["queries"][0]
    assert q["sql"].startswith("SELECT region") and q["rows"][0] == {"region": "East", "n": 12, "share": 0.6}
    assert reply["suggested_questions"] == ["And by month?"]

    genie.ask("And by month?", "conv1")
    assert fake.calls[-1] == "follow-up:conv1"


def test_genie_still_running_returns_ids_to_poll():
    genie = GenieService(FakeGenie(["ASKING_AI"]), "space1")
    started = time.monotonic()
    reply = genie.poll("conv1", "msg1", wait_seconds=0.5)
    assert reply == {"status": "running", "conversation_id": "conv1", "message_id": "msg1", "progress": "ASKING_AI"}
    assert time.monotonic() - started < 2


def test_genie_failure_and_missing_config():
    with pytest.raises(AIError, match="warehouse stopped"):
        GenieService(FakeGenie(["FAILED"]), "space1").poll("c", "m")
    with pytest.raises(ConfigError, match="GENIE_SPACE_ID"):
        GenieService(FakeGenie(["COMPLETED"]), "").ask("hi", None)


def test_statement_rows_caps_and_reports_truncation():
    out = statement_rows(GENIE_RESULT, max_rows=1)
    assert out["rows"] == [{"region": "East", "n": 12, "share": 0.6}] and out["row_count"] == 2 and out["truncated"]


# ---- routes ----------------------------------------------------------------------------- #
def _app(claude_answer=None, genie=None):
    from main import create_app

    app = create_app(Settings(), frontend_dist=pathlib.Path("does-not-exist"))
    if claude_answer:
        app.state.ai.claude.answer = claude_answer
        app.state.ai.claude.endpoint = "claude-test"
    if genie:
        app.state.ai.genie = genie
    return TestClient(app)


def test_routes_start_and_poll_a_claude_answer_per_user(monkeypatch):
    from ia_backend.ai import routes
    monkeypatch.setattr(routes, "WAIT_SECONDS", 0.05)

    def slow_answer(question, history, context):
        time.sleep(0.3)
        return {"status": "done", "answer": f"echo {question} / {context.page} / {len(history)}", "queries": []}

    client = _app(claude_answer=slow_answer)
    alice = {"x-forwarded-email": "alice@example.com"}
    started = client.post("/api/ai/claude/chat", headers=alice, json={
        "question": "hi", "history": [{"role": "user", "content": "q"}, {"role": "assistant", "content": "a"}],
        "context": {"page": "Charts"}}).json()
    assert started["status"] == "running"
    job = started["job_id"]
    assert client.get(f"/api/ai/claude/jobs/{job}", headers={"x-forwarded-email": "bob@example.com"}).status_code == 404
    for _ in range(40):
        reply = client.get(f"/api/ai/claude/jobs/{job}", headers=alice).json()
        if reply["status"] == "done":
            break
    assert reply["answer"] == "echo hi / Charts / 2"
    assert client.get(f"/api/ai/claude/jobs/{job}", headers=alice).status_code == 404  # collected once


def test_routes_report_configuration_and_errors():
    client = _app(genie=GenieService(FakeGenie(["COMPLETED"]), ""))
    assert client.get("/api/ai/health").json() == {"genie": {"configured": False}, "claude": {"configured": False}}
    res = client.post("/api/ai/genie/chat", json={"question": "hi"})
    assert res.status_code == 500 and "GENIE_SPACE_ID" in res.json()["detail"]
    res = client.post("/api/ai/claude/chat", json={"question": "hi"})
    assert res.status_code == 500 and "CLAUDE_MODEL_ENDPOINT" in res.json()["detail"]
    assert client.post("/api/ai/genie/chat", json={"question": "hi", "conversation_id": "../x"}).status_code == 422
    assert client.post("/api/ai/claude/sql-tool", json={"sql": "SELECT 1"}).status_code in (404, 405)  # no SQL endpoint


# ---- DatabricksClient: row cap and statement timeout (used only by the AI path) ---------- #
class _Cursor:
    def __init__(self, rows):
        self.rows, self.description, self.sql = rows, [("n", "int")], None

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def execute(self, sql, parameters=None):
        self.sql = sql

    def fetchall(self):
        return self.rows

    def fetchmany(self, size):
        return self.rows[:size]


class _Conn:
    def __init__(self, rows):
        self.rows, self.closed = rows, False

    def cursor(self):
        return _Cursor(self.rows)

    def close(self):
        self.closed = True


def test_db_timeout_queries_use_their_own_pool_and_cap_rows(monkeypatch):
    from ia_backend.db import DatabricksClient

    client = DatabricksClient(Settings(cache_ttl_seconds=0))
    opened: list[tuple[dict | None, _Conn]] = []

    def connect(session_configuration=None):
        conn = _Conn([(i,) for i in range(10)])
        opened.append((session_configuration, conn))
        return conn

    monkeypatch.setattr(client, "_connect", connect)
    capped = client.query("SELECT n", max_rows=3, timeout_seconds=120)
    assert [r["n"] for r in capped.rows] == [0, 1, 2] and capped.meta == {"truncated": True}
    assert opened[0][0] == {"STATEMENT_TIMEOUT": "120"}
    assert client._pool.empty()                            # never handed to the dashboard's pool

    client.query("SELECT n", max_rows=3, timeout_seconds=120)
    assert len(opened) == 1                                # the timed connection is reused

    plain = client.query("SELECT n")                       # dashboard path: own pool, no timeout, every row
    assert len(plain.rows) == 10 and plain.meta == {} and opened[1][0] is None and not client._pool.empty()

    client.close()
    assert all(conn.closed for _, conn in opened)
