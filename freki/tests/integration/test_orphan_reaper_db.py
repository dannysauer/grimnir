"""The orphan reaper against a real database (#85)."""

from __future__ import annotations

import httpx
import pytest
import structlog
from csi_models import create_session_factory
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncEngine
from test_training_jobs_db import _queue_job, _register_daemon

from freki import orphan_reaper


@pytest.fixture
def reap(engine: AsyncEngine, monkeypatch: pytest.MonkeyPatch):
    factory = create_session_factory(engine)
    monkeypatch.setattr(orphan_reaper, "get_session_factory", lambda: factory)
    monkeypatch.setattr(orphan_reaper, "ORPHAN_TIMEOUT_S", 60)
    monkeypatch.setattr(orphan_reaper, "MAX_JOB_ATTEMPTS", 3)
    return orphan_reaper._reap_once


async def _claim_and_stall(client: httpx.AsyncClient, engine: AsyncEngine, job_id: int) -> None:
    """Claim a queued job, then age its heartbeat past the timeout."""
    daemon_id = await _register_daemon(client, "nornir")
    claim = await client.post(f"/api/training-jobs/{job_id}/claim", json={"daemon_id": daemon_id})
    assert claim.status_code == 200, claim.text
    async with engine.begin() as conn:
        await conn.execute(
            text(
                "UPDATE training_jobs SET heartbeat_at = now() - interval '1 hour' WHERE id = :id"
            ),
            {"id": job_id},
        )


async def _jobs(engine: AsyncEngine) -> list[tuple[int, str, int, int | None, str | None]]:
    async with engine.connect() as conn:
        rows = await conn.execute(
            text("SELECT id, status, attempt, retry_of, error FROM training_jobs ORDER BY id")
        )
        return [tuple(row) for row in rows]


# Verifies GRM-021 and GRM-048: a job that keeps stalling is retried, then abandoned
# after MAX_JOB_ATTEMPTS runs, with each copy pointing at the job it retries.
async def test_a_job_that_keeps_stalling_is_abandoned_after_the_last_attempt(
    client: httpx.AsyncClient, engine: AsyncEngine, reap
) -> None:
    job_id = await _queue_job(client, engine)

    with structlog.testing.capture_logs() as logs:
        for _ in range(3):
            await _claim_and_stall(client, engine, job_id)
            await reap()
            queued = [row for row in await _jobs(engine) if row[1] == "queued"]
            job_id = queued[0][0] if queued else None
            if job_id is None:
                break

    jobs = await _jobs(engine)
    assert [(status, attempt) for _, status, attempt, _, _ in jobs] == [
        ("failed", 1),
        ("failed", 2),
        ("failed", 3),
    ]
    assert [retry_of for _, _, _, retry_of, _ in jobs] == [None, jobs[0][0], jobs[1][0]]
    assert jobs[2][4] == "daemon heartbeat timeout; gave up after 3 attempts"
    assert jobs[0][4] == "daemon heartbeat timeout"
    abandoned = [e for e in logs if e["event"] == "orphan.jobs_abandoned"]
    assert [e["job_ids"] for e in abandoned] == [[jobs[2][0]]]


# Verifies GRM-048 at the edges: a cap of 1 never retries, and a job already past
# a lowered cap is abandoned rather than retried.
@pytest.mark.parametrize(("max_attempts", "attempt"), [(1, 1), (2, 3)])
async def test_a_job_at_or_past_the_cap_is_not_retried(
    client: httpx.AsyncClient,
    engine: AsyncEngine,
    reap,
    monkeypatch: pytest.MonkeyPatch,
    max_attempts: int,
    attempt: int,
) -> None:
    monkeypatch.setattr(orphan_reaper, "MAX_JOB_ATTEMPTS", max_attempts)
    job_id = await _queue_job(client, engine)
    async with engine.begin() as conn:
        await conn.execute(
            text("UPDATE training_jobs SET attempt = :attempt WHERE id = :id"),
            {"attempt": attempt, "id": job_id},
        )
    await _claim_and_stall(client, engine, job_id)

    await reap()

    assert [(row[1], row[2], row[4]) for row in await _jobs(engine)] == [
        ("failed", attempt, f"daemon heartbeat timeout; gave up after {attempt} attempts")
    ]


# Verifies GRM-021: only a stale heartbeat fails a job.
async def test_a_fresh_job_is_left_alone(
    client: httpx.AsyncClient, engine: AsyncEngine, reap
) -> None:
    job_id = await _queue_job(client, engine)
    daemon_id = await _register_daemon(client, "nornir")
    await client.post(f"/api/training-jobs/{job_id}/claim", json={"daemon_id": daemon_id})

    await reap()

    assert [(row[1], row[2]) for row in await _jobs(engine)] == [("running", 1)]


async def test_the_job_api_shows_the_lineage(
    client: httpx.AsyncClient, engine: AsyncEngine, reap
) -> None:
    job_id = await _queue_job(client, engine)
    await _claim_and_stall(client, engine, job_id)
    await reap()

    response = await client.get("/api/training-jobs", params={"status": "queued"})

    assert response.status_code == 200, response.text
    (copy,) = response.json()
    assert (copy["attempt"], copy["retry_of"]) == (2, job_id)
