"""Prediction routes against a real database."""

from __future__ import annotations

import httpx
import pytest
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncEngine

from freki import ml_auth

CONTROL_SECRET = "control-secret"  # pragma: allowlist secret

ENVELOPE = {
    "timestamp": "2026-12-16T12:00:00+00:00",
    "model_id": 3,
    "state": "empty",
    "rooms": {"kitchen": {"human_count": 0}, "office": {"human_count": 0}},
    "ttl_seconds": 60,
}


# Verifies GRM-026 against the database clock: a prediction is current until
# it is older than its ttl_seconds, and stale after.
async def test_prediction_goes_stale_after_its_ttl(
    client: httpx.AsyncClient, engine: AsyncEngine
) -> None:
    response = await client.put("/api/predictions/current", json=ENVELOPE)
    assert response.status_code == 204, response.text

    response = await client.get("/api/predictions/current")
    assert response.status_code == 200
    body = response.json()
    assert body["state"] == "empty"
    assert body["rooms"] == ENVELOPE["rooms"]
    assert body["stale"] is False

    async with engine.begin() as conn:
        await conn.execute(
            text("UPDATE current_predictions SET updated_at = now() - interval '61 seconds'")
        )

    response = await client.get("/api/predictions/current")
    assert response.json()["stale"] is True


async def test_republishing_refreshes_a_stale_prediction(
    client: httpx.AsyncClient, engine: AsyncEngine
) -> None:
    await client.put("/api/predictions/current", json=ENVELOPE)
    async with engine.begin() as conn:
        await conn.execute(
            text("UPDATE current_predictions SET updated_at = now() - interval '1 hour'")
        )

    await client.put("/api/predictions/current", json={**ENVELOPE, "state": "unknown", "rooms": {}})

    body = (await client.get("/api/predictions/current")).json()
    assert body["state"] == "unknown"
    assert body["stale"] is False


async def test_an_inconsistent_envelope_is_refused_and_changes_nothing(
    client: httpx.AsyncClient,
) -> None:
    await client.put("/api/predictions/current", json=ENVELOPE)

    response = await client.put(
        "/api/predictions/current",
        json={**ENVELOPE, "rooms": {"empty": {"human_count": 1}}},
    )

    assert response.status_code == 422
    body = (await client.get("/api/predictions/current")).json()
    assert body["rooms"] == ENVELOPE["rooms"]
    assert body["updated_at"].endswith("Z")


# Verifies GRM-031: with the control secret set, only a publish that carries it
# changes the current prediction.
async def test_a_publish_needs_the_control_secret_when_one_is_set(
    client: httpx.AsyncClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(ml_auth, "ML_CONTROL_SHARED_SECRET", CONTROL_SECRET)

    for headers in ({}, {ml_auth.ML_CONTROL_SECRET_HEADER: "wrong"}):  # pragma: allowlist secret
        refused = await client.put("/api/predictions/current", json=ENVELOPE, headers=headers)
        assert refused.status_code == 401
    assert (await client.get("/api/predictions/current")).status_code == 404

    accepted = await client.put(
        "/api/predictions/current",
        json=ENVELOPE,
        headers={ml_auth.ML_CONTROL_SECRET_HEADER: CONTROL_SECRET},
    )
    assert accepted.status_code == 204, accepted.text
    assert (await client.get("/api/predictions/current")).json()["state"] == "empty"
