"""
routers/training_data.py

GET /api/training-data  — cursor-paginated bulk export of labeled CSI samples.

Queries the ``training_samples`` hypertable (materialized on label create by
`labels.py`). Nornir loops until `next_cursor` is null. Freki memory stays flat
because each page is bounded by ``page_size`` and the query seeks by
``(time, receiver_id, transmitter_mac)``. That's unique in
``training_samples``. The ``csi_samples`` fallback has no unique key, and
the transmitter keeps two transmitters' rows at one receiver and instant
from being lost.

Query params
------------
time_start : ISO-8601 with a time zone, required
time_end   : ISO-8601 with a time zone, required; must be > time_start
rooms      : comma-separated list, 1..32 entries
cursor     : opaque base64 string returned by the previous page, or omitted
page_size  : 1..5000 (default 500)

Response envelope
-----------------
    {"rows": [...], "next_cursor": "..." | null}

Rows match the columns needed for feature extraction; the per-label human
count (``labels.occupants``) is NOT included — clients fetch labels metadata
separately via ``GET /api/labels``.
"""

from __future__ import annotations

import base64
import json
from datetime import datetime
from typing import Annotated

import structlog
from csi_models import CsiSample, TrainingSample
from csi_models.fields import INT32_MAX, StorableText, Timestamp
from fastapi import APIRouter, HTTPException, Query
from pydantic import BaseModel
from sqlalchemy import select, tuple_
from sqlalchemy.exc import DBAPIError

from ..db import SessionDep
from ..errors import ApiError
from ..training_samples_access import is_training_samples_permission_error

router = APIRouter()
log = structlog.get_logger(__name__)

DEFAULT_PAGE_SIZE = 500
MAX_PAGE_SIZE = 5000
MAX_ROOMS = 32


# ── Pydantic schemas ──────────────────────────────────────────────────────────


class TrainingSampleOut(BaseModel):
    time: datetime
    receiver_id: int
    transmitter_mac: str
    rssi: int
    channel: int
    bandwidth: int
    antenna_count: int
    subcarrier_count: int
    amplitude: list[float]
    phase: list[float]
    label: str

    model_config = {"from_attributes": True}


class TrainingDataPage(BaseModel):
    rows: list[TrainingSampleOut]
    next_cursor: str | None


# ── Cursor helpers ────────────────────────────────────────────────────────────


def _encode_cursor(time: datetime, receiver_id: int, transmitter_mac: str) -> str:
    payload = json.dumps({"t": time.isoformat(), "r": receiver_id, "m": transmitter_mac})
    return base64.urlsafe_b64encode(payload.encode("utf-8")).decode("ascii")


_MAX_CURSOR_MAC_LENGTH = 64


def _decode_cursor(cursor: str) -> tuple[datetime, int, str | None]:
    """Decode a cursor. ``m`` is None for a cursor issued before it existed.

    Every malformed cursor raises a 422. A value of the wrong type would
    otherwise raise ``TypeError`` here or fail in asyncpg, and both are 500s.
    """
    try:
        payload = base64.urlsafe_b64decode(cursor.encode("ascii"))
        obj = json.loads(payload)
        if not isinstance(obj, dict):
            raise ValueError("not an object")
        time, receiver_id, mac = obj["t"], obj["r"], obj.get("m")
        if not isinstance(time, str):
            raise ValueError("t must be a string")
        parsed_time = datetime.fromisoformat(time)
        if parsed_time.tzinfo is None:
            raise ValueError("t must include a time zone")
        if not 1900 <= parsed_time.year <= 9000:
            raise ValueError("t is out of range")
        if isinstance(receiver_id, bool) or not isinstance(receiver_id, int):
            raise ValueError("r must be an integer")
        if not 0 <= receiver_id <= INT32_MAX:
            raise ValueError("r is out of range")
        if mac is not None and (
            not isinstance(mac, str) or len(mac) > _MAX_CURSOR_MAC_LENGTH or not mac.isprintable()
        ):
            raise ValueError("m must be a short printable string")
        return parsed_time, receiver_id, mac
    except (ValueError, KeyError, TypeError, RecursionError) as exc:
        # Python's own message can quote the cursor, so it stays in the traceback.
        raise ApiError(
            422, "invalid_cursor", "cursor must be a next_cursor from an earlier page"
        ) from exc


def _training_query(
    model: type[TrainingSample] | type[CsiSample],
    *,
    time_start: datetime,
    time_end: datetime,
    room_list: list[str],
    cursor: str | None,
    page_size: int,
):
    stmt = (
        select(model)
        .where(
            model.time >= time_start,
            model.time < time_end,
            model.label.in_(room_list),
        )
        .order_by(model.time.asc(), model.receiver_id.asc(), model.transmitter_mac.asc())
        .limit(page_size + 1)
    )

    if cursor is not None:
        cursor_time, cursor_receiver_id, cursor_mac = _decode_cursor(cursor)
        if cursor_mac is None:
            stmt = stmt.where(
                tuple_(model.time, model.receiver_id) > tuple_(cursor_time, cursor_receiver_id)
            )
        else:
            stmt = stmt.where(
                tuple_(model.time, model.receiver_id, model.transmitter_mac)
                > tuple_(cursor_time, cursor_receiver_id, cursor_mac)
            )

    return stmt


# ── Endpoint ──────────────────────────────────────────────────────────────────


@router.get("", response_model=TrainingDataPage)
async def get_training_data(
    session: SessionDep,
    time_start: Timestamp,
    time_end: Timestamp,
    rooms: Annotated[StorableText, Query(min_length=1)],
    cursor: str | None = None,
    page_size: Annotated[int, Query(ge=1, le=MAX_PAGE_SIZE)] = DEFAULT_PAGE_SIZE,
):
    if time_end <= time_start:
        raise HTTPException(status_code=422, detail="time_end must be after time_start")

    room_list = [r.strip() for r in rooms.split(",") if r.strip()]
    if not room_list:
        raise HTTPException(status_code=422, detail="rooms must not be empty")
    if len(room_list) > MAX_ROOMS:
        raise HTTPException(status_code=422, detail=f"rooms must have at most {MAX_ROOMS} entries")

    try:
        result = await session.execute(
            _training_query(
                TrainingSample,
                time_start=time_start,
                time_end=time_end,
                room_list=room_list,
                cursor=cursor,
                page_size=page_size,
            )
        )
        samples = result.scalars().all()
    except DBAPIError as exc:
        await session.rollback()
        if not is_training_samples_permission_error(exc):
            raise
        log.warning("training_data.fallback_to_csi_samples", reason="permission_denied")
        result = await session.execute(
            _training_query(
                CsiSample,
                time_start=time_start,
                time_end=time_end,
                room_list=room_list,
                cursor=cursor,
                page_size=page_size,
            )
        )
        samples = result.scalars().all()

    has_more = len(samples) > page_size
    page = samples[:page_size]
    next_cursor = (
        _encode_cursor(page[-1].time, page[-1].receiver_id, page[-1].transmitter_mac)
        if has_more and page
        else None
    )

    return TrainingDataPage(
        rows=[TrainingSampleOut.model_validate(s) for s in page],
        next_cursor=next_cursor,
    )
