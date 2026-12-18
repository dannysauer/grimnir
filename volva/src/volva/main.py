"""
main.py — Völva CSI inference service (FastAPI).

Starts these background tasks in the lifespan:

  1. ``model_loader.refresh_loop`` — polls Freki ``/api/models/active`` every
     ``MODEL_REFRESH_S`` seconds and hot-swaps the in-memory classifier when
     the active model id changes. Refuses models whose
     ``feature_config.version`` mismatches this build's FEATURE_VERSION.
  2. ``predict.stream_loop`` — subscribes to Freki ``/api/csi-stream``, windows
     per-receiver CSI, and runs the classifier on each full window.
  3. ``predict.publish_loop`` — turns the receivers' votes into an occupied,
     empty, or unknown state and publishes it via
     ``PUT /api/predictions/current`` when it changes and every
     ``PUBLISH_INTERVAL_S`` seconds.

The service itself exposes only ``/health`` and ``/metrics`` — Völva writes to
Freki rather than serving a public prediction API. Home Assistant polls
Freki's ``GET /api/predictions/current`` directly.

Label carve-out (plan A2): the v1 training target is the ``label`` column
(room name). A predicted room is reported as ``human_count=1`` with all
other known rooms at 0. Pets are currently included in ``labels.occupants``
— see issue #14.

Environment variables:
  FREKI_URL         base URL for Freki (default http://freki:8000)
  HOST              bind address (default 0.0.0.0)
  PORT              bind port (default 8002)
  WINDOW_SIZE       rows per prediction window (default 50)
  MODEL_REFRESH_S   active-model poll interval (default 30)
  PUBLISH_INTERVAL_S  republish an unchanged prediction this often (default 15)
  PREDICTION_TTL_S    seconds a published prediction stays current (default 60);
                      at least twice PUBLISH_INTERVAL_S, at most 3600
  VOTE_MAX_AGE_S      a receiver's vote stops counting after this (default 30)
  MIN_CONFIDENCE      below this class probability a window names no room
                      (default 0, which turns the check off)
  ML_CONTROL_SHARED_SECRET  sent to Freki as X-Grimnir-ML-Control-Secret,
                      which the prediction publish needs when Freki has it set
  LOG_LEVEL         debug | info | warning | error (default info)
"""

from __future__ import annotations

import asyncio
import logging
import math
import os
from contextlib import asynccontextmanager

import httpx
import structlog
import uvicorn
from csi_models.client_header import CLIENT_HEADER
from fastapi import FastAPI
from fastapi.responses import JSONResponse
from prometheus_fastapi_instrumentator import Instrumentator

from .metrics import active_model_age_seconds, active_model_id
from .model_loader import ModelHolder, refresh_loop
from .predict import LiveState, publish_loop, stream_loop

FREKI_URL = os.environ.get("FREKI_URL", "http://freki:8000")
HOST = os.environ.get("HOST", "0.0.0.0")
PORT = int(os.environ.get("PORT", "8002"))
WINDOW_SIZE = int(os.environ.get("WINDOW_SIZE", "50"))
MODEL_REFRESH_S = float(os.environ.get("MODEL_REFRESH_S", "30"))
PUBLISH_INTERVAL_S = float(os.environ.get("PUBLISH_INTERVAL_S", "15"))
PREDICTION_TTL_S = int(os.environ.get("PREDICTION_TTL_S", "60"))
VOTE_MAX_AGE_S = float(os.environ.get("VOTE_MAX_AGE_S", "30"))
MIN_CONFIDENCE = float(os.environ.get("MIN_CONFIDENCE", "0"))
ML_CONTROL_SHARED_SECRET = os.environ.get("ML_CONTROL_SHARED_SECRET", "")
ML_CONTROL_SECRET_HEADER = "X-Grimnir-ML-Control-Secret"  # pragma: allowlist secret

# Freki refuses a longer TTL; keep in step with freki.routers.predictions.
MAX_PREDICTION_TTL_S = 3600

for _name, _value in (
    ("PUBLISH_INTERVAL_S", PUBLISH_INTERVAL_S),
    ("VOTE_MAX_AGE_S", VOTE_MAX_AGE_S),
    ("MIN_CONFIDENCE", MIN_CONFIDENCE),
):
    if not math.isfinite(_value):
        raise ValueError(f"{_name} must be a finite number")
if PUBLISH_INTERVAL_S <= 0 or not 2 * PUBLISH_INTERVAL_S <= PREDICTION_TTL_S:
    raise ValueError(
        "PREDICTION_TTL_S must be at least twice PUBLISH_INTERVAL_S, and both above 0, "
        "or a healthy prediction could go stale between publishes"
    )
if PREDICTION_TTL_S > MAX_PREDICTION_TTL_S:
    raise ValueError(f"PREDICTION_TTL_S must be at most {MAX_PREDICTION_TTL_S}")
if VOTE_MAX_AGE_S <= 0:
    raise ValueError("VOTE_MAX_AGE_S must be above 0")
if not 0 <= MIN_CONFIDENCE <= 1:
    raise ValueError("MIN_CONFIDENCE must be between 0 and 1")
LOG_LEVEL = os.environ.get("LOG_LEVEL", "info").upper()

_log_level_int = getattr(logging, LOG_LEVEL, logging.INFO)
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


async def _update_model_gauges(holder: ModelHolder, stop: asyncio.Event) -> None:
    """Keep the active-model gauges fresh so Prometheus sees current age."""
    while not stop.is_set():
        model = holder.current
        active_model_id.set(model.id if model else 0)
        active_model_age_seconds.set(holder.age_seconds())
        try:
            await asyncio.wait_for(stop.wait(), timeout=5.0)
            return
        except TimeoutError:
            continue


def make_freki_client(base_url: str, ml_control_secret: str = "") -> httpx.AsyncClient:
    """Build the HTTP client Völva uses for every call to Freki.

    It names Völva in the ``X-Grimnir-Client`` header, which Freki requires on
    the prediction publish, and sends ``ml_control_secret``, when set, as the
    ``X-Grimnir-ML-Control-Secret`` header, which the publish also needs when
    Freki has the secret.
    """
    headers = {CLIENT_HEADER: "volva"}
    if ml_control_secret:
        headers[ML_CONTROL_SECRET_HEADER] = ml_control_secret
    return httpx.AsyncClient(
        base_url=base_url,
        timeout=httpx.Timeout(10.0),
        headers=headers,
    )


@asynccontextmanager
async def lifespan(app: FastAPI):
    log.info(
        "volva.starting",
        freki=FREKI_URL,
        window_size=WINDOW_SIZE,
        publish_interval_s=PUBLISH_INTERVAL_S,
        prediction_ttl_s=PREDICTION_TTL_S,
        vote_max_age_s=VOTE_MAX_AGE_S,
        min_confidence=MIN_CONFIDENCE,
        ml_control_secret=bool(ML_CONTROL_SHARED_SECRET),
    )

    holder = ModelHolder()
    app.state.model_holder = holder
    live = LiveState()
    stop_event = asyncio.Event()
    app.state.stop_event = stop_event
    app.state.degraded = False

    # Finite timeouts for the request/response calls (active-model poll, model
    # download, prediction publish) so a hung connection can't wedge a loop.
    # The SSE consumer needs an unbounded read, so predict.stream_loop passes
    # its own read=None timeout on the /api/csi-stream request.
    app.state.http = make_freki_client(FREKI_URL, ML_CONTROL_SHARED_SECRET)

    def _mark_degraded(task: asyncio.Task) -> None:
        # A lifespan task should only finish when stop_event is set. If one
        # exits early — returning or raising past its own guards — inference
        # or model refresh has silently stopped, so /health must stop saying ok.
        if stop_event.is_set():
            return
        app.state.degraded = True
        try:
            exc = task.exception()
        except asyncio.CancelledError:
            exc = None
        log.error("volva.task_exited_early", task=task.get_name(), error=str(exc) if exc else None)

    tasks = [
        asyncio.create_task(
            refresh_loop(app.state.http, holder, MODEL_REFRESH_S, stop_event),
            name="refresh_loop",
        ),
        asyncio.create_task(
            stream_loop(
                app.state.http,
                holder,
                live,
                stop_event,
                window_size=WINDOW_SIZE,
                min_confidence=MIN_CONFIDENCE,
            ),
            name="stream_loop",
        ),
        asyncio.create_task(
            publish_loop(
                app.state.http,
                holder,
                live,
                stop_event,
                publish_interval_s=PUBLISH_INTERVAL_S,
                ttl_s=PREDICTION_TTL_S,
                vote_max_age_s=VOTE_MAX_AGE_S,
            ),
            name="publish_loop",
        ),
        asyncio.create_task(
            _update_model_gauges(holder, stop_event),
            name="update_model_gauges",
        ),
    ]
    for t in tasks:
        t.add_done_callback(_mark_degraded)
    app.state.tasks = tasks
    log.info("volva.ready")

    try:
        yield
    finally:
        log.info("volva.stopping")
        stop_event.set()
        for t in tasks:
            t.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        await app.state.http.aclose()
        log.info("volva.stopped")


app = FastAPI(title="Völva CSI Inference", version="0.1.0", lifespan=lifespan)

Instrumentator(
    should_group_status_codes=True,
    should_ignore_untemplated=True,
    excluded_handlers=["/health", "/metrics"],
).instrument(app).expose(app, endpoint="/metrics", include_in_schema=False)


_HEALTH_SCHEMA = {
    "type": "object",
    "properties": {
        "status": {"type": "string", "enum": ["ok", "degraded"]},
        "model_id": {"type": ["integer", "null"]},
        "model_age_seconds": {"type": "number"},
    },
}


@app.get(
    "/health",
    responses={
        200: {
            "description": "Service healthy; background loops running.",
            "content": {"application/json": {"schema": _HEALTH_SCHEMA}},
        },
        503: {
            "description": "A background loop (model refresh, inference, or publishing) has stopped.",
            "content": {"application/json": {"schema": _HEALTH_SCHEMA}},
        },
    },
)
async def health() -> JSONResponse:
    holder: ModelHolder = app.state.model_holder
    model = holder.current
    degraded = getattr(app.state, "degraded", False)
    body = {
        "status": "degraded" if degraded else "ok",
        "model_id": model.id if model else None,
        "model_age_seconds": holder.age_seconds(),
    }
    # 503 when a background loop has died so orchestrators and probes see the
    # failure instead of a process that is up but no longer predicting.
    return JSONResponse(body, status_code=503 if degraded else 200)


def run() -> None:
    uvicorn.run(
        "volva.main:app",
        host=HOST,
        port=PORT,
        log_level=LOG_LEVEL.lower(),
        log_config=None,  # preserve our structlog stdlib bridge; uvicorn default overrides it
        access_log=False,
        reload=False,
    )


if __name__ == "__main__":
    run()
