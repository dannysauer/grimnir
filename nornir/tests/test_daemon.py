"""The Nornir daemon keeps running through Freki outages and lost claims (#109)."""

from __future__ import annotations

import asyncio
from typing import Any

import httpx
import pytest
import structlog
from nornir.freki_client import FrekiClient, FrekiError
from nornir.worker import ClaimLostError, TrainedModel

from nornir import main


class _Client:
    """Fails each call while ``outages`` lasts, then answers."""

    def __init__(
        self,
        outages: int = 0,
        heartbeat_status: int | None = None,
        lost_after: int | None = None,
        upload_status: int | None = None,
        upload_unanswered: bool = False,
        fail_status: int | None = None,
    ) -> None:
        self.outages = outages
        self.heartbeat_status = heartbeat_status
        self.lost_after = lost_after  # heartbeats answered before a 409
        self.registrations = 0
        self.heartbeats = 0
        self.uploads: list[dict[str, Any]] = []
        self.upload_status = upload_status
        self.upload_unanswered = upload_unanswered
        self.fail_status = fail_status
        self.failures: list[str] = []

    async def heartbeat_daemon(self, **kwargs: Any) -> dict[str, Any]:
        self.registrations += 1
        if self.outages:
            self.outages -= 1
            raise FrekiError("POST", "/api/training-daemons/heartbeat", None, "ConnectError")
        return {"id": 7}

    async def heartbeat_job(self, job_id: int, daemon_id: int, token: str) -> None:
        self.heartbeats += 1
        if self.lost_after is not None and self.heartbeats > self.lost_after:
            raise FrekiError("POST", "/hb", 409, "")
        if self.heartbeat_status is not None or self.heartbeats <= self.outages:
            raise FrekiError("POST", "/hb", self.heartbeat_status, "")

    async def upload_model(self, **kwargs: Any) -> dict[str, Any]:
        self.uploads.append(kwargs)
        if self.upload_unanswered:
            raise FrekiError("POST", "/api/models", None, "ReadTimeout")
        if self.upload_status is not None:
            raise FrekiError("POST", "/api/models", self.upload_status, "")
        return {"id": 1}

    async def fail_job(self, job_id: int, daemon_id: int, token: str, error: str) -> None:
        self.failures.append(error)
        if self.fail_status is not None:
            raise FrekiError("POST", "/fail", self.fail_status, "")


def _real_client(handler: Any) -> FrekiClient:
    return FrekiClient(
        base_url="http://freki.test",
        retry_delays_s=(0, 0, 0),
        transport=httpx.MockTransport(handler),
    )


# Verifies GRM-045.
async def test_registration_retries_until_freki_answers(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(main, "POLL_INTERVAL_S", 0.01)
    client = _Client(outages=3)

    daemon_id = await asyncio.wait_for(
        main._register_until_ready(client, asyncio.Event()),  # type: ignore[arg-type]
        timeout=5,
    )

    assert daemon_id == 7
    assert client.registrations == 4


async def test_registration_gives_up_when_stopped(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(main, "POLL_INTERVAL_S", 0.01)
    stop = asyncio.Event()
    stop.set()

    assert await main._register_until_ready(_Client(outages=99), stop) is None  # type: ignore[arg-type]


async def _beat(client: _Client, until: int) -> asyncio.Event:
    lost, stop = asyncio.Event(), asyncio.Event()
    task = asyncio.create_task(
        main._periodic_job_heartbeat(client, 1, 7, "token", lost, stop)  # type: ignore[arg-type]
    )
    for _ in range(500):
        if client.heartbeats >= until or task.done():
            break
        await asyncio.sleep(0.01)
    stop.set()
    await asyncio.wait_for(task, timeout=5)
    return lost


async def test_a_heartbeat_timeout_does_not_end_the_heartbeats(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(main, "JOB_HEARTBEAT_S", 0.01)
    client = _Client(outages=2)

    lost = await _beat(client, until=4)

    assert client.heartbeats >= 4  # two failures, then it kept going
    assert not lost.is_set()


async def test_a_409_marks_the_claim_lost_and_stops_the_heartbeats(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(main, "JOB_HEARTBEAT_S", 0.01)
    client = _Client(heartbeat_status=409)

    lost = await _beat(client, until=5)

    assert lost.is_set()
    assert client.heartbeats == 1


# Verifies GRM-045.
async def test_a_job_whose_claim_was_lost_uploads_nothing(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(main, "JOB_HEARTBEAT_S", 0.01)

    async def _slow_run_job(**kwargs: Any) -> TrainedModel:
        await asyncio.sleep(0.2)  # long enough for a heartbeat to get 409
        return TrainedModel(b"model", {"accuracy": None}, {"version": 1})

    monkeypatch.setattr(main, "run_job_in_process", _slow_run_job)
    client = _Client(heartbeat_status=409)

    await asyncio.wait_for(
        main._execute_job(client, {"id": 1, "claim_token": "t"}, daemon_id=7),  # type: ignore[arg-type]
        timeout=5,
    )

    assert client.uploads == []


# Verifies GRM-045, through the real client: a refused connection reaches
# the registration loop as FrekiError, and the loop keeps trying.
async def test_registration_survives_refused_connections_end_to_end(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(main, "POLL_INTERVAL_S", 0.01)
    calls = 0

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal calls
        calls += 1
        if calls <= 6:  # the first loop's four tries, and two more
            raise httpx.ConnectError("connection refused")
        return httpx.Response(200, json={"id": 9})

    async with _real_client(handler) as client:
        daemon_id = await asyncio.wait_for(
            main._register_until_ready(client, asyncio.Event()), timeout=5
        )

    assert daemon_id == 9
    assert calls == 7


async def test_a_heartbeat_timeout_does_not_end_the_heartbeats_end_to_end(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(main, "JOB_HEARTBEAT_S", 0.01)
    calls = 0

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal calls
        calls += 1
        if calls <= 2:
            raise httpx.ReadTimeout("timed out")
        return httpx.Response(200, json={})

    lost, stop = asyncio.Event(), asyncio.Event()
    async with _real_client(handler) as client:
        task = asyncio.create_task(main._periodic_job_heartbeat(client, 1, 7, "t", lost, stop))
        for _ in range(500):
            if calls >= 4:
                break
            await asyncio.sleep(0.01)
        stop.set()
        await asyncio.wait_for(task, timeout=5)

    assert calls >= 4
    assert not lost.is_set()


async def test_a_cancel_near_the_end_of_the_fit_is_seen_before_upload(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(main, "JOB_HEARTBEAT_S", 60)  # no periodic beat in time

    async def _run_job(**kwargs: Any) -> TrainedModel:
        return TrainedModel(b"model", {"accuracy": None}, {"version": 1})

    monkeypatch.setattr(main, "run_job_in_process", _run_job)
    client = _Client(lost_after=0)

    await main._execute_job(client, {"id": 1, "claim_token": "t"}, daemon_id=7)  # type: ignore[arg-type]

    assert client.heartbeats == 1
    assert client.uploads == []


async def test_a_job_stopped_for_a_lost_claim_is_not_reported(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(main, "JOB_HEARTBEAT_S", 0.01)

    async def _stopped_run_job(**kwargs: Any) -> Any:
        await kwargs["lost"].wait()
        raise ClaimLostError("job 1")

    monkeypatch.setattr(main, "run_job_in_process", _stopped_run_job)
    client = _Client(heartbeat_status=409)

    await asyncio.wait_for(
        main._execute_job(client, {"id": 1, "claim_token": "t"}, daemon_id=7),  # type: ignore[arg-type]
        timeout=5,
    )

    assert client.failures == []


async def _run_quick_job(monkeypatch: pytest.MonkeyPatch, client: _Client) -> None:
    monkeypatch.setattr(main, "JOB_HEARTBEAT_S", 60)

    async def _run_job(**kwargs: Any) -> TrainedModel:
        return TrainedModel(b"model", {"accuracy": None}, {"version": 1})

    monkeypatch.setattr(main, "run_job_in_process", _run_job)
    await main._execute_job(client, {"id": 1, "claim_token": "t"}, daemon_id=7)  # type: ignore[arg-type]


# The upload carries the claim, and it is the only report (#106).
async def test_the_upload_carries_the_claim(monkeypatch: pytest.MonkeyPatch) -> None:
    client = _Client()

    await _run_quick_job(monkeypatch, client)

    assert [(u["training_job_id"], u["daemon_id"], u["claim_token"]) for u in client.uploads] == [
        (1, 7, "t")
    ]
    assert client.failures == []


async def test_an_upload_refused_with_409_is_not_reported_as_a_failure(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    client = _Client(upload_status=409)
    before = main.jobs_failed.labels(stage="claim_lost")._value.get()

    await _run_quick_job(monkeypatch, client)

    assert len(client.uploads) == 1
    assert client.failures == []
    assert main.jobs_failed.labels(stage="claim_lost")._value.get() == before + 1


async def test_an_upload_that_fails_otherwise_fails_the_job(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    client = _Client(upload_status=500)

    await _run_quick_job(monkeypatch, client)

    assert len(client.failures) == 1
    assert client.failures[0].startswith("model upload error")


def _failed(stage: str) -> float:
    return main.jobs_failed.labels(stage=stage)._value.get()


async def test_an_unanswered_upload_of_a_finished_job_counts_no_failure(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Freki may have stored the model and completed the job before the
    # response was lost, so the job's 409 on the failure report isn't a failure.
    client = _Client(upload_unanswered=True, fail_status=409)
    before = {stage: _failed(stage) for stage in ("upload", "report", "claim_lost")}

    with structlog.testing.capture_logs() as logs:
        await _run_quick_job(monkeypatch, client)

    assert {stage: _failed(stage) for stage in before} == before
    assert "job.upload_unconfirmed" in [entry["event"] for entry in logs]


async def test_an_unanswered_upload_of_a_running_job_fails_it(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    client = _Client(upload_unanswered=True)
    before = _failed("upload")

    await _run_quick_job(monkeypatch, client)

    assert len(client.failures) == 1
    assert _failed("upload") == before + 1


async def test_an_upload_failure_on_a_job_cancelled_meanwhile_is_claim_lost(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    client = _Client(upload_status=500, fail_status=409)
    before = {stage: _failed(stage) for stage in ("upload", "report", "claim_lost")}

    await _run_quick_job(monkeypatch, client)

    assert _failed("claim_lost") == before["claim_lost"] + 1
    assert (_failed("upload"), _failed("report")) == (before["upload"], before["report"])


async def test_an_upload_failure_that_cannot_be_reported_counts_both(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    client = _Client(upload_status=500, fail_status=503)
    before = {stage: _failed(stage) for stage in ("upload", "report")}

    await _run_quick_job(monkeypatch, client)

    assert _failed("upload") == before["upload"] + 1
    assert _failed("report") == before["report"] + 1
