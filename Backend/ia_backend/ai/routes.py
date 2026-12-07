"""REST routes for the AI drawer. There is deliberately no SQL endpoint: Claude's SQL runs only
inside the backend tool loop (claude_service), never on a request from the browser."""
from __future__ import annotations

from dataclasses import dataclass
from typing import Literal

from fastapi import APIRouter, HTTPException, Path, Request
from pydantic import BaseModel, Field

from .claude_service import ClaudeService
from .dashboard_context import DashboardContext
from .genie_service import GenieService
from .jobs import JobStore

router = APIRouter(prefix="/api/ai", tags=["AI assistants"])

WAIT_SECONDS = 15  # per request, under the Databricks Apps proxy timeout; the browser polls after that
_ID = r"^[A-Za-z0-9_-]{1,100}$"


@dataclass
class AIServices:
    genie: GenieService
    claude: ClaudeService
    jobs: JobStore


def _ai(request: Request) -> AIServices:
    return request.app.state.ai


def _user(request: Request) -> str:
    """Databricks Apps signs users in and forwards who they are; locally there is no header."""
    return request.headers.get("x-forwarded-email") or request.headers.get("x-forwarded-user") or "local"


class GenieChat(BaseModel):
    question: str = Field(min_length=1, max_length=4000)
    conversation_id: str | None = Field(None, pattern=_ID)


class HistoryTurn(BaseModel):
    role: Literal["user", "assistant"]
    content: str = Field(max_length=20_000)


class ClaudeChat(BaseModel):
    question: str = Field(min_length=1, max_length=4000)
    history: list[HistoryTurn] = Field(default_factory=list, max_length=60)
    context: DashboardContext = Field(default_factory=DashboardContext)


@router.get("/health")
def health(request: Request):
    """Which assistants are configured (no IDs or secrets are returned)."""
    ai = _ai(request)
    return {"genie": {"configured": ai.genie.configured}, "claude": {"configured": ai.claude.configured}}


@router.post("/genie/chat")
def genie_chat(body: GenieChat, request: Request):
    return _ai(request).genie.ask(body.question.strip(), body.conversation_id)


@router.get("/genie/conversations/{conversation_id}/messages/{message_id}")
def genie_message(request: Request, conversation_id: str = Path(pattern=_ID), message_id: str = Path(pattern=_ID)):
    return _ai(request).genie.poll(conversation_id, message_id)


@router.post("/claude/chat")
def claude_chat(body: ClaudeChat, request: Request):
    ai = _ai(request)
    history = [t.model_dump() for t in body.history]
    try:
        job_id = ai.jobs.submit(_user(request), lambda: ai.claude.answer(body.question.strip(), history, body.context))
    except RuntimeError as exc:
        raise HTTPException(status_code=503, detail=str(exc)) from exc
    return _job(ai, job_id, request)


@router.get("/claude/jobs/{job_id}")
def claude_job(request: Request, job_id: str = Path(pattern=_ID)):
    return _job(_ai(request), job_id, request)


def _job(ai: AIServices, job_id: str, request: Request) -> dict:
    try:
        done, result = ai.jobs.wait(job_id, _user(request), WAIT_SECONDS)
    except KeyError:
        raise HTTPException(status_code=404, detail="This answer is no longer available "
                                                    "(the app may have restarted). Please ask again.") from None
    return result if done else {"status": "running", "job_id": job_id}
