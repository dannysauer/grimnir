"""
routers/predictions.py

PUT /api/predictions/current   — Völva pushes the latest occupancy envelope here
GET /api/predictions/current   — Home Assistant polls this for the current state
GET /api/predictions/stream    — SSE of live predictions for the web view

State is held in Postgres so every Freki replica serves the same current
prediction. SSE subscribers poll the shared row and emit whenever it's
written or goes stale.

Völva sends:
    {
      "timestamp": "2026-04-17T12:00:00Z",
      "model_id": 3,
      "state": "occupied",
      "rooms": {"kitchen": {"human_count": 1}, ...},
      "ttl_seconds": 60
    }

Readers get the same fields plus ``updated_at``, when Freki stored it, and
``stale``, true once ``updated_at`` is more than ``ttl_seconds`` old. The
stream emits on every publish, so at least every ``PUBLISH_INTERVAL_S`` while
Völva runs, and once more when the envelope goes stale.
"""

from __future__ import annotations

import asyncio
from datetime import UTC, datetime, timedelta
from typing import Any, Literal, Self

from csi_models import CurrentPrediction, get_session_factory
from csi_models.fields import RoomName, RowId, Timestamp
from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, ConfigDict, Field, model_validator
from sqlalchemy import Row, Select, func, select
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from ..db import SessionDep
from ..ml_auth import require_ml_control_secret
from ..sse import EventStream, finish_query

router = APIRouter()

PREDICTION_ROW_ID = 1
STREAM_POLL_INTERVAL_S = 1.0
STREAM_KEEPALIVE_S = 15.0
# The TTL given to a row stored before envelopes carried one.
LEGACY_TTL_S = 60
# A longer TTL would let a forged envelope pass as current long after Völva
# stopped overwriting it. Völva's PREDICTION_TTL_S has the same ceiling.
MAX_TTL_S = 3600
MAX_ROOMS = 256
EMPTY_ROOM = "empty"

PredictionState = Literal["occupied", "empty", "unknown"]


# ── Pydantic schemas ──────────────────────────────────────────────────────────


class RoomPrediction(BaseModel):
    model_config = ConfigDict(extra="forbid")

    human_count: int = Field(ge=0, le=100)


class RoomSnapshot(BaseModel):
    """A room as readers get it. Lenient, so an odd stored row can't 500."""

    human_count: int


class PredictionUpdate(BaseModel):
    """The envelope Völva publishes."""

    model_config = ConfigDict(extra="forbid")

    timestamp: Timestamp
    model_id: RowId | None
    state: PredictionState
    rooms: dict[RoomName, RoomPrediction] = Field(max_length=MAX_ROOMS)
    ttl_seconds: int = Field(ge=1, le=MAX_TTL_S)

    @model_validator(mode="after")
    def _rooms_match_state(self) -> Self:
        occupied = any(r.human_count > 0 for r in self.rooms.values())
        if self.state == "occupied" and not occupied:
            raise ValueError("an occupied prediction needs a room with human_count above 0")
        if self.state == "empty" and occupied:
            raise ValueError("an empty prediction must give every room human_count 0")
        if self.state == "unknown" and self.rooms:
            raise ValueError("an unknown prediction must not list rooms")
        if self.state != "unknown" and self.model_id is None:
            raise ValueError("only an unknown prediction may have no model_id")
        if EMPTY_ROOM in self.rooms:
            raise ValueError("empty is a state, not a room")
        return self


class PredictionSnapshot(BaseModel):
    """The envelope readers get: what Völva sent, plus freshness."""

    timestamp: datetime
    model_id: int | None
    state: PredictionState
    rooms: dict[str, RoomSnapshot]
    ttl_seconds: int
    updated_at: datetime
    stale: bool


def _legacy_state(rooms: dict[str, Any]) -> tuple[str, dict[str, Any]]:
    """Work out the state of a row stored before envelopes carried one.

    Old envelopes listed the ``empty`` room as occupied when nobody was home.
    """
    occupied = {r for r, v in rooms.items() if v.get("human_count", 0) > 0}
    rest = {r: v for r, v in rooms.items() if r != EMPTY_ROOM}
    if occupied - {EMPTY_ROOM}:
        return "occupied", rest
    if occupied == {EMPTY_ROOM}:
        return "empty", rest
    return "unknown", {}


def _snapshot(payload: dict[str, Any], updated_at: datetime, now: datetime) -> PredictionSnapshot:
    """Add freshness to a stored envelope.

    A row stored before envelopes carried ``state`` and ``ttl_seconds`` gets a
    state from its room counts and the legacy TTL.
    """
    rooms = payload.get("rooms") or {}
    state = payload.get("state")
    if state is None:
        state, rooms = _legacy_state(rooms)
    ttl = payload.get("ttl_seconds") or LEGACY_TTL_S
    return PredictionSnapshot(
        timestamp=payload["timestamp"],
        model_id=payload.get("model_id"),
        state=state,
        rooms=rooms,
        ttl_seconds=ttl,
        updated_at=updated_at,
        stale=now - updated_at > timedelta(seconds=ttl),
    )


def _select_current() -> Select[tuple[Any, datetime, datetime]]:
    # The database's clock decides staleness, so every replica agrees.
    return select(
        CurrentPrediction.payload,
        CurrentPrediction.updated_at,
        func.now().label("now"),
    ).where(CurrentPrediction.id == PREDICTION_ROW_ID)


# ── Endpoints ─────────────────────────────────────────────────────────────────


@router.put("/current", status_code=204, dependencies=[Depends(require_ml_control_secret)])
async def put_current(body: PredictionUpdate, session: SessionDep):
    """Store Völva's latest prediction. Needs the ML control secret when set."""
    payload = body.model_dump(mode="json")
    stmt = (
        insert(CurrentPrediction)
        .values(id=PREDICTION_ROW_ID, payload=payload)
        .on_conflict_do_update(
            index_elements=[CurrentPrediction.id],
            set_={
                "payload": payload,
                "updated_at": func.now(),
            },
        )
    )
    await session.execute(stmt)
    await session.commit()


@router.get("/current", response_model=PredictionSnapshot)
async def get_current(session: SessionDep):
    row = (await session.execute(_select_current())).one_or_none()
    if row is None:
        raise HTTPException(status_code=404, detail="No prediction available")
    return _snapshot(row.payload, row.updated_at, row.now)


@router.get("/stream")
async def stream_predictions():
    return EventStream("/api/predictions/stream", _event_generator())


async def _read_current(
    factory: async_sessionmaker[AsyncSession],
) -> Row[tuple[Any, datetime, datetime]] | None:
    async with factory() as session:
        return (await session.execute(_select_current())).one_or_none()


async def _event_generator():
    factory = get_session_factory()
    last_sent: tuple[datetime, bool] | None = None
    last_keepalive_at = datetime.now(tz=UTC)
    try:
        while True:
            row = await finish_query(_read_current(factory))

            if row is not None:
                snapshot = _snapshot(row.payload, row.updated_at, row.now)
                key = (row.updated_at, snapshot.stale)
                if key != last_sent:
                    last_sent = key
                    last_keepalive_at = datetime.now(tz=UTC)
                    yield f"data: {snapshot.model_dump_json()}\n\n"
                    continue

            now = datetime.now(tz=UTC)
            if (now - last_keepalive_at).total_seconds() >= STREAM_KEEPALIVE_S:
                last_keepalive_at = now
                yield f": keepalive {now.isoformat()}\n\n"
                continue

            await asyncio.sleep(STREAM_POLL_INTERVAL_S)
    except asyncio.CancelledError:
        pass
