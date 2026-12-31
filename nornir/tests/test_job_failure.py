"""Tests for how the Nornir daemon reports a failed job."""

from __future__ import annotations

import asyncio
from typing import Any

import pytest

from nornir import main, train


class _Client:
    def __init__(self) -> None:
        self.failures: list[str] = []

    async def fail_job(self, job_id: int, daemon_id: int, token: str, error: str) -> None:
        self.failures.append(error)


async def test_a_training_data_error_reaches_freki_word_for_word(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def _run_job(**kwargs: Any) -> Any:
        raise train.TrainingDataError("not enough windows: office has 0")

    async def _heartbeat(*args: Any) -> None:
        await args[-1].wait()

    monkeypatch.setattr(main, "run_job_in_process", _run_job)
    monkeypatch.setattr(main, "_periodic_job_heartbeat", _heartbeat)
    client = _Client()

    await asyncio.wait_for(
        main._execute_job(client, {"id": 3, "claim_token": "t"}, daemon_id=1),  # type: ignore[arg-type]
        timeout=5,
    )

    assert client.failures == ["training error: not enough windows: office has 0"]
