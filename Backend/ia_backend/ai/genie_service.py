"""
Ask Genie: the Databricks Genie Conversation API, through the Databricks SDK.

Genie writes and runs its own SQL on the warehouse configured in the Genie Space, as the app's
service principal, so this service does not use the dashboard's SQL connection.

Answers can take longer than a Databricks App request may stay open, so asking returns as soon
as Genie finishes or after WAIT_SECONDS, whichever comes first; the browser then polls `poll()`
with the conversation and message ids until the answer is ready.
"""
from __future__ import annotations

import logging
import time
from typing import Any

from ..errors import ConfigError
from . import AIError, WorkspaceClients

log = logging.getLogger(__name__)

WAIT_SECONDS = 15      # per request: stays under the Databricks Apps proxy timeout
MAX_ROWS = 200         # rows of each Genie result sent to the browser
_DONE, _FAILED = "COMPLETED", {"FAILED", "CANCELLED"}
_NUMERIC = {"BYTE", "SHORT", "INT", "LONG", "FLOAT", "DOUBLE", "DECIMAL"}


class GenieService:
    def __init__(self, clients: WorkspaceClients, space_id: str):
        self.clients = clients
        self.space_id = space_id

    @property
    def configured(self) -> bool:
        return bool(self.space_id)

    def _genie(self):
        if not self.space_id:
            raise ConfigError("Ask Genie is not configured: set GENIE_SPACE_ID in app.yaml (or .env locally).")
        return self.clients.get().genie

    def ask(self, question: str, conversation_id: str | None) -> dict:
        genie = self._genie()
        try:
            if conversation_id:
                started = genie.create_message(space_id=self.space_id, conversation_id=conversation_id, content=question)
            else:
                started = genie.start_conversation(space_id=self.space_id, content=question)
        except Exception as exc:  # noqa: BLE001
            raise AIError(f"Genie could not take the question: {exc}") from exc
        log.info("Genie message started (conversation %s)", started.conversation_id)
        return self.poll(started.conversation_id, started.message_id)

    def poll(self, conversation_id: str, message_id: str, wait_seconds: float = WAIT_SECONDS) -> dict:
        genie = self._genie()
        deadline = time.monotonic() + wait_seconds
        delay = 1.0
        while True:
            try:
                message = genie.get_message(space_id=self.space_id, conversation_id=conversation_id,
                                            message_id=message_id).as_dict()
            except Exception as exc:  # noqa: BLE001
                raise AIError(f"Could not read Genie's answer: {exc}") from exc
            status = message.get("status")
            if status == _DONE:
                return self._reply(message)
            if status in _FAILED:
                detail = (message.get("error") or {}).get("error") or status.lower()
                raise AIError(f"Genie could not answer: {detail}")
            if time.monotonic() + delay > deadline:
                return {"status": "running", "conversation_id": conversation_id, "message_id": message_id,
                        "progress": status}
            time.sleep(delay)
            delay = min(delay * 1.5, 3.0)

    # ---- completed message -> reply ------------------------------------------------------- #
    def _reply(self, message: dict) -> dict:
        texts: list[str] = []
        queries: list[dict] = []
        suggestions: list[str] = []
        for att in message.get("attachments") or []:
            if att.get("text", {}).get("content"):
                texts.append(att["text"]["content"])
            if att.get("query"):
                queries.append(self._query(message, att))
            if att.get("suggested_questions"):
                suggestions.extend(att["suggested_questions"].get("questions") or [])
        if not texts:
            texts = [q.pop("description") for q in queries if q.get("description")] or ["Genie returned no text answer."]
        for q in queries:
            q.pop("description", None)
        return {
            "status": "done",
            "conversation_id": message.get("conversation_id"),
            "message_id": message.get("message_id"),
            "answer": "\n\n".join(texts),
            "queries": queries,
            "suggested_questions": suggestions,
        }

    def _query(self, message: dict, attachment: dict) -> dict:
        q = attachment["query"]
        out: dict[str, Any] = {"title": q.get("title") or "Genie query", "sql": q.get("query"),
                               "description": q.get("description")}
        attachment_id = attachment.get("attachment_id")
        if not attachment_id:
            return out
        try:
            result = self._genie().get_message_attachment_query_result(
                space_id=self.space_id, conversation_id=message["conversation_id"],
                message_id=message["message_id"], attachment_id=attachment_id).as_dict()
        except Exception as exc:  # noqa: BLE001 - the answer is still useful without the rows
            log.warning("Genie query result unavailable: %s", exc)
            out["error"] = "The query result is not available (it may have expired). Ask again to rerun it."
            return out
        out.update(statement_rows(result.get("statement_response") or {}))
        return out


def statement_rows(statement: dict, max_rows: int = MAX_ROWS) -> dict:
    """Statement Execution API response (inline JSON) -> {columns, rows, row_count, truncated}."""
    manifest = statement.get("manifest") or {}
    cols = (manifest.get("schema") or {}).get("columns") or []
    names = [c.get("name") for c in cols]
    numeric = [str(c.get("type_name", "")).upper() in _NUMERIC for c in cols]
    data = (statement.get("result") or {}).get("data_array") or []
    rows = [{n: _number(v) if is_num else v for n, is_num, v in zip(names, numeric, row)} for row in data[:max_rows]]
    total = manifest.get("total_row_count")
    total = int(total) if total is not None else len(data)
    return {"columns": names, "rows": rows, "row_count": total,
            "truncated": bool(manifest.get("truncated")) or total > len(rows)}


def _number(value: Any) -> Any:
    if value is None:
        return None
    try:
        n = float(value)
    except (TypeError, ValueError):
        return value
    return int(n) if n.is_integer() and "." not in str(value) else n
