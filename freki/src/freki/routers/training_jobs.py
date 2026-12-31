"""
routers/training_jobs.py

POST   /api/training-jobs                enqueue a new training job
GET    /api/training-jobs                list jobs (optional status filter)
POST   /api/training-jobs/{id}/claim     daemon claims a queued job
POST   /api/training-jobs/{id}/heartbeat daemon reports progress (orphan-reaper signal)
POST   /api/training-jobs/{id}/complete  job finished successfully
POST   /api/training-jobs/{id}/fail      job errored
POST   /api/training-jobs/{id}/cancel    cancel queued/running job

Lifecycle: queued → running → complete / failed / cancelled.

The claim endpoint uses a conditional UPDATE … WHERE status='queued' RETURNING
so two daemons racing on the same job cannot both succeed (see review B6).
"""

from __future__ import annotations

import secrets
from datetime import datetime
from typing import Annotated, Literal

from csi_models import Room, TrainingDaemon, TrainingJob
from csi_models.fields import STORABLE, RowId
from csi_models.training_spec import JobSpec
from fastapi import APIRouter, Depends, HTTPException
from pydantic import AfterValidator, BaseModel, ConfigDict, Field
from sqlalchemy import func, select, update

from ..db import SessionDep
from ..errors import ApiError
from ..ml_auth import require_ml_control_secret

router = APIRouter()

MAX_ERROR_LENGTH = 4000

JobStatus = Literal["queued", "running", "failed", "complete", "cancelled"]


# ── Pydantic schemas ──────────────────────────────────────────────────────────


class JobCreate(BaseModel):
    """A new job. ``csi_models.training_spec.JobSpec`` defines the spec."""

    model_config = ConfigDict(extra="forbid")

    spec: JobSpec


class JobOut(BaseModel):
    id: int
    status: JobStatus
    spec: dict
    daemon_id: int | None
    attempt: int
    retry_of: int | None
    created_at: datetime
    claimed_at: datetime | None
    heartbeat_at: datetime | None
    completed_at: datetime | None
    error: str | None

    model_config = {"from_attributes": True}


class ClaimedJobOut(JobOut):
    claim_token: str


class ClaimBody(BaseModel):
    daemon_id: RowId


class JobControlBody(BaseModel):
    daemon_id: RowId
    claim_token: Annotated[str, Field(min_length=16, max_length=255), STORABLE]


def _loggable(error: str) -> str:
    """Make an error message fit to store. Refusing it would lose the report."""
    return error.replace("\x00", "").encode("utf-8", "replace").decode("utf-8")[:MAX_ERROR_LENGTH]


class FailBody(JobControlBody):
    """A failed job's report. A long ``error`` is cut, not refused."""

    error: Annotated[str, AfterValidator(_loggable)]


# ── Endpoints ─────────────────────────────────────────────────────────────────


@router.post("", response_model=JobOut, status_code=201)
async def create_job(body: JobCreate, session: SessionDep):
    # A1: validate every room name exists.
    known = await session.execute(select(Room.name).where(Room.name.in_(body.spec.rooms)))
    known_names = {row[0] for row in known.all()}
    unknown = [r for r in body.spec.rooms if r not in known_names]
    if unknown:
        raise ApiError(422, "unknown_room", f"Unknown room(s): {', '.join(sorted(unknown))}")

    job = TrainingJob(spec=body.spec.model_dump(mode="json"))
    session.add(job)
    await session.commit()
    await session.refresh(job)
    return job


@router.get("", response_model=list[JobOut])
async def list_jobs(session: SessionDep, status: JobStatus | None = None, limit: int = 50):
    limit = max(1, min(limit, 500))
    stmt = select(TrainingJob).order_by(TrainingJob.created_at.desc()).limit(limit)
    if status is not None:
        stmt = stmt.where(TrainingJob.status == status)
    result = await session.execute(stmt)
    return result.scalars().all()


@router.post("/{job_id}/claim", response_model=ClaimedJobOut)
async def claim_job(
    job_id: RowId,
    body: ClaimBody,
    session: SessionDep,
    _: None = Depends(require_ml_control_secret),
):
    daemon_exists = await session.scalar(
        select(TrainingDaemon.id).where(TrainingDaemon.id == body.daemon_id)
    )
    if daemon_exists is None:
        raise HTTPException(status_code=404, detail="Unknown daemon_id")

    claim_token = secrets.token_urlsafe(32)
    # B6: single conditional UPDATE — empty result means someone else won.
    stmt = (
        update(TrainingJob)
        .where(TrainingJob.id == job_id, TrainingJob.status == "queued")
        .values(
            status="running",
            daemon_id=body.daemon_id,
            claim_token=claim_token,
            claimed_at=func.now(),
            heartbeat_at=func.now(),
        )
        .returning(TrainingJob)
    )
    result = await session.execute(stmt)
    job = result.scalar_one_or_none()
    if job is None:
        # Either the job doesn't exist or it's already claimed.
        await session.rollback()
        raise HTTPException(status_code=409, detail="Job not available for claim")
    await session.commit()
    return job


@router.post("/{job_id}/heartbeat", response_model=JobOut)
async def heartbeat_job(
    job_id: RowId,
    body: JobControlBody,
    session: SessionDep,
    _: None = Depends(require_ml_control_secret),
):
    stmt = (
        update(TrainingJob)
        .where(
            TrainingJob.id == job_id,
            TrainingJob.status == "running",
            TrainingJob.daemon_id == body.daemon_id,
            TrainingJob.claim_token == body.claim_token,
        )
        .values(heartbeat_at=func.now())
        .returning(TrainingJob)
    )
    result = await session.execute(stmt)
    job = result.scalar_one_or_none()
    if job is None:
        await session.rollback()
        raise HTTPException(status_code=409, detail="Job is not running for this daemon")
    await session.commit()
    return job


@router.post("/{job_id}/complete", response_model=JobOut)
async def complete_job(
    job_id: RowId,
    body: JobControlBody,
    session: SessionDep,
    _: None = Depends(require_ml_control_secret),
):
    stmt = (
        update(TrainingJob)
        .where(
            TrainingJob.id == job_id,
            TrainingJob.status == "running",
            TrainingJob.daemon_id == body.daemon_id,
            TrainingJob.claim_token == body.claim_token,
        )
        .values(status="complete", completed_at=func.now(), claim_token=None)
        .returning(TrainingJob)
    )
    result = await session.execute(stmt)
    job = result.scalar_one_or_none()
    if job is None:
        await session.rollback()
        raise HTTPException(status_code=409, detail="Job is not running for this daemon")
    await session.commit()
    return job


@router.post("/{job_id}/fail", response_model=JobOut)
async def fail_job(
    job_id: RowId,
    body: FailBody,
    session: SessionDep,
    _: None = Depends(require_ml_control_secret),
):
    stmt = (
        update(TrainingJob)
        .where(
            TrainingJob.id == job_id,
            TrainingJob.status == "running",
            TrainingJob.daemon_id == body.daemon_id,
            TrainingJob.claim_token == body.claim_token,
        )
        .values(
            status="failed",
            completed_at=func.now(),
            error=body.error,
            claim_token=None,
        )
        .returning(TrainingJob)
    )
    result = await session.execute(stmt)
    job = result.scalar_one_or_none()
    if job is None:
        await session.rollback()
        raise HTTPException(status_code=409, detail="Job is not running for this daemon")
    await session.commit()
    return job


@router.post("/{job_id}/cancel", response_model=JobOut)
async def cancel_job(job_id: RowId, session: SessionDep):
    stmt = (
        update(TrainingJob)
        .where(
            TrainingJob.id == job_id,
            TrainingJob.status.in_(["queued", "running"]),
        )
        .values(status="cancelled", completed_at=func.now(), claim_token=None)
        .returning(TrainingJob)
    )
    result = await session.execute(stmt)
    job = result.scalar_one_or_none()
    if job is None:
        await session.rollback()
        raise HTTPException(status_code=409, detail="Job is not queued or running")
    await session.commit()
    return job
