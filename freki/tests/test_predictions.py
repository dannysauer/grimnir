from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

import pytest
from fastapi import HTTPException
from freki.routers import predictions
from freki_fakes import FakeExecuteResult, FakeSession, FakeSessionFactory
from pydantic import ValidationError
from sqlalchemy.dialects import postgresql

UPDATED_AT = datetime(2026, 4, 18, 20, 0, tzinfo=UTC)


def _payload(**overrides: object) -> dict[str, object]:
    payload: dict[str, object] = {
        "timestamp": "2026-04-18T20:00:00+00:00",
        "model_id": 7,
        "state": "occupied",
        "rooms": {"living_room": {"human_count": 1}, "kitchen": {"human_count": 0}},
        "ttl_seconds": 60,
    }
    payload.update(overrides)
    return payload


def _row(payload: dict[str, object], age_s: float) -> SimpleNamespace:
    return SimpleNamespace(
        payload=payload, updated_at=UPDATED_AT, now=UPDATED_AT + timedelta(seconds=age_s)
    )


@pytest.mark.asyncio
async def test_put_current_upserts_singleton_prediction_row() -> None:
    session = FakeSession(execute_results=[FakeExecuteResult()])
    body = predictions.PredictionUpdate.model_validate(_payload())

    await predictions.put_current(body, session)

    assert session.commits == 1
    statement, _, _ = session.execute_calls[0]
    params = statement.compile(dialect=postgresql.dialect()).params
    assert params["id"] == predictions.PREDICTION_ROW_ID
    assert params["payload"] == body.model_dump(mode="json")


@pytest.mark.parametrize(
    "payload",
    [
        _payload(state="empty", rooms={"kitchen": {"human_count": 0}}),
        _payload(state="empty", rooms={}),
        _payload(state="unknown", rooms={}),
        _payload(state="unknown", rooms={}, model_id=None),
    ],
    ids=["empty", "empty-no-rooms", "unknown", "unknown-no-model"],
)
def test_update_accepts_each_state(payload: dict[str, object]) -> None:
    predictions.PredictionUpdate.model_validate(payload)


@pytest.mark.parametrize(
    "payload",
    [
        _payload(rooms={"kitchen": {"human_count": 0}}),
        _payload(state="empty"),
        _payload(state="unknown"),
        _payload(model_id=None),
        _payload(state="away"),
        _payload(ttl_seconds=0),
        _payload(ttl_seconds=predictions.MAX_TTL_S + 1),
        {k: v for k, v in _payload().items() if k != "state"},
        {k: v for k, v in _payload().items() if k != "ttl_seconds"},
        _payload(extra="field"),
        _payload(rooms={"empty": {"human_count": 1}}),
        _payload(rooms={"x" * 65: {"human_count": 1}}),
        _payload(rooms={"kitchen": {"human_count": 101}}),
        _payload(rooms={f"r{i}": {"human_count": 1} for i in range(257)}),
    ],
    ids=[
        "occupied-with-no-one",
        "empty-with-someone",
        "unknown-with-rooms",
        "occupied-without-model",
        "bad-state",
        "zero-ttl",
        "huge-ttl",
        "no-state",
        "no-ttl",
        "unknown-key",
        "empty-as-room",
        "long-room-name",
        "huge-count",
        "too-many-rooms",
    ],
)
def test_update_rejects_inconsistent_envelopes(payload: dict[str, object]) -> None:
    with pytest.raises(ValidationError):
        predictions.PredictionUpdate.model_validate(payload)


@pytest.mark.asyncio
async def test_get_current_returns_fresh_snapshot() -> None:
    session = FakeSession(execute_results=[FakeExecuteResult(one_value=_row(_payload(), 59))])

    snapshot = await predictions.get_current(session)

    assert snapshot.model_dump(mode="json") == {
        **_payload(),
        "timestamp": "2026-04-18T20:00:00Z",
        "updated_at": "2026-04-18T20:00:00Z",
        "stale": False,
    }


# Verifies GRM-026: a prediction older than its ttl_seconds reads as stale.
@pytest.mark.asyncio
async def test_get_current_marks_an_expired_prediction_stale() -> None:
    session = FakeSession(execute_results=[FakeExecuteResult(one_value=_row(_payload(), 61))])

    snapshot = await predictions.get_current(session)

    assert snapshot.stale is True


@pytest.mark.parametrize(
    ("rooms", "state", "expected_rooms"),
    [
        (
            {"kitchen": {"human_count": 1}, "empty": {"human_count": 0}},
            "occupied",
            {"kitchen": {"human_count": 1}},
        ),
        (
            {"kitchen": {"human_count": 0}, "empty": {"human_count": 1}},
            "empty",
            {"kitchen": {"human_count": 0}},
        ),
        ({"kitchen": {"human_count": 0}}, "unknown", {}),
    ],
    ids=["occupied", "empty-room-voted", "all-zero"],
)
@pytest.mark.asyncio
async def test_get_current_fills_in_a_legacy_row(
    rooms: dict[str, dict[str, int]], state: str, expected_rooms: dict[str, dict[str, int]]
) -> None:
    legacy = {"timestamp": "2026-04-18T20:00:00+00:00", "model_id": 7, "rooms": rooms}
    row = _row(legacy, predictions.LEGACY_TTL_S + 1)
    session = FakeSession(execute_results=[FakeExecuteResult(one_value=row)])

    snapshot = await predictions.get_current(session)

    assert snapshot.state == state
    assert snapshot.model_dump()["rooms"] == expected_rooms
    assert snapshot.ttl_seconds == predictions.LEGACY_TTL_S
    assert snapshot.stale is True


@pytest.mark.asyncio
async def test_get_current_raises_404_when_empty() -> None:
    session = FakeSession(execute_results=[FakeExecuteResult(one_value=None)])

    with pytest.raises(HTTPException, match="No prediction available"):
        await predictions.get_current(session)


@pytest.mark.asyncio
async def test_event_generator_emits_the_snapshot_and_again_when_it_goes_stale(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    factory = FakeSessionFactory(
        [
            FakeSession(execute_results=[FakeExecuteResult(one_value=_row(_payload(), 1))]),
            FakeSession(execute_results=[FakeExecuteResult(one_value=_row(_payload(), 61))]),
        ]
    )
    monkeypatch.setattr(predictions, "get_session_factory", lambda: factory)

    generator = predictions._event_generator()
    try:
        fresh = await anext(generator)
        stale = await anext(generator)
    finally:
        await generator.aclose()

    assert json.loads(fresh.removeprefix("data: "))["stale"] is False
    assert json.loads(stale.removeprefix("data: "))["stale"] is True
