"""Offline tests of the HTTP layer: requests go through the FastAPI app in-process,
with the SQLite stand-in from test_backend.py behind the service."""
from __future__ import annotations

import asyncio
import csv
import io
import json
import pathlib
import sys

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[1]))
sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))

from ia_backend.api import DEFAULT_QUERY_LIMIT, csv_cell  # noqa: E402
from ia_backend.config import Settings  # noqa: E402
from ia_backend.query_builder import MAX_DETAIL_ROWS  # noqa: E402
from test_backend import ROWS, _service  # noqa: E402


def _app(service=None):
    from main import create_app
    app = create_app(Settings(), frontend_dist=pathlib.Path("missing"))
    app.state.service = service or _service()
    return app


def asgi_request(app, method: str, path: str, body: dict | None = None, headers: dict | None = None):
    """In-process request against the ASGI app; returns (status, headers, body bytes)."""
    payload = json.dumps(body).encode() if body is not None else b""
    raw_headers = [(b"host", b"test"), (b"content-type", b"application/json")]
    raw_headers += [(k.lower().encode(), v.encode()) for k, v in (headers or {}).items()]
    scope = {"type": "http", "asgi": {"version": "3.0"}, "http_version": "1.1", "method": method,
             "scheme": "http", "path": path, "raw_path": path.encode(), "root_path": "",
             "query_string": b"", "headers": raw_headers, "client": ("test", 1), "server": ("test", 80)}

    async def call() -> list[dict]:
        sent: list[dict] = []
        finished = asyncio.Event()
        requested = False

        async def receive():
            nonlocal requested
            if not requested:
                requested = True
                return {"type": "http.request", "body": payload, "more_body": False}
            await finished.wait()
            return {"type": "http.disconnect"}

        async def send(message):
            sent.append(message)
            if message["type"] == "http.response.body" and not message.get("more_body"):
                finished.set()

        await asyncio.wait_for(app(scope, receive, send), timeout=10)
        return sent

    sent = asyncio.run(call())
    start = next(m for m in sent if m["type"] == "http.response.start")
    out_headers = {k.decode().lower(): v.decode() for k, v in start["headers"]}
    return start["status"], out_headers, b"".join(m.get("body", b"") for m in sent if m["type"] == "http.response.body")


# ---- item 2: paging, export, query cap ------------------------------------- #
def test_patients_page_and_total_match_separate_queries():
    svc = _service()
    filters = {"src_table": ["SP", "HUB"]}
    result = svc.patients(["crx_ptnt_id", "enrollment_date"], filters, ["crx_ptnt_id"], limit=25, offset=25)
    expected = sorted(r["crx_ptnt_id"] for r in ROWS if r["src_table"] in ("SP", "HUB"))
    assert [r["crx_ptnt_id"] for r in result["rows"]] == expected[25:50]
    assert result["total"] == len(expected) and result["limit"] == 25 and result["offset"] == 25


def test_patients_endpoint_sorts_on_the_server():
    status, _, body = asgi_request(_app(), "POST", "/api/patients", {
        "columns": ["crx_ptnt_id", "enrollment_date"], "filters": {"src_table": ["SP"]},
        "order_by": ["-crx_ptnt_id"], "limit": 10, "offset": 0})
    data = json.loads(body)
    expected = sorted((r["crx_ptnt_id"] for r in ROWS if r["src_table"] == "SP"), reverse=True)
    assert status == 200 and [r["crx_ptnt_id"] for r in data["rows"]] == expected[:10]
    assert data["total"] == len(expected)


def test_export_streams_csv_with_labels_and_filters():
    status, headers, body = asgi_request(_app(), "POST", "/api/patients/export", {
        "columns": ["crx_ptnt_id", "enrolling_hcp_region"], "filters": {"src_table": ["HUB"]},
        "order_by": ["crx_ptnt_id"], "labels": {"crx_ptnt_id": "Patient ID"}})
    assert status == 200 and headers["content-type"].startswith("text/csv")
    assert "attachment" in headers["content-disposition"]
    lines = list(csv.reader(io.StringIO(body.decode("utf-8-sig"))))
    assert lines[0] == ["Patient ID", "enrolling_hcp_region"]
    hub = sorted((r for r in ROWS if r["src_table"] == "HUB"), key=lambda r: r["crx_ptnt_id"])
    assert lines[1:] == [[r["crx_ptnt_id"], r["enrolling_hcp_region"] or ""] for r in hub]


def test_export_is_capped_like_the_table():
    svc = _service()
    svc.patients_export(["crx_ptnt_id"])
    sql, _ = svc.client.queries[-1]
    assert sql.endswith(f"LIMIT {MAX_DETAIL_ROWS} OFFSET 0")


def test_csv_cells_cannot_start_a_formula():
    for raw in ("=SUM(A1)", "+1", "-5", "@cmd", "\tx", "\rx"):
        assert csv_cell(raw) == "'" + raw
    assert csv_cell(-5) == "'-5"  # every cell, numbers included
    assert csv_cell("Smith") == "Smith" and csv_cell(None) == "" and csv_cell(3) == "3"


def test_query_without_limit_gets_the_default_cap():
    app = _app()
    status, _, _ = asgi_request(app, "POST", "/api/query", {"measures": ["new_patients_written"],
                                                           "dimensions": ["crx_ptnt_id"]})
    sql, _ = app.state.service.client.queries[-1]
    assert status == 200 and sql.endswith(f"LIMIT {DEFAULT_QUERY_LIMIT}")
    status, _, _ = asgi_request(app, "POST", "/api/query", {"measures": ["new_patients_written"], "limit": 60_000})
    assert status == 400  # MAX_AGGREGATE_ROWS still enforced
