"""The live CSI stream and the training-data cursor against a real database (#63)."""

from __future__ import annotations

import asyncio
import json
from collections.abc import AsyncIterator
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest
import structlog
from csi_models import CsiSample, create_session_factory
from freki.routers import csi_stream, training_data
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncEngine

T0 = datetime(2026, 6, 1, tzinfo=UTC)


@pytest.fixture
async def receiver_id(engine: AsyncEngine) -> int:
    async with engine.begin() as conn:
        return (
            await conn.execute(
                text("INSERT INTO receivers (mac, name) VALUES ('aa:00', 'rx') RETURNING id")
            )
        ).scalar_one()


async def _insert(
    engine: AsyncEngine, receiver_id: int, rows: list[tuple[float, str]], label: str | None = None
) -> None:
    """Insert one CSI row per (seconds after T0, transmitter MAC)."""
    async with engine.begin() as conn:
        for seconds, mac in rows:
            await conn.execute(
                text(
                    "INSERT INTO csi_samples (time, receiver_id, transmitter_mac, rssi, channel,"
                    " bandwidth, subcarrier_count, amplitude, phase, label)"
                    " VALUES (:t, :r, :m, -40, 6, 20, 1, '{1.0}', '{0.0}', :label)"
                ),
                {"t": T0 + timedelta(seconds=seconds), "r": receiver_id, "m": mac, "label": label},
            )


@pytest.fixture
def started() -> asyncio.Event:
    """Set once the stream has read its starting cursor."""
    return asyncio.Event()


@pytest.fixture
def stream(
    engine: AsyncEngine, monkeypatch: pytest.MonkeyPatch, started: asyncio.Event
) -> AsyncIterator[str]:
    factory = create_session_factory(engine)
    monkeypatch.setattr(csi_stream, "get_session_factory", lambda: factory)
    monkeypatch.setattr(csi_stream, "INTERVAL_MS", 50)
    latest_cursor = csi_stream._latest_cursor

    async def signalling_latest_cursor() -> csi_stream.Cursor:
        cursor = await latest_cursor()
        started.set()
        return cursor

    monkeypatch.setattr(csi_stream, "_latest_cursor", signalling_latest_cursor)
    return csi_stream._event_generator()


async def _events(stream: AsyncIterator[str], count: int) -> list[dict[str, Any]]:
    events: list[dict[str, Any]] = []
    while len(events) < count:
        event = await asyncio.wait_for(anext(stream), timeout=5)
        if event.startswith("data: "):
            events.append(json.loads(event.removeprefix("data: ")))
    return events


async def _start(stream: AsyncIterator[str], started: asyncio.Event) -> asyncio.Task[str]:
    """Run the generator until it has read its starting cursor."""
    task = asyncio.ensure_future(anext(stream))
    await asyncio.wait_for(started.wait(), timeout=5)
    return task


async def test_rows_that_arrive_after_connecting_to_an_empty_table_are_all_sent(
    engine: AsyncEngine,
    receiver_id: int,
    stream: AsyncIterator[str],
    started: asyncio.Event,
) -> None:
    first = await _start(stream, started)
    await _insert(engine, receiver_id, [(0, "tx:1"), (0.1, "tx:1"), (0.2, "tx:1")])

    events = [json.loads((await asyncio.wait_for(first, timeout=5)).removeprefix("data: "))]
    events += await _events(stream, 2)

    assert [e["time"] for e in events] == [
        (T0 + timedelta(seconds=s)).isoformat() for s in (0, 0.1, 0.2)
    ]


async def test_history_before_connecting_is_not_replayed(
    engine: AsyncEngine,
    receiver_id: int,
    stream: AsyncIterator[str],
    started: asyncio.Event,
) -> None:
    await _insert(engine, receiver_id, [(0, "tx:1"), (0.1, "tx:1")])
    first = await _start(stream, started)
    await _insert(engine, receiver_id, [(1, "tx:1")])

    event = json.loads((await asyncio.wait_for(first, timeout=5)).removeprefix("data: "))

    assert event["time"] == (T0 + timedelta(seconds=1)).isoformat()


async def test_two_transmitters_at_the_same_instant_are_both_sent(
    engine: AsyncEngine,
    receiver_id: int,
    stream: AsyncIterator[str],
    started: asyncio.Event,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    await _insert(engine, receiver_id, [(0, "tx:1")])
    pending = await _start(stream, started)
    # One row per poll, read before the next arrives, so the two rows at 1 s
    # are sent by different polls.
    events: list[dict[str, Any]] = []
    for row in [(1, "tx:1"), (1, "tx:2"), (2, "tx:1")]:
        await _insert(engine, receiver_id, [row])
        if pending is not None:
            events.append(
                json.loads((await asyncio.wait_for(pending, timeout=5)).removeprefix("data: "))
            )
            pending = None
            monkeypatch.setattr(csi_stream, "MAX_BATCH", 1)
        else:
            events += await _events(stream, 1)

    assert [(e["time"][-14:-6], e["transmitter_mac"]) for e in events] == [
        ("00:00:01", "tx:1"),
        ("00:00:01", "tx:2"),
        ("00:00:02", "tx:1"),
    ]


async def test_a_backlog_over_one_batch_skips_to_the_newest_rows(
    engine: AsyncEngine,
    receiver_id: int,
    stream: AsyncIterator[str],
    started: asyncio.Event,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(csi_stream, "MAX_BATCH", 3)
    await _insert(engine, receiver_id, [(0, "tx:1")])
    first = await _start(stream, started)
    await _insert(engine, receiver_id, [(s, "tx:1") for s in range(1, 11)])

    events = [json.loads((await asyncio.wait_for(first, timeout=5)).removeprefix("data: "))]
    events += await _events(stream, 2)

    # Rows 1 to 7 are skipped; the newest three arrive oldest first.
    assert [e["time"] for e in events] == [
        (T0 + timedelta(seconds=s)).isoformat() for s in (8, 9, 10)
    ]


async def test_training_data_pages_through_rows_that_share_a_time_and_receiver(
    engine: AsyncEngine, receiver_id: int
) -> None:
    # The csi_samples fallback has no unique key; two transmitters can share
    # a time and receiver, and a page boundary between them lost one.
    await _insert(engine, receiver_id, [(0, "tx:1"), (0, "tx:2"), (1, "tx:1")], label="kitchen")
    factory = create_session_factory(engine)
    seen: list[str] = []
    cursor = None
    async with factory() as session:
        for _ in range(5):
            stmt = training_data._training_query(
                CsiSample,
                time_start=T0,
                time_end=T0 + timedelta(minutes=1),
                room_list=["kitchen"],
                cursor=cursor,
                page_size=1,
            )
            rows = (await session.execute(stmt)).scalars().all()
            seen += [f"{r.time.second}/{r.transmitter_mac}" for r in rows[:1]]
            if len(rows) <= 1:
                break
            cursor = training_data._encode_cursor(
                rows[0].time, rows[0].receiver_id, rows[0].transmitter_mac
            )

    assert seen == ["0/tx:1", "0/tx:2", "1/tx:1"]


async def test_a_skip_is_logged_once_a_minute_and_a_full_batch_is_not_a_skip(
    engine: AsyncEngine,
    receiver_id: int,
    stream: AsyncIterator[str],
    started: asyncio.Event,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(csi_stream, "MAX_BATCH", 3)
    await _insert(engine, receiver_id, [(0, "tx:1")])
    with structlog.testing.capture_logs() as logs:
        first = await _start(stream, started)
        # Exactly one batch: everything is sent, so nothing was skipped.
        await _insert(engine, receiver_id, [(s, "tx:1") for s in (1, 2, 3)])
        await asyncio.wait_for(first, timeout=5)
        await _events(stream, 2)
        assert [e for e in logs if e["event"] == "csi_stream.rows_skipped"] == []

        # Two overloaded polls inside a minute log once.
        for base in (10, 20):
            await _insert(engine, receiver_id, [(base + s, "tx:1") for s in range(5)])
            await _events(stream, 3)

    skips = [e for e in logs if e["event"] == "csi_stream.rows_skipped"]
    assert len(skips) == 1
    assert skips[0]["skipping_polls"] == 1


async def test_a_cursor_issued_before_the_transmitter_was_added_still_pages(
    engine: AsyncEngine, receiver_id: int
) -> None:
    import base64

    await _insert(engine, receiver_id, [(0, "tx:1"), (1, "tx:1"), (2, "tx:1")], label="kitchen")
    old = base64.urlsafe_b64encode(
        json.dumps({"t": (T0 + timedelta(seconds=1)).isoformat(), "r": receiver_id}).encode()
    ).decode()
    factory = create_session_factory(engine)
    async with factory() as session:
        stmt = training_data._training_query(
            CsiSample,
            time_start=T0,
            time_end=T0 + timedelta(minutes=1),
            room_list=["kitchen"],
            cursor=old,
            page_size=10,
        )
        rows = (await session.execute(stmt)).scalars().all()

    assert [r.time for r in rows] == [T0 + timedelta(seconds=2)]


@pytest.mark.parametrize(
    "payload",
    [
        [1],
        "x",
        {"t": 5, "r": 1},
        {"t": "2026-06-01T00:00:00", "r": 1},
        {"t": "0001-01-01T00:00:00+00:00", "r": 1},
        {"t": "2026-06-01T00:00:00+00:00", "r": None},
        {"t": "2026-06-01T00:00:00+00:00", "r": True},
        {"t": "2026-06-01T00:00:00+00:00", "r": 10**30},
        {"t": "2026-06-01T00:00:00+00:00", "r": 1, "m": 5},
        {"t": "2026-06-01T00:00:00+00:00", "r": 1, "m": "a\u0000b"},
        {"t": "2026-06-01T00:00:00+00:00", "r": 1, "m": "\ud800"},
        {"t": "2026-06-01T00:00:00+00:00", "r": 1, "m": "x" * 65},
    ],
)
def test_a_malformed_cursor_is_a_422(payload: object) -> None:
    import base64

    from fastapi import HTTPException

    raw = json.dumps(payload).encode()
    with pytest.raises(HTTPException) as excinfo:
        training_data._decode_cursor(base64.urlsafe_b64encode(raw).decode())

    assert excinfo.value.status_code == 422


def test_a_cursor_issued_before_the_transmitter_was_added_still_decodes() -> None:
    import base64

    old = base64.urlsafe_b64encode(json.dumps({"t": T0.isoformat(), "r": 3}).encode()).decode()

    assert training_data._decode_cursor(old) == (T0, 3, None)
