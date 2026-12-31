"""Prediction routes against a real database."""

from __future__ import annotations

import httpx
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncEngine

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
