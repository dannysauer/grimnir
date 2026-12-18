"""
routers/csi_stream.py

GET /api/csi-stream — SSE tail of raw CSI rows landing in ``csi_samples``.

Völva (and any other live consumer that needs raw amplitude/phase arrays)
subscribes to this stream. The existing ``/api/stream`` endpoint emits only
per-receiver summary stats and is not suitable for inference — see review B1.

Each cycle (every ``CSI_STREAM_INTERVAL_MS`` ms, default 200 ms) this endpoint
emits, oldest first, the newest rows after the cursor, up to ``MAX_BATCH``.
The cursor advances to the last emitted row. When more than ``MAX_BATCH``
rows arrived since the last cycle, the older ones are skipped: live inference
gains nothing from catching up, and a consumer that paged through a backlog
would fall further behind for as long as ingest outran it.

The cursor is ``(time, receiver_id, transmitter_mac)``. Nothing makes that
unique in ``csi_samples``, but it's unique in practice: Geri stamps each
packet with its own arrival time. Two packets from one burst can share a
microsecond, and then a skip that falls between them loses one.
"""

from __future__ import annotations

import asyncio
import json
import os
from datetime import UTC, datetime

import structlog
from csi_models import CsiSample, get_session_factory
from fastapi import APIRouter
from fastapi.responses import StreamingResponse
from sqlalchemy import select, tuple_

router = APIRouter()
log = structlog.get_logger(__name__)

Cursor = tuple[datetime, int, str]
# Before every row, for a stream that connected to an empty table.
_START: Cursor = (datetime(1970, 1, 1, tzinfo=UTC), -1, "")
# A stream that keeps falling behind is logged at most this often.
_BEHIND_LOG_INTERVAL_S = 60.0

INTERVAL_MS = int(os.environ.get("CSI_STREAM_INTERVAL_MS", "200"))
MAX_BATCH = max(1, int(os.environ.get("CSI_STREAM_MAX_BATCH", "200")))


def _serialize(row: CsiSample) -> str:
    payload = {
        "time": row.time.isoformat(),
        "receiver_id": row.receiver_id,
        "transmitter_mac": row.transmitter_mac,
        "rssi": row.rssi,
        "noise_floor": row.noise_floor,
        "channel": row.channel,
        "bandwidth": row.bandwidth,
        "antenna_count": row.antenna_count,
        "subcarrier_count": row.subcarrier_count,
        "amplitude": list(row.amplitude),
        "phase": list(row.phase),
        "label": row.label,
    }
    return f"data: {json.dumps(payload)}\n\n"


def _key(row: CsiSample) -> Cursor:
    return row.time, row.receiver_id, row.transmitter_mac


async def _latest_cursor() -> Cursor:
    """The newest row's key, or ``_START`` when the table is empty."""
    factory = get_session_factory()
    async with factory() as session:
        result = await session.execute(
            select(CsiSample.time, CsiSample.receiver_id, CsiSample.transmitter_mac)
            .order_by(
                CsiSample.time.desc(),
                CsiSample.receiver_id.desc(),
                CsiSample.transmitter_mac.desc(),
            )
            .limit(1)
        )
        row = result.first()
    if row is None:
        return _START
    return row.time, row.receiver_id, row.transmitter_mac


async def _newest_after(cursor: Cursor) -> tuple[list[CsiSample], bool]:
    """Up to ``MAX_BATCH`` of the newest rows after ``cursor``, oldest first.

    Also says whether older rows after the cursor were left out. One extra
    row is fetched to tell a batch that was exactly full from one that wasn't
    big enough.
    """
    factory = get_session_factory()
    async with factory() as session:
        stmt = (
            select(CsiSample)
            # The plain time bound lets TimescaleDB skip older chunks, which
            # it can't do from the row comparison alone.
            .where(CsiSample.time >= cursor[0])
            .where(
                tuple_(CsiSample.time, CsiSample.receiver_id, CsiSample.transmitter_mac)
                > tuple_(*cursor)
            )
            .order_by(
                CsiSample.time.desc(),
                CsiSample.receiver_id.desc(),
                CsiSample.transmitter_mac.desc(),
            )
            .limit(MAX_BATCH + 1)
        )
        rows = (await session.execute(stmt)).scalars().all()
    skipped = len(rows) > MAX_BATCH
    return list(reversed(rows[:MAX_BATCH])), skipped


KEEPALIVE_IDLE_S = 15.0


async def _event_generator():
    interval_s = max(INTERVAL_MS, 50) / 1000.0

    # Start at the current tail so we don't replay history on connect. On an
    # empty table that's the start of time, so the first rows aren't missed.
    cursor = await _latest_cursor()
    loop = asyncio.get_event_loop()
    last_emit = loop.time()
    last_skip_log = float("-inf")
    skipping_polls = 0

    try:
        while True:
            rows, skipped = await _newest_after(cursor)
            if skipped:
                # More than a batch arrived, and the older rows are dropped.
                # The first skip is logged at once, then at most once a
                # minute with the number of polls that skipped since.
                skipping_polls += 1
                if loop.time() - last_skip_log >= _BEHIND_LOG_INTERVAL_S:
                    log.warning(
                        "csi_stream.rows_skipped",
                        max_batch=MAX_BATCH,
                        skipping_polls=skipping_polls,
                    )
                    last_skip_log = loop.time()
                    skipping_polls = 0
            for row in rows:
                yield _serialize(row)
                cursor = _key(row)
            if rows:
                last_emit = loop.time()

            if loop.time() - last_emit >= KEEPALIVE_IDLE_S:
                yield f": tail {datetime.now(tz=UTC).isoformat()}\n\n"
                last_emit = loop.time()

            await asyncio.sleep(interval_s)
    except asyncio.CancelledError:
        pass


@router.get("")
async def csi_stream():
    return StreamingResponse(
        _event_generator(),
        media_type="text/event-stream",
        headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
    )
