"""
main.py — CSI Backend (FastAPI)

Startup sequence:
  1. Run bundled SQL bootstrap migrations (idempotent)
  2. Initialise SQLAlchemy async engine
  3. Start background tasks (orphan reaper)
  4. Serve FastAPI via uvicorn

Environment variables:
  DATABASE_URL               postgresql+asyncpg://user@host:5432/csi
  HOST                       bind address (default 0.0.0.0)
  PORT                       bind port (default 8000)
  LOG_LEVEL                  debug | info | warning | error (default info)
  MODEL_UPLOAD_SHARED_SECRET optional shared secret required for POST /api/models
  ML_CONTROL_SHARED_SECRET   optional shared secret required for daemon/job ML writes
                             and the prediction publish
  ORPHAN_CHECK_INTERVAL_S    reaper poll interval (default 60)
  ORPHAN_TIMEOUT_S           training job heartbeat timeout (default 300)
  MAX_JOB_ATTEMPTS           runs a stalling job gets before the reaper gives
                             up on it (default 3, clamped to 1-100; must be
                             an integer)
  CSI_STREAM_INTERVAL_MS     /api/csi-stream poll interval (default 200)
  CSI_STREAM_MAX_BATCH       /api/csi-stream max rows per tick (default 200)
  ALLOWED_HOSTS              comma-separated host names to answer to, besides
                             IP addresses and localhost; * turns the check off
  FRAME_ANCESTORS            space-separated sites allowed to frame Freki
"""

from __future__ import annotations

import asyncio
import logging
import os
import pathlib
from contextlib import asynccontextmanager

import structlog
import uvicorn
from csi_models import get_engine, init_engine, run_migrations
from fastapi import FastAPI
from fastapi.staticfiles import StaticFiles
from prometheus_fastapi_instrumentator import Instrumentator

from .body_limit import BodyLimitMiddleware
from .client_guard import ClientHeaderMiddleware, declare_client_header_in_openapi
from .errors import ErrorBody, install_error_handlers
from .frame_guard import FrameGuardMiddleware, validate_frame_ancestors
from .host_guard import HostGuardMiddleware, parse_allowed_hosts
from .orphan_reaper import reaper_loop
from .routers import (
    csi_stream,
    history,
    labels,
    models,
    predictions,
    rooms,
    stream,
    training_daemons,
    training_data,
    training_jobs,
)

DATABASE_URL = os.environ["DATABASE_URL"]
HOST = os.environ.get("HOST", "0.0.0.0")
PORT = int(os.environ.get("PORT", "8000"))
LOG_LEVEL = os.environ.get("LOG_LEVEL", "info")
FRONTEND_DIR = os.environ.get("FRONTEND_DIR", "/app/frontend")
# Sites allowed to show Freki in a frame; empty means none. Checked here so a
# bad value stops the process: uvicorn would otherwise log the error at startup
# and serve 500s.
FRAME_ANCESTORS = validate_frame_ancestors(os.environ.get("FRAME_ANCESTORS", ""))
# Host names Freki answers to, besides IP addresses and localhost. Checked here
# for the same reason as FRAME_ANCESTORS.
ALLOWED_HOSTS = parse_allowed_hosts(os.environ.get("ALLOWED_HOSTS", ""))

_log_level_int = getattr(logging, LOG_LEVEL.upper(), logging.INFO)
_shared_processors = [
    structlog.contextvars.merge_contextvars,
    structlog.stdlib.add_log_level,
    structlog.stdlib.add_logger_name,
    structlog.processors.StackInfoRenderer(),
    structlog.processors.TimeStamper(fmt="iso"),
    structlog.processors.ExceptionRenderer(),
]
structlog.configure(
    processors=[
        *_shared_processors,
        structlog.stdlib.ProcessorFormatter.wrap_for_formatter,
    ],
    logger_factory=structlog.stdlib.LoggerFactory(),
    wrapper_class=structlog.make_filtering_bound_logger(_log_level_int),
    context_class=dict,
    cache_logger_on_first_use=True,
)
_handler = logging.StreamHandler()
_handler.setFormatter(
    structlog.stdlib.ProcessorFormatter(
        processor=structlog.processors.JSONRenderer(),
        foreign_pre_chain=_shared_processors,
    )
)
logging.root.handlers = [_handler]
logging.root.setLevel(_log_level_int)
log = structlog.get_logger(__name__)


@asynccontextmanager
async def lifespan(app: FastAPI):
    log.info("backend.starting")
    log.info("migrations.running")
    run_migrations(DATABASE_URL)
    log.info("migrations.done")
    init_engine(DATABASE_URL)
    log.info("db.engine_initialised")

    app.state.orphan_reaper_task = asyncio.create_task(reaper_loop())

    yield

    app.state.orphan_reaper_task.cancel()
    try:
        await app.state.orphan_reaper_task
    except asyncio.CancelledError:
        pass

    engine = get_engine()
    await engine.dispose()
    log.info("backend.stopped")


app = FastAPI(
    title="CSI Localization API",
    version="0.1.0",
    lifespan=lifespan,
    responses={"default": {"model": ErrorBody, "description": "Any error"}},
    # Keep the client header entered through /docs' Authorize button across reloads.
    swagger_ui_parameters={"persistAuthorization": True},
)
install_error_handlers(app)
app.add_middleware(BodyLimitMiddleware)
app.add_middleware(ClientHeaderMiddleware)
# Each middleware added wraps the ones before it. The host guard runs before
# the client guard, and the frame guard wraps both so their errors get its
# headers too.
app.add_middleware(HostGuardMiddleware, allowed_hosts=ALLOWED_HOSTS)
app.add_middleware(FrameGuardMiddleware, frame_ancestors=FRAME_ANCESTORS)
declare_client_header_in_openapi(app)


app.include_router(stream.router, prefix="/api")
app.include_router(csi_stream.router, prefix="/api/csi-stream")
app.include_router(history.router, prefix="/api/history")
app.include_router(labels.router, prefix="/api/labels")
app.include_router(rooms.router, prefix="/api/rooms")
app.include_router(training_daemons.router, prefix="/api/training-daemons")
app.include_router(training_jobs.router, prefix="/api/training-jobs")
app.include_router(training_data.router, prefix="/api/training-data")
app.include_router(models.router, prefix="/api/models")
app.include_router(predictions.router, prefix="/api/predictions")

# Instrument all HTTP endpoints and expose /metrics.
# Health and metrics endpoints are excluded from request duration tracking.
Instrumentator(
    should_group_status_codes=True,
    should_ignore_untemplated=True,
    excluded_handlers=["/health", "/metrics"],
).instrument(app).expose(app, endpoint="/metrics", include_in_schema=False)


@app.get("/health")
async def health():
    return {"status": "ok"}


class _Frontend(StaticFiles):
    """The dashboard's files. A path no file could have is not found, not an error."""

    def lookup_path(self, path: str) -> tuple[str, os.stat_result | None]:
        """Find a file, treating a null character as a miss."""
        return ("", None) if "\x00" in path else super().lookup_path(path)


_frontend = pathlib.Path(FRONTEND_DIR)
if _frontend.exists():
    app.mount("/", _Frontend(directory=str(_frontend), html=True), name="frontend")


def run() -> None:
    uvicorn.run(
        "freki.main:app",
        host=HOST,
        port=PORT,
        log_level=LOG_LEVEL.lower(),
        log_config=None,  # preserve our structlog stdlib bridge; uvicorn default overrides it
        access_log=False,  # request metrics are handled by Prometheus instrumentator
        reload=False,
    )


if __name__ == "__main__":
    run()
