"""A training job's model upload against a real database (#106)."""

from __future__ import annotations

import json

import httpx
import pytest
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncEngine
from test_training_jobs_db import _queue_job, _register_daemon

from freki import ml_auth, orphan_reaper


async def _claimed_job(client: httpx.AsyncClient, engine: AsyncEngine) -> tuple[int, int, str]:
    daemon_id = await _register_daemon(client, "nornir")
    job_id = await _queue_job(client, engine)
    claim = await client.post(f"/api/training-jobs/{job_id}/claim", json={"daemon_id": daemon_id})
    assert claim.status_code == 200, claim.text
    return job_id, daemon_id, claim.json()["claim_token"]


async def _upload(
    client: httpx.AsyncClient, headers: dict[str, str] | None = None, **fields: object
) -> httpx.Response:
    form = {
        "name": "m",
        "metrics": "{}",
        "feature_config": json.dumps({"version": 1}),
        **{key: str(value) for key, value in fields.items()},
    }
    return await client.post(
        "/api/models",
        data=form,
        headers=headers,
        files={"model_data": ("m.joblib", b"x", "application/octet-stream")},
    )


async def _model_count(engine: AsyncEngine) -> int:
    async with engine.connect() as conn:
        return (await conn.execute(text("SELECT count(*) FROM trained_models"))).scalar_one()


async def _job_status(engine: AsyncEngine, job_id: int) -> str:
    async with engine.connect() as conn:
        return (
            await conn.execute(
                text("SELECT status FROM training_jobs WHERE id = :id"), {"id": job_id}
            )
        ).scalar_one()


# Verifies GRM-047: the upload stores the model and completes the job together.
async def test_an_upload_under_the_claim_completes_the_job(
    client: httpx.AsyncClient, engine: AsyncEngine
) -> None:
    job_id, daemon_id, token = await _claimed_job(client, engine)

    response = await _upload(client, training_job_id=job_id, daemon_id=daemon_id, claim_token=token)

    assert response.status_code == 201, response.text
    assert response.json()["training_job_id"] == job_id
    assert await _job_status(engine, job_id) == "complete"
    # The claim is spent: a second upload under it is refused.
    again = await _upload(client, training_job_id=job_id, daemon_id=daemon_id, claim_token=token)
    assert again.status_code == 409
    assert await _model_count(engine) == 1


# Verifies GRM-047: cancelling a running job leaves no model for it.
async def test_a_cancelled_job_cannot_upload(
    client: httpx.AsyncClient, engine: AsyncEngine
) -> None:
    job_id, daemon_id, token = await _claimed_job(client, engine)
    assert (await client.post(f"/api/training-jobs/{job_id}/cancel")).status_code == 200

    response = await _upload(client, training_job_id=job_id, daemon_id=daemon_id, claim_token=token)

    assert response.status_code == 409
    assert await _model_count(engine) == 0
    assert await _job_status(engine, job_id) == "cancelled"


# Verifies GRM-047: once the reaper has failed and requeued a job, the
# original run can't upload.
async def test_a_reaped_jobs_original_run_cannot_upload(
    client: httpx.AsyncClient, engine: AsyncEngine
) -> None:
    job_id, daemon_id, token = await _claimed_job(client, engine)
    async with engine.begin() as conn:
        await conn.execute(
            text(
                "UPDATE training_jobs SET heartbeat_at = now() - interval '1 hour' WHERE id = :id"
            ),
            {"id": job_id},
        )
        await conn.execute(orphan_reaper._REAP_SQL, {"timeout": 60, "max_attempts": 3})

    response = await _upload(client, training_job_id=job_id, daemon_id=daemon_id, claim_token=token)

    assert response.status_code == 409
    assert await _model_count(engine) == 0


async def test_a_wrong_claim_is_refused(client: httpx.AsyncClient, engine: AsyncEngine) -> None:
    job_id, daemon_id, token = await _claimed_job(client, engine)

    for daemon, claim in ((daemon_id, "x" * 16), (daemon_id + 1, token)):
        response = await _upload(
            client, training_job_id=job_id, daemon_id=daemon, claim_token=claim
        )
        assert response.status_code == 409, response.text

    assert await _model_count(engine) == 0
    assert await _job_status(engine, job_id) == "running"


async def test_a_job_upload_without_its_claim_is_422(
    client: httpx.AsyncClient, engine: AsyncEngine
) -> None:
    job_id, daemon_id, _ = await _claimed_job(client, engine)

    assert (await _upload(client, training_job_id=job_id)).status_code == 422
    assert (await _upload(client, training_job_id=job_id, daemon_id=daemon_id)).status_code == 422
    assert (await _upload(client, daemon_id=daemon_id, claim_token="x" * 16)).status_code == 422
    assert await _model_count(engine) == 0


async def test_a_manual_upload_needs_no_job(client: httpx.AsyncClient) -> None:
    response = await _upload(client)

    assert response.status_code == 201, response.text
    assert response.json()["training_job_id"] is None


# Verifies GRM-031: completing a job through its upload is a control call.
async def test_a_job_upload_needs_the_control_secret_when_one_is_set(
    client: httpx.AsyncClient, engine: AsyncEngine, monkeypatch: pytest.MonkeyPatch
) -> None:
    job_id, daemon_id, token = await _claimed_job(client, engine)
    monkeypatch.setattr(
        ml_auth, "ML_CONTROL_SHARED_SECRET", "control-secret"
    )  # pragma: allowlist secret

    refused = await _upload(client, training_job_id=job_id, daemon_id=daemon_id, claim_token=token)
    assert refused.status_code == 401
    assert await _job_status(engine, job_id) == "running"

    accepted = await _upload(
        client,
        headers={ml_auth.ML_CONTROL_SECRET_HEADER: "control-secret"},  # pragma: allowlist secret
        training_job_id=job_id,
        daemon_id=daemon_id,
        claim_token=token,
    )
    assert accepted.status_code == 201, accepted.text


# Verifies GRM-047: a model that can't be stored leaves the job running.
async def test_a_failed_insert_leaves_the_job_running(
    client: httpx.AsyncClient, engine: AsyncEngine
) -> None:
    job_id, daemon_id, token = await _claimed_job(client, engine)

    # PostgreSQL refuses a NUL character in JSONB, after the job row is updated.
    try:
        response = await _upload(
            client,
            metrics='{"note": "\\u0000"}',
            training_job_id=job_id,
            daemon_id=daemon_id,
            claim_token=token,
        )
    except Exception:  # noqa: BLE001 — the test client may re-raise the server error
        pass
    else:
        assert response.status_code == 500, response.text

    assert await _model_count(engine) == 0
    assert await _job_status(engine, job_id) == "running"
