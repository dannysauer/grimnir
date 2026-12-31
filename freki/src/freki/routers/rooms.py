"""
routers/rooms.py

GET    /api/rooms             list all rooms ordered by floor, name
POST   /api/rooms             create a room
PATCH  /api/rooms/{name}      update name and/or floor
                              (name change cascades to labels via FK; also
                               rewrites csi_samples.label and
                               training_samples.label, which have no FK)
DELETE /api/rooms/{name}      delete a room (409 if labels reference it)
"""

from __future__ import annotations

from datetime import datetime
from typing import Annotated

import structlog
from csi_models import CsiSample, Room
from csi_models.fields import MAX_ROOM_NAME_LENGTH, StorableText
from fastapi import APIRouter, HTTPException
from pydantic import BaseModel, Field, field_validator
from sqlalchemy import select, text, update
from sqlalchemy.exc import DBAPIError, IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from ..backfill import lock_label_changes
from ..db import SessionDep
from ..training_samples_access import is_training_samples_permission_error

router = APIRouter()
log = structlog.get_logger(__name__)


# The range of the SMALLINT column.
Floor = Annotated[int, Field(ge=-(2**15), le=2**15 - 1)]


def _check_room_name(name: str) -> str:
    # A room name is also a prediction key and a training class, which have the
    # same limit, so a room can't be created that couldn't be predicted.
    name = name.strip()
    if not name:
        raise ValueError("name must not be empty")
    if len(name) > MAX_ROOM_NAME_LENGTH:
        raise ValueError(f"name must be at most {MAX_ROOM_NAME_LENGTH} characters")
    return name


# ── Pydantic schemas ──────────────────────────────────────────────────────────


class RoomOut(BaseModel):
    name: str
    floor: int
    created_at: datetime

    model_config = {"from_attributes": True}


class RoomCreate(BaseModel):
    name: StorableText
    floor: Floor = 0

    @field_validator("name")
    @classmethod
    def name_not_empty(cls, v: str) -> str:
        return _check_room_name(v)


class RoomUpdate(BaseModel):
    name: StorableText | None = None
    floor: Floor | None = None

    @field_validator("name")
    @classmethod
    def name_not_empty(cls, v: str | None) -> str | None:
        return None if v is None else _check_room_name(v)


async def _rename_training_samples_label(
    session: AsyncSession, old_name: str, new_name: str
) -> None:
    """Propagate a room rename to the denormalized training_samples.label.

    Runs inside the caller's transaction under a savepoint, so a real
    failure aborts the whole rename instead of leaving the tables split
    between two names. Installs where training_samples is owned by a
    different role (#34/#37) skip the sync with a warning so the rename
    itself still succeeds.
    """
    try:
        async with session.begin_nested():
            await session.execute(
                text("UPDATE training_samples SET label = :new_name WHERE label = :old_name"),
                {"new_name": new_name, "old_name": old_name},
            )
    except DBAPIError as exc:
        if not is_training_samples_permission_error(exc):
            raise
        log.warning(
            "training_samples.rename_skipped",
            reason="permission_denied",
            old_name=old_name,
            new_name=new_name,
        )


# ── Endpoints ─────────────────────────────────────────────────────────────────


@router.get("", response_model=list[RoomOut])
async def list_rooms(session: SessionDep):
    result = await session.execute(select(Room).order_by(Room.floor.asc(), Room.name.asc()))
    return result.scalars().all()


@router.post("", response_model=RoomOut, status_code=201)
async def create_room(body: RoomCreate, session: SessionDep):
    room = Room(name=body.name, floor=body.floor)
    session.add(room)
    try:
        await session.commit()
    except IntegrityError:
        await session.rollback()
        raise HTTPException(status_code=409, detail=f"Room '{body.name}' already exists") from None
    await session.refresh(room)
    return room


@router.patch("/{room_name}", response_model=RoomOut)
async def update_room(room_name: StorableText, body: RoomUpdate, session: SessionDep):
    if body.name is not None:
        # A rename rewrites labels, so it takes the label-change lock before
        # touching the room row, as label changes do (#105).
        try:
            await lock_label_changes(session)
        except DBAPIError as exc:
            await session.rollback()
            log.warning("room.rename_skipped", reason="db_error", error=str(exc.orig))
            raise HTTPException(
                status_code=503,
                detail="Another label or room change is still running; retry shortly.",
            ) from None
    result = await session.execute(select(Room).where(Room.name == room_name))
    room = result.scalar_one_or_none()
    if room is None:
        raise HTTPException(status_code=404, detail="Room not found")

    old_name = room.name
    new_name = body.name if body.name is not None else old_name

    if body.name is not None:
        room.name = body.name
    if body.floor is not None:
        room.floor = body.floor

    try:
        await session.flush()
    except IntegrityError:
        await session.rollback()
        raise HTTPException(status_code=409, detail=f"Room '{body.name}' already exists") from None

    # labels.room is updated automatically by the FK ON UPDATE CASCADE.
    # csi_samples.label and training_samples.label have no FK, so they are
    # rewritten explicitly in the same transaction — training_samples is what
    # Nornir trains from, so a rename that skips it silently orphans that
    # room's training data.
    #
    # The rewrite is kept inline (not a background task): committing the
    # rename first and rewriting the labels afterwards by the old name would
    # race a fast A->B / B->C rename or a recreated room and silently split
    # the tables between two names. Doing it in one transaction makes the
    # rename atomic. The rewrite can span the room's whole history and block
    # on a compressed chunk (#49), so it runs under bounded timeouts: a write
    # that can't finish rolls back the whole rename with a retryable 503
    # rather than hanging the request.
    if new_name != old_name:
        try:
            await session.execute(
                update(CsiSample).where(CsiSample.label == old_name).values(label=new_name)
            )
            await _rename_training_samples_label(session, old_name, new_name)
            await session.commit()
        except DBAPIError as exc:
            await session.rollback()
            log.warning(
                "room.rename_skipped",
                reason="db_error",
                error=str(exc.orig),
                old_name=old_name,
                new_name=new_name,
            )
            raise HTTPException(
                status_code=503,
                detail="Room rename could not relabel samples in time; retry shortly.",
            ) from None
    else:
        await session.commit()

    # Re-query by new name (PK may have changed if name changed).
    result = await session.execute(select(Room).where(Room.name == new_name))
    return result.scalar_one()


@router.delete("/{room_name}", status_code=204)
async def delete_room(room_name: StorableText, session: SessionDep):
    result = await session.execute(select(Room).where(Room.name == room_name))
    room = result.scalar_one_or_none()
    if room is None:
        raise HTTPException(status_code=404, detail="Room not found")

    await session.delete(room)
    try:
        await session.commit()
    except IntegrityError:
        await session.rollback()
        raise HTTPException(
            status_code=409,
            detail=f"Room '{room_name}' has existing labels and cannot be deleted",
        ) from None
