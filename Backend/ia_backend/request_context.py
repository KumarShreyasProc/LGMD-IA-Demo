"""The current request's ID, readable anywhere in the request (logs, error responses)."""
from __future__ import annotations

import contextvars
import re
import uuid
from concurrent.futures import Executor, Future
from typing import Any, Callable

request_id: contextvars.ContextVar[str | None] = contextvars.ContextVar("request_id", default=None)

# An incoming X-Request-ID is reused only if it is short and plain (it is written to the logs).
_SAFE_ID = re.compile(r"^[A-Za-z0-9._-]{1,64}$")


def new_request_id(incoming: str | None = None) -> str:
    return incoming if incoming and _SAFE_ID.match(incoming) else uuid.uuid4().hex


def submit(pool: Executor, fn: Callable[..., Any], *args: Any) -> Future:
    """pool.submit that keeps the request ID (worker threads don't inherit context variables)."""
    return pool.submit(contextvars.copy_context().run, fn, *args)
