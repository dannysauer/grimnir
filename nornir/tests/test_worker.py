"""Training jobs run in a process of their own, which can be stopped (#136)."""

from __future__ import annotations

import asyncio
import json
import multiprocessing
import os
import signal
import subprocess
import sys
import threading
from collections.abc import Callable, Iterator
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from multiprocessing.connection import Connection
from pathlib import Path
from typing import Any

import pytest
from csi_models.features import FEATURE_VERSION
from nornir.worker import ClaimLostError, TrainingError, run_job_in_process
from prometheus_client import REGISTRY

from nornir import main, worker

JOB: dict[str, Any] = {
    "id": 1,
    "claim_token": "t",
    "spec": {
        "rooms": ["kitchen", "office"],
        "time_start": "2026-06-01T00:00:00Z",
        "time_end": "2026-06-01T01:00:00Z",
        "feature_config": {"version": FEATURE_VERSION},
        "hyperparams": {"n_estimators": 5, "window_size": 5},
        "min_windows_per_room": 2,
    },
}


def _rows() -> list[dict[str, Any]]:
    """Two sessions of each room, 15 rows each, two minutes apart."""
    rows = []
    for i, (label, level) in enumerate([("kitchen", 1), ("office", 9)] * 2):
        for n in range(15):
            seconds = i * 120 + n / 10
            rows.append(
                {
                    "time": f"2026-06-01T00:{int(seconds // 60):02}:{seconds % 60:09.6f}+00:00",
                    "receiver_id": 1,
                    "bandwidth": 20,
                    "amplitude": [level + n / 100, level - n / 100],
                    "phase": None,
                    "label": label,
                }
            )
    return rows


@pytest.fixture
def freki() -> Iterator[Callable[[list[dict[str, Any]]], str]]:
    """Start a stand-in for Freki that serves one page of training data."""
    servers: list[ThreadingHTTPServer] = []

    def _serve(rows: list[dict[str, Any]]) -> str:
        body = json.dumps({"rows": rows, "next_cursor": None}).encode()

        class _Handler(BaseHTTPRequestHandler):
            def do_GET(self) -> None:  # noqa: N802
                self.send_response(200)
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def log_message(self, *_args: Any) -> None:
                pass

        server = ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        servers.append(server)
        return f"http://127.0.0.1:{server.server_port}"

    yield _serve
    for server in servers:
        server.shutdown()
        server.server_close()


def _busy_child(reports: Connection, freki_url: str, job: dict[str, Any]) -> None:
    """Stand in for a long fit: holds a lock, as joblib does, and never yields."""
    worker._prepare_process()
    lock = multiprocessing.Lock()  # noqa: F841
    Path(job["started"]).write_text(str(os.getpid()))
    while True:
        pass


def _oom_child(reports: Connection, freki_url: str, job: dict[str, Any]) -> None:
    os.kill(os.getpid(), signal.SIGKILL)


def _raising_child(reports: Connection, freki_url: str, job: dict[str, Any]) -> None:
    raise RuntimeError("outside the job's own error handling")


def _exiting_child(reports: Connection, freki_url: str, job: dict[str, Any]) -> None:
    os._exit(3)


async def _run(
    freki_url: str = "http://127.0.0.1:1",
    lost: asyncio.Event | None = None,
    timeout_s: float = 60,
    job: dict[str, Any] = JOB,
) -> worker.TrainedModel:
    try:
        return await run_job_in_process(
            freki_url=freki_url, job=job, lost=lost or asyncio.Event(), timeout_s=timeout_s
        )
    finally:
        assert multiprocessing.active_children() == []


def _run_as_daemon(job: dict[str, Any]) -> None:
    """Stand in for the daemon, in a process of its own that can be killed."""
    worker._run_child = _busy_child
    asyncio.run(_run(job=job))


def _is_running(pid: int) -> bool:
    try:
        # A killed process stays a zombie until whoever inherited it reaps it.
        return Path(f"/proc/{pid}/stat").read_text().rpartition(")")[2].split()[0] != "Z"
    except FileNotFoundError:
        return False


async def _until(condition: Callable[[], bool], timeout_s: float = 30) -> None:
    async with asyncio.timeout(timeout_s):
        while not condition():
            await asyncio.sleep(0.05)


@pytest.fixture
def busy_job(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> dict[str, Any]:
    """A job whose process writes its pid to ``started``, then never ends."""
    monkeypatch.setattr(worker, "_run_child", _busy_child)
    return {**JOB, "started": str(tmp_path / "started")}


def _started(job: dict[str, Any]) -> bool:
    path = Path(job["started"])
    return path.exists() and path.read_text() != ""


def _count(name: str) -> float:
    return REGISTRY.get_sample_value(f"{name}_count") or 0.0


async def test_a_job_trains_in_its_process_and_its_metrics_reach_the_daemon(
    freki: Callable[[list[dict[str, Any]]], str],
) -> None:
    before = {name: _count(name) for name in worker._JOB_HISTOGRAMS}
    rows_before = REGISTRY.get_sample_value("nornir_rows_fetched_per_job_sum") or 0.0

    trained = await _run(freki(_rows()))

    assert trained.model_bytes
    assert trained.metrics["classes"] == ["kitchen", "office"]
    assert trained.metrics["dataset"]["rows_fetched"] == 60
    assert trained.feature_config["version"] == FEATURE_VERSION
    assert {name: _count(name) for name in before} == {n: c + 1 for n, c in before.items()}
    rows_after = REGISTRY.get_sample_value("nornir_rows_fetched_per_job_sum")
    assert rows_after == rows_before + 60


async def test_a_failed_job_keeps_its_message_and_counts_its_rows(
    freki: Callable[[list[dict[str, Any]]], str],
) -> None:
    before = {name: _count(name) for name in worker._JOB_HISTOGRAMS}

    with pytest.raises(TrainingError, match="office has 0"):
        await _run(freki([r for r in _rows() if r["label"] == "kitchen"]))

    assert _count("nornir_rows_fetched_per_job") == before["nornir_rows_fetched_per_job"] + 1
    fits = "nornir_training_duration_seconds"
    assert _count(fits) == before[fits]


# Verifies GRM-051: a fit that never yields still stops at once.
async def test_a_lost_claim_kills_a_busy_fit(busy_job: dict[str, Any]) -> None:
    shared_memory = set(Path("/dev/shm").iterdir())
    lost = asyncio.Event()
    run = asyncio.create_task(_run(lost=lost, job=busy_job))
    await _until(lambda: _started(busy_job))

    lost.set()
    with pytest.raises(ClaimLostError):
        await asyncio.wait_for(run, timeout=5)

    assert set(Path("/dev/shm").iterdir()) <= shared_memory  # nothing left behind


# Verifies GRM-051.
async def test_a_job_over_the_time_limit_is_killed(busy_job: dict[str, Any]) -> None:
    with pytest.raises(TrainingError, match="stopped after 6 seconds"):
        await asyncio.wait_for(_run(timeout_s=6, job=busy_job), timeout=30)

    assert _started(busy_job)


@pytest.mark.parametrize(
    ("child", "message"),
    [
        (_oom_child, "most likely for using too much memory"),
        (_exiting_child, "with code 3"),
        (_raising_child, "with code 1"),
    ],
)
async def test_a_process_that_dies_fails_the_job(
    monkeypatch: pytest.MonkeyPatch, child: Callable[..., None], message: str
) -> None:
    monkeypatch.setattr(worker, "_run_child", child)

    with pytest.raises(TrainingError, match=message):
        await _run()


async def test_cancelling_the_daemon_task_kills_the_process(busy_job: dict[str, Any]) -> None:
    run = asyncio.create_task(_run(job=busy_job))
    await _until(lambda: _started(busy_job))

    run.cancel()

    with pytest.raises(asyncio.CancelledError):
        await asyncio.wait_for(run, timeout=5)


async def test_the_process_ends_when_the_daemon_is_killed(busy_job: dict[str, Any]) -> None:
    daemon = multiprocessing.get_context("spawn").Process(target=_run_as_daemon, args=(busy_job,))
    daemon.start()
    await _until(lambda: _started(busy_job))
    pid = int(Path(busy_job["started"]).read_text())

    daemon.kill()
    await asyncio.to_thread(daemon.join)

    await _until(lambda: not _is_running(pid))


async def test_scoring_logs_no_joblib_warning(
    freki: Callable[[list[dict[str, Any]]], str], capfd: pytest.CaptureFixture[str]
) -> None:
    await _run(freki(_rows()))

    assert "UserWarning" not in capfd.readouterr().err


# Verifies GRM-051 from the heartbeat on: a cancelled job stops training,
# uploads nothing, and isn't reported as failed.
async def test_a_409_heartbeat_stops_the_job(
    monkeypatch: pytest.MonkeyPatch, busy_job: dict[str, Any]
) -> None:
    class _Client:
        def __getattr__(self, name: str) -> Any:
            raise AssertionError(f"unexpected call to {name}")

        async def heartbeat_job(self, *_args: Any) -> None:
            if not _started(busy_job):
                return
            raise main.FrekiError("POST", "/hb", 409, "")

    monkeypatch.setattr(main, "JOB_HEARTBEAT_S", 0.2)
    before = main.jobs_failed.labels(stage="claim_lost")._value.get()

    await asyncio.wait_for(main._execute_job(_Client(), busy_job, daemon_id=7), timeout=30)  # type: ignore[arg-type]

    assert main.jobs_failed.labels(stage="claim_lost")._value.get() == before + 1
    assert multiprocessing.active_children() == []


@pytest.mark.parametrize("value", ["0", "-1", "nan", "inf", "soon"])
def test_a_time_limit_that_makes_no_sense_stops_nornir_from_starting(value: str) -> None:
    result = subprocess.run(
        [sys.executable, "-c", "import nornir.main"],
        env={**os.environ, "PYTHONPATH": os.pathsep.join(sys.path), "TRAINING_TIMEOUT_S": value},
        capture_output=True,
        text=True,
        check=False,
    )

    assert result.returncode == 1
    assert "ValueError" in result.stderr
