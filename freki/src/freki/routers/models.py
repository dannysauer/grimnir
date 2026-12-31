"""
routers/models.py

GET  /api/models                 list trained models (no bytes)
GET  /api/models/active          return currently-active model metadata, or 404
GET  /api/models/{id}/data       stream the raw model_data bytes
POST /api/models                 upload a trained model (multipart/form-data).
                                When MODEL_UPLOAD_SHARED_SECRET is set,
                                requires X-Grimnir-Model-Upload-Secret. An
                                upload for a training job also completes the
                                job, under its claim, in one transaction.
                                Refuses a model over MAX_MODEL_BYTES.
POST /api/models/{id}/activate   make this the only active model
"""

from __future__ import annotations

import asyncio
import json
import os
from collections.abc import Callable, Coroutine
from datetime import datetime
from typing import Annotated, Any

from csi_models import TrainedModel, TrainingJob
from csi_models.features import FeatureConfig
from csi_models.fields import STORABLE, JsonObject, RowId, StorableText
from csi_models.model_limits import MAX_MODEL_BYTES
from fastapi import APIRouter, Depends, File, Form, Header, HTTPException, Request, UploadFile
from fastapi.responses import Response
from fastapi.routing import APIRoute
from pydantic import BaseModel, TypeAdapter, ValidationError
from sqlalchemy import Select, func, select, text, update
from sqlalchemy.exc import DBAPIError

from ..db import SessionDep
from ..errors import describe
from ..ml_auth import ML_CONTROL_SECRET_HEADER, require_ml_control_secret, secrets_match

router = APIRouter()

MODEL_UPLOAD_SHARED_SECRET = os.environ.get("MODEL_UPLOAD_SHARED_SECRET", "")
MODEL_UPLOAD_SECRET_HEADER = "X-Grimnir-Model-Upload-Secret"  # pragma: allowlist secret

# Advisory lock key that serializes model activation ("GRMMODEL" in ASCII).
MODEL_ACTIVATION_LOCK_ID = 0x47524D4D4F44454C
# Bounds on how long an activation waits, so a stuck lock can't pin
# connections from Freki's pool.
ACTIVATION_LOCK_TIMEOUT = "5s"
ACTIVATION_STATEMENT_TIMEOUT = "10s"

_json_object = TypeAdapter(JsonObject)

# Form fields allowed beside the model. Starlette holds each in memory and
# refuses one over 1 MiB.
MAX_UPLOAD_FIELDS = 8
MAX_UPLOAD_BODY_BYTES = MAX_MODEL_BYTES + MAX_UPLOAD_FIELDS * 2**20
# Many times what a feature config needs; checking a huge one is slow.
MAX_FEATURE_CONFIG_LENGTH = 4096
MODEL_TOO_LARGE = f"model_data must be at most {MAX_MODEL_BYTES // 2**20} MiB"

# Storing a model holds about three copies of it in memory, so uploads take
# turns. The wait ends before Nornir's 30-second request timeout does.
_upload_turn = asyncio.Semaphore(1)
UPLOAD_TURN_TIMEOUT_S = 15.0


# ── Pydantic schemas ──────────────────────────────────────────────────────────


class ModelOut(BaseModel):
    """Model metadata without the blob — used in list + detail responses."""

    id: int
    name: str
    training_job_id: int | None
    is_active: bool
    metrics: dict
    feature_config: dict
    size_bytes: int
    created_at: datetime

    model_config = {"from_attributes": True}


def _model_metadata() -> Select[Any]:
    """Select every ``ModelOut`` field without loading the model bytes."""
    return select(
        TrainedModel.id,
        TrainedModel.name,
        TrainedModel.training_job_id,
        TrainedModel.is_active,
        TrainedModel.metrics,
        TrainedModel.feature_config,
        func.octet_length(TrainedModel.model_data).label("size_bytes"),
        TrainedModel.created_at,
    )


def require_model_upload_secret(
    provided_secret: Annotated[
        str | None,
        Header(alias=MODEL_UPLOAD_SECRET_HEADER),
    ] = None,
) -> None:
    """Guard model uploads when a shared secret is configured."""
    if not MODEL_UPLOAD_SHARED_SECRET:
        return
    if not secrets_match(provided_secret, MODEL_UPLOAD_SHARED_SECRET):
        raise HTTPException(
            status_code=401,
            detail=f"{MODEL_UPLOAD_SECRET_HEADER} required",
        )


class _ModelUploadRoute(APIRoute):
    """Check a model upload before reading its body, then store one at a time.

    FastAPI reads the whole form, spooling files to disk, before it resolves
    any dependency, so checks made there come too late to save disk or
    memory. The turn covers storing the model, not reading the request or
    sending the response, so a slow client can't hold it.
    """

    def get_route_handler(self) -> Callable[[Request], Coroutine[Any, Any, Response]]:
        """Wrap FastAPI's handler with the checks."""
        handle = super().get_route_handler()

        async def checked(request: Request) -> Response:
            require_model_upload_secret(request.headers.get(MODEL_UPLOAD_SECRET_HEADER))
            _check_upload_headers(request)
            # FastAPI reuses this parsed form, so its own looser limits
            # don't apply.
            async with request.form(max_files=1, max_fields=MAX_UPLOAD_FIELDS):
                try:
                    async with asyncio.timeout(UPLOAD_TURN_TIMEOUT_S):
                        await _upload_turn.acquire()
                except TimeoutError:
                    raise HTTPException(
                        status_code=503,
                        detail="Other model uploads are in progress; try again",
                        headers={"Retry-After": "10"},
                    ) from None
                try:
                    if await request.is_disconnected():
                        raise HTTPException(status_code=400, detail="Client disconnected")
                    return await handle(request)
                finally:
                    _upload_turn.release()

        return checked


def _check_upload_headers(request: Request) -> None:
    """Refuse a body that is too large, of unknown length, or not multipart.

    The server stops reading at the declared length, so it can be trusted.
    Starlette holds any other kind of form in memory, whatever its size.
    """
    content_type = request.headers.get("content-type", "").partition(";")[0].strip().lower()
    if content_type != "multipart/form-data":
        raise HTTPException(status_code=415, detail="Content-Type must be multipart/form-data")
    length = request.headers.get("content-length", "")
    if "transfer-encoding" in request.headers or not length.isdecimal():
        raise HTTPException(status_code=411, detail="Content-Length required")
    if int(length) > MAX_UPLOAD_BODY_BYTES:
        raise HTTPException(status_code=413, detail=MODEL_TOO_LARGE)


# ── Endpoints ─────────────────────────────────────────────────────────────────


@router.get("", response_model=list[ModelOut])
async def list_models(session: SessionDep, limit: int = 50):
    limit = max(1, min(limit, 500))
    stmt = _model_metadata().order_by(TrainedModel.created_at.desc()).limit(limit)
    result = await session.execute(stmt)
    return [ModelOut.model_validate(row._mapping) for row in result.all()]


@router.get("/active", response_model=ModelOut)
async def active_model(session: SessionDep):
    stmt = _model_metadata().where(TrainedModel.is_active.is_(True))
    result = await session.execute(stmt)
    row = result.first()
    if row is None:
        raise HTTPException(status_code=404, detail="No active model")
    return ModelOut.model_validate(row._mapping)


@router.get("/{model_id}/data")
async def model_data(model_id: RowId, session: SessionDep):
    result = await session.execute(
        select(TrainedModel.model_data).where(TrainedModel.id == model_id)
    )
    data = result.scalar_one_or_none()
    if data is None:
        raise HTTPException(status_code=404, detail="Model not found")
    return Response(content=bytes(data), media_type="application/octet-stream")


async def upload_model(
    session: SessionDep,
    name: Annotated[str, Form(min_length=1, max_length=255), STORABLE],
    _: None = Depends(require_model_upload_secret),
    metrics: str = Form(...),
    feature_config: str = Form(..., max_length=MAX_FEATURE_CONFIG_LENGTH),
    training_job_id: RowId | None = Form(None),
    daemon_id: RowId | None = Form(None),
    claim_token: StorableText | None = Form(None, min_length=16, max_length=255),
    ml_control_secret: Annotated[str | None, Header(alias=ML_CONTROL_SECRET_HEADER)] = None,
    model_data: UploadFile = File(...),
):
    """Store a trained model.

    A model for a training job is accepted only from the daemon that holds
    the job's claim, while the job is running. The job is marked complete in
    the same transaction, so a cancelled or reaped job never gets a model
    (#106).
    """
    if training_job_id is None:
        if daemon_id is not None or claim_token is not None:
            raise HTTPException(
                status_code=422,
                detail="daemon_id and claim_token are only for a training job's model",
            )
    else:
        if daemon_id is None or claim_token is None:
            raise HTTPException(
                status_code=422,
                detail="a training job's model needs daemon_id and claim_token",
            )
        # Completing a job is a control call, so it needs that secret too.
        require_ml_control_secret(ml_control_secret)

    try:
        metrics_obj = _json_object.validate_python(json.loads(metrics))
        feature_config_obj = _json_object.validate_python(json.loads(feature_config))
    except ValidationError as exc:
        raise HTTPException(
            status_code=422, detail=f"metrics and feature_config: {exc.errors()[0]['msg']}"
        ) from None
    except (ValueError, RecursionError) as exc:
        raise HTTPException(status_code=422, detail=f"Invalid JSON: {exc}") from exc

    try:
        # Store the parsed form, so every stored config loads in Völva.
        feature_config_obj = FeatureConfig.model_validate(feature_config_obj).model_dump(
            mode="json"
        )
    except ValidationError as exc:
        problems = "; ".join(
            ".".join(["feature_config", *map(str, e["loc"])]) + f": {e['msg']}"
            for e in describe(exc.errors())
        )
        raise HTTPException(status_code=422, detail=problems) from None

    if (model_data.size or 0) > MAX_MODEL_BYTES:
        raise HTTPException(status_code=413, detail=MODEL_TOO_LARGE)
    raw = await model_data.read()
    if not raw:
        raise HTTPException(status_code=422, detail="model_data must not be empty")

    if training_job_id is not None:
        # The row lock taken here makes a concurrent cancel or reap wait for
        # this commit, and then find the job no longer running.
        completed = await session.execute(
            update(TrainingJob)
            .where(
                TrainingJob.id == training_job_id,
                TrainingJob.status == "running",
                TrainingJob.daemon_id == daemon_id,
                TrainingJob.claim_token == claim_token,
            )
            .values(status="complete", completed_at=func.now(), claim_token=None)
            .returning(TrainingJob.id)
        )
        if completed.scalar_one_or_none() is None:
            await session.rollback()
            raise HTTPException(status_code=409, detail="Job is not running for this daemon")

    model = TrainedModel(
        name=name,
        training_job_id=training_job_id,
        metrics=metrics_obj,
        feature_config=feature_config_obj,
        model_data=raw,
    )
    session.add(model)
    await session.commit()
    result = await session.execute(_model_metadata().where(TrainedModel.id == model.id))
    return ModelOut.model_validate(result.one()._mapping)


router.add_api_route(
    "",
    upload_model,
    methods=["POST"],
    response_model=ModelOut,
    status_code=201,
    route_class_override=_ModelUploadRoute,
)


@router.post("/{model_id}/activate", response_model=ModelOut)
async def activate_model(model_id: RowId, session: SessionDep):
    """Make one model active and every other model inactive.

    The partial unique index ``trained_models_one_active`` is checked row by
    row, so the old model has to be cleared before the new one is set. A
    transaction-scoped advisory lock serializes concurrent activations.

    This relies on READ COMMITTED, which the transaction sets explicitly:
    each statement after the lock wait takes a fresh snapshot, so the clearing
    UPDATE sees the row the previous lock holder made active. Under
    REPEATABLE READ the snapshot would predate the wait and miss it.
    """
    try:
        await session.execute(text("SET TRANSACTION ISOLATION LEVEL READ COMMITTED"))
        await session.execute(text(f"SET LOCAL lock_timeout = '{ACTIVATION_LOCK_TIMEOUT}'"))
        await session.execute(
            text(f"SET LOCAL statement_timeout = '{ACTIVATION_STATEMENT_TIMEOUT}'")
        )
        await session.execute(select(func.pg_advisory_xact_lock(MODEL_ACTIVATION_LOCK_ID)))
        target = await session.scalar(select(TrainedModel.id).where(TrainedModel.id == model_id))
        if target is None:
            await session.rollback()
            raise HTTPException(status_code=404, detail="Model not found")

        await session.execute(
            update(TrainedModel)
            .where(TrainedModel.is_active.is_(True), TrainedModel.id != model_id)
            .values(is_active=False)
        )
        await session.execute(
            update(TrainedModel).where(TrainedModel.id == model_id).values(is_active=True)
        )
        await session.commit()
    except DBAPIError:
        # A lock or statement timeout: nothing changed, and the caller can retry.
        await session.rollback()
        raise HTTPException(
            status_code=503, detail="Model activation timed out; try again"
        ) from None

    stmt = _model_metadata().where(TrainedModel.id == model_id)
    row = (await session.execute(stmt)).one()
    return ModelOut.model_validate(row._mapping)
