"""Entry point: `uvicorn main:app --reload` locally, or `python main.py` (used by app.yaml)."""
from __future__ import annotations

import asyncio
import json
import logging
import os
import time
from contextlib import asynccontextmanager
from pathlib import Path

from fastapi import FastAPI, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.staticfiles import StaticFiles

from ia_backend.api import register_error_handlers, router, server_error
from ia_backend.config import Settings
from ia_backend.db import DatabricksClient
from ia_backend.preload import warm_cache
from ia_backend.request_context import new_request_id, request_id
from ia_backend.service import InsightAcceleratorService

logging.basicConfig(level=os.getenv("LOG_LEVEL", "INFO"))
log = logging.getLogger(__name__)

# Built React dashboard (`npm run build` in Frontend/). Committed to the repo, so
# a deploy needs no Node build step.
FRONTEND_DIST = Path(__file__).resolve().parent.parent / "Frontend" / "dist"


class _Frontend(StaticFiles):
    """Serves the dashboard. Hashed files under assets/ may be cached; everything
    else (index.html) is revalidated so a redeploy never points at deleted bundles."""

    async def get_response(self, path, scope):
        response = await super().get_response(path, scope)
        if Path(path).parts[:1] != ("assets",):
            response.headers["Cache-Control"] = "no-cache"
        return response


def _mount_frontend(app: FastAPI, dist: Path) -> None:
    if not (dist / "index.html").is_file():
        log.warning("No frontend build at %s; serving the API only.", dist)
        return
    # Mounted last, so /api/*, /docs and /openapi.json are matched first.
    app.mount("/", _Frontend(directory=dist, html=True), name="frontend")


access_log = logging.getLogger("ia_backend.access")


async def _request_log(request: Request, call_next):
    """Request ID (an incoming X-Request-ID is reused) for every log line of the request, one JSON
    access-log line per request, and the ID in the X-Request-ID response header."""
    rid = new_request_id(request.headers.get("x-request-id"))
    token = request_id.set(rid)
    started = time.perf_counter()
    try:
        try:
            response = await call_next(request)
        except Exception:  # noqa: BLE001 - unexpected error: log it all, send a generic message
            log.exception("Unhandled error (request %s)", rid)
            response = server_error(500, "internal_error", "Something went wrong.")
        response.headers["X-Request-ID"] = rid
        access_log.info(json.dumps({
            "request_id": rid, "user": request.headers.get("x-forwarded-email"),
            "method": request.method, "path": request.url.path, "status": response.status_code,
            "duration_ms": round((time.perf_counter() - started) * 1000, 1)}))
        return response
    finally:
        request_id.reset(token)


async def _resolve_source(service: InsightAcceleratorService) -> None:
    """Pick and inspect the source table once, at startup. If the warehouse can't be reached yet,
    the app still starts and resolves the table on the first request instead."""
    try:
        table = await asyncio.to_thread(service.resolve_source)
    except Exception as exc:  # noqa: BLE001 - startup must not fail because the warehouse is down
        log.warning("Could not resolve the source table at startup; retrying on the first request: %s", exc)
        return
    log.info("Source table: %s (typed at source: %s)", table, (service.schema_info or {}).get("typed_at_source"))


def create_app(settings: Settings | None = None, frontend_dist: Path = FRONTEND_DIST) -> FastAPI:
    settings = settings or Settings.from_env()
    client = DatabricksClient(settings)
    service = InsightAcceleratorService(client, settings)

    @asynccontextmanager
    async def lifespan(_: FastAPI):
        await _resolve_source(service)
        # Warm the cache in the background: startup does not wait for it.
        preload = asyncio.create_task(asyncio.to_thread(warm_cache, service))
        yield
        if not preload.done():
            log.info("Shutting down before the cache preload finished.")
        client.close()

    app = FastAPI(title="Welgemda Insights Accelerator API", version="1.0.0", lifespan=lifespan)
    app.state.service = service
    app.add_middleware(CORSMiddleware, allow_origins=settings.cors_origins,
                       allow_methods=["*"], allow_headers=["*"])
    app.include_router(router)
    register_error_handlers(app)
    app.middleware("http")(_request_log)
    _mount_frontend(app, frontend_dist)
    return app


app = create_app()

if __name__ == "__main__":
    import uvicorn

    port = int(os.getenv("DATABRICKS_APP_PORT") or os.getenv("PORT") or 8000)
    uvicorn.run(app, host="0.0.0.0", port=port)
