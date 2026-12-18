"""Label routes against a real database: relabeling and training-data survival."""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator
from datetime import UTC, datetime, timedelta

import freki.db
import httpx
import pytest
from csi_models import CLIENT_HEADER, create_session_factory
from fastapi import FastAPI
from freki.client_guard import ClientHeaderMiddleware
from freki.routers import labels, rooms
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncEngine

T0 = datetime(2026, 1, 5, 12, 0, tzinfo=UTC)


def _at(minute: int) -> datetime:
    return T0 + timedelta(minutes=minute)


@pytest.fixture
async def http(
    engine: AsyncEngine, monkeypatch: pytest.MonkeyPatch
) -> AsyncIterator[httpx.AsyncClient]:
    """A client for the labels router, with rooms and one receiver seeded."""
    factory = create_session_factory(engine)
    monkeypatch.setattr(freki.db, "get_session_factory", lambda: factory)
    monkeypatch.setattr(labels, "get_session_factory", lambda: factory)
    async with engine.begin() as conn:
        await conn.execute(
            text("INSERT INTO rooms (name) VALUES ('kitchen'), ('office'), ('hall')")
        )
        await conn.execute(
            text("INSERT INTO receivers (id, mac, name) VALUES (1, '00:00:00:00:00:02', 'rx')")
        )

    app = FastAPI()
    app.add_middleware(ClientHeaderMiddleware)
    app.include_router(labels.router, prefix="/api/labels")
    app.include_router(rooms.router, prefix="/api/rooms")
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(
        transport=transport, base_url="http://127.0.0.1", headers={CLIENT_HEADER: "tests"}
    ) as client:
        yield client


async def _insert_label(engine: AsyncEngine, start: int, end: int, room: str) -> int:
    """Store a label directly, without backfill, as if it were created long ago."""
    async with engine.begin() as conn:
        return (
            await conn.execute(
                text(
                    "INSERT INTO labels (time_start, time_end, room) "
                    "VALUES (:s, :e, :room) RETURNING id"
                ),
                {"s": _at(start), "e": _at(end), "room": room},
            )
        ).scalar_one()


_SAMPLE_COLUMNS = (
    "time, receiver_id, transmitter_mac, rssi, channel, bandwidth, "
    "subcarrier_count, amplitude, phase, label"
)
_SAMPLE_VALUES = "(:t, 1, 'aa:bb:cc:dd:ee:ff', -40, 6, 20, 1, '{1}', '{0}', :label)"


async def _insert_samples(engine: AsyncEngine, table: str, rows: dict[int, str | None]) -> None:
    """Insert one sample per minute offset, with the given label."""
    async with engine.begin() as conn:
        for minute, label in rows.items():
            await conn.execute(
                text(f"INSERT INTO {table} ({_SAMPLE_COLUMNS}) VALUES {_SAMPLE_VALUES}"),
                {"t": _at(minute), "label": label},
            )


async def _labels_by_minute(engine: AsyncEngine, table: str) -> dict[int, str | None]:
    async with engine.connect() as conn:
        rows = (await conn.execute(text(f"SELECT time, label FROM {table} ORDER BY time"))).all()
    return {int((time - T0).total_seconds() // 60): label for time, label in rows}


# Verifies GRM-046: deleting one of two overlapping labels whose raw samples
# have expired keeps the surviving label's training rows (#105).
async def test_delete_keeps_surviving_training_rows_without_raw_samples(
    http: httpx.AsyncClient, engine: AsyncEngine
) -> None:
    kitchen = await _insert_label(engine, 0, 30, "kitchen")
    office = await _insert_label(engine, 20, 40, "office")
    await _insert_samples(engine, "training_samples", {5: "kitchen", 25: "office", 35: "office"})

    response = await http.delete(f"/api/labels/{office}")

    assert response.status_code == 204, response.text
    # Minute 25 falls back to the kitchen label; minute 35 lost its only label.
    assert await _labels_by_minute(engine, "training_samples") == {5: "kitchen", 25: "kitchen"}

    response = await http.delete(f"/api/labels/{kitchen}")
    assert response.status_code == 204, response.text
    assert await _labels_by_minute(engine, "training_samples") == {}


# Verifies GRM-046: a room change relabels training rows in place (#105).
async def test_patch_room_relabels_without_deleting_training_rows(
    http: httpx.AsyncClient, engine: AsyncEngine
) -> None:
    label_id = await _insert_label(engine, 0, 30, "kitchen")
    await _insert_samples(engine, "training_samples", {5: "kitchen", 15: "kitchen"})
    await _insert_samples(engine, "csi_samples", {10: "kitchen", 45: None})

    response = await http.patch(
        f"/api/labels/{label_id}", json={"room": "office", "occupants": 2, "notes": "fixed"}
    )

    assert response.status_code == 200, response.text
    body = response.json()
    assert (body["room"], body["occupants"], body["notes"]) == ("office", 2, "fixed")
    # Minute 10 had raw data, so it is copied in as well.
    assert await _labels_by_minute(engine, "training_samples") == {
        5: "office",
        10: "office",
        15: "office",
    }
    assert await _labels_by_minute(engine, "csi_samples") == {10: "office", 45: None}


async def test_patch_metadata_only_leaves_samples_alone(
    http: httpx.AsyncClient, engine: AsyncEngine
) -> None:
    label_id = await _insert_label(engine, 0, 30, "kitchen")
    # A stale label on purpose: a metadata-only edit must not touch samples.
    await _insert_samples(engine, "training_samples", {5: "hall"})

    response = await http.patch(f"/api/labels/{label_id}", json={"notes": None, "occupants": 0})

    assert response.status_code == 200, response.text
    assert response.json()["occupants"] == 0
    assert await _labels_by_minute(engine, "training_samples") == {5: "hall"}


@pytest.mark.parametrize(
    "body",
    [
        {"time_start": "2026-01-05T12:00:00Z"},
        {"room": None},
        {"room": "  "},
        {"occupants": -1},
        {"occupants": 40000},
        {"notes": "x" * 1001},
    ],
)
async def test_patch_rejects_invalid_bodies(
    http: httpx.AsyncClient, engine: AsyncEngine, body: dict[str, object]
) -> None:
    label_id = await _insert_label(engine, 0, 30, "kitchen")

    response = await http.patch(f"/api/labels/{label_id}", json=body)

    assert response.status_code == 422, response.text


async def test_patch_unknown_room_is_422_and_changes_nothing(
    http: httpx.AsyncClient, engine: AsyncEngine
) -> None:
    label_id = await _insert_label(engine, 0, 30, "kitchen")

    response = await http.patch(f"/api/labels/{label_id}", json={"room": "attic"})

    assert response.status_code == 422
    assert "does not exist" in response.json()["detail"]
    async with engine.connect() as conn:
        room = (await conn.execute(text("SELECT room FROM labels"))).scalar_one()
    assert room == "kitchen"


async def test_patch_missing_label_is_404(http: httpx.AsyncClient) -> None:
    response = await http.patch("/api/labels/999", json={"notes": "x"})

    assert response.status_code == 404


# Verifies GRM-046: one rule picks the label for overlapping windows, and a
# delete restores it in one statement whatever the overlap count (#101).
async def test_delete_restores_the_winning_overlap(
    http: httpx.AsyncClient, engine: AsyncEngine
) -> None:
    await _insert_label(engine, 0, 60, "kitchen")  # long label
    await _insert_label(engine, 10, 20, "office")  # starts later, so wins inside
    doomed = await _insert_label(engine, 15, 50, "hall")  # starts latest
    # The state before the delete: the hall label wins from minute 15 to 50.
    before = {
        m: "hall" if 15 <= m < 50 else "office" if 10 <= m < 20 else "kitchen"
        for m in range(0, 60, 5)
    }
    await _insert_samples(engine, "csi_samples", before)
    await _insert_samples(engine, "training_samples", before)

    response = await http.delete(f"/api/labels/{doomed}")

    assert response.status_code == 204, response.text
    expected = {m: "office" if 10 <= m < 20 else "kitchen" for m in range(0, 60, 5)}
    assert await _labels_by_minute(engine, "csi_samples") == expected
    assert await _labels_by_minute(engine, "training_samples") == expected


async def test_create_follows_the_same_overlap_rule(
    http: httpx.AsyncClient, engine: AsyncEngine
) -> None:
    await _insert_label(engine, 10, 20, "office")
    await _insert_samples(engine, "csi_samples", {5: None, 15: "office", 25: None})

    # Created later but starting earlier: the office label still wins inside.
    response = await http.post(
        "/api/labels",
        json={"time_start": _at(0).isoformat(), "time_end": _at(30).isoformat(), "room": "kitchen"},
    )

    assert response.status_code == 201, response.text
    expected = {5: "kitchen", 15: "office", 25: "kitchen"}
    assert await _labels_by_minute(engine, "csi_samples") == expected
    assert await _labels_by_minute(engine, "training_samples") == expected


async def test_create_relabels_training_rows_whose_raw_samples_expired(
    http: httpx.AsyncClient, engine: AsyncEngine
) -> None:
    await _insert_label(engine, 0, 30, "kitchen")
    await _insert_samples(engine, "training_samples", {5: "kitchen", 25: "kitchen"})

    response = await http.post(
        "/api/labels",
        json={"time_start": _at(20).isoformat(), "time_end": _at(30).isoformat(), "room": "hall"},
    )

    assert response.status_code == 201, response.text
    assert await _labels_by_minute(engine, "training_samples") == {5: "kitchen", 25: "hall"}


_SET_DECOMPRESSION_LIMIT = """
DO $$ BEGIN
    EXECUTE format(
        'ALTER DATABASE %I SET timescaledb.max_tuples_decompressed_per_dml_transaction = {}',
        current_database()
    );
END $$
"""


# Verifies GRM-046: a relabel reaches rows in a compressed chunk, even past
# TimescaleDB's limit on rows decompressed by one transaction.
async def test_patch_relabels_compressed_training_rows_past_the_decompression_limit(
    http: httpx.AsyncClient, engine: AsyncEngine
) -> None:
    label_id = await _insert_label(engine, 0, 30, "kitchen")
    await _insert_samples(engine, "training_samples", {5: "kitchen", 10: "kitchen", 15: "kitchen"})
    async with engine.begin() as conn:
        await conn.execute(text("SELECT compress_chunk(c) FROM show_chunks('training_samples') c"))
        # The engine opens a new connection per use, so every later
        # transaction starts with a limit of one row.
        await conn.execute(text(_SET_DECOMPRESSION_LIMIT.format(1)))
    try:
        response = await http.patch(f"/api/labels/{label_id}", json={"room": "office"})
    finally:
        async with engine.begin() as conn:
            await conn.execute(text(_SET_DECOMPRESSION_LIMIT.format("DEFAULT")))

    assert response.status_code == 200, response.text
    assert await _labels_by_minute(engine, "training_samples") == {
        5: "office",
        10: "office",
        15: "office",
    }


@pytest.mark.parametrize(
    "body",
    [
        {"time_start": "2026-01-05T12:00:00", "time_end": "2026-01-05T12:30:00"},
        {"time_start": "2026-01-05T12:00:00Z", "time_end": "2026-01-06T12:00:01Z"},
        {
            "time_start": "2026-01-05T12:00:00Z",
            "time_end": "2026-01-05T12:30:00Z",
            "occupants": True,
        },
    ],
    ids=["no-time-zone", "over-24-hours", "boolean-occupants"],
)
async def test_create_rejects_invalid_bodies(
    http: httpx.AsyncClient, engine: AsyncEngine, body: dict[str, object]
) -> None:
    response = await http.post("/api/labels", json={"room": "kitchen", **body})

    assert response.status_code == 422, response.text
    async with engine.connect() as conn:
        assert (await conn.execute(text("SELECT count(*) FROM labels"))).scalar_one() == 0


async def test_create_accepts_exactly_24_hours(http: httpx.AsyncClient) -> None:
    response = await http.post(
        "/api/labels",
        json={
            "time_start": "2026-01-05T12:00:00Z",
            "time_end": "2026-01-06T12:00:00Z",
            "room": "kitchen",
        },
    )

    assert response.status_code == 201, response.text


async def test_concurrent_deletes_of_one_label_give_204_and_404(
    http: httpx.AsyncClient, engine: AsyncEngine
) -> None:
    label_id = await _insert_label(engine, 0, 30, "kitchen")

    responses = await asyncio.gather(
        http.delete(f"/api/labels/{label_id}"), http.delete(f"/api/labels/{label_id}")
    )

    assert sorted(r.status_code for r in responses) == [204, 404]


_TAKE_LABEL_LOCK = text("SELECT pg_advisory_xact_lock(4105101)")


async def _hold_label_lock(engine: AsyncEngine, held: asyncio.Event, seconds: float) -> None:
    """Hold the label-change lock for ``seconds``, as a slow label change would."""
    async with engine.begin() as conn:
        await conn.execute(_TAKE_LABEL_LOCK)
        held.set()
        await asyncio.sleep(seconds)


# Verifies GRM-046: a new label's background relabel waits out another label
# change that holds the lock past the 2-second interactive lock timeout.
async def test_a_background_relabel_waits_for_a_slow_label_change(
    http: httpx.AsyncClient, engine: AsyncEngine
) -> None:
    label_id = await _insert_label(engine, 0, 30, "kitchen")
    await _insert_samples(engine, "csi_samples", {5: None, 25: None})
    held = asyncio.Event()
    holder = asyncio.create_task(_hold_label_lock(engine, held, 3))
    await held.wait()

    await labels._backfill_label_best_effort(label_id, _at(0), _at(30))
    await holder

    assert await _labels_by_minute(engine, "csi_samples") == {5: "kitchen", 25: "kitchen"}
    assert await _labels_by_minute(engine, "training_samples") == {5: "kitchen", 25: "kitchen"}


async def test_a_room_rename_waits_for_the_label_change_lock(
    http: httpx.AsyncClient, engine: AsyncEngine
) -> None:
    held = asyncio.Event()
    holder = asyncio.create_task(_hold_label_lock(engine, held, 3))
    await held.wait()

    response = await http.patch("/api/rooms/kitchen", json={"name": "galley"})
    await holder

    assert response.status_code == 503, response.text
    async with engine.connect() as conn:
        names = (await conn.execute(text("SELECT name FROM rooms ORDER BY name"))).scalars()
        assert list(names) == ["hall", "kitchen", "office"]
