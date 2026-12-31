"""Run one training job in its own process, so that it can be stopped.

Nothing can interrupt a scikit-learn fit from inside the process it runs in.
A separate process can be killed at any point, which frees its memory too. If
the kernel kills only that process for using too much memory, as on Docker,
the daemon is still there to fail the job.
"""

from __future__ import annotations

import asyncio
import os
import signal
import threading
from dataclasses import dataclass
from multiprocessing import get_context, parent_process, set_start_method
from multiprocessing.connection import Connection
from typing import Any

import joblib
from prometheus_client import REGISTRY

from .freki_client import FrekiClient
from .metrics import rows_fetched, training_duration_seconds
from .train import run_job

# Observed at most once per job, in the job's process, then passed to the
# daemon, which is the process Prometheus scrapes.
_JOB_HISTOGRAMS = {
    "nornir_rows_fetched_per_job": rows_fetched,
    "nornir_training_duration_seconds": training_duration_seconds,
}


# How long a process that has closed its end of the pipe gets to exit.
EXIT_GRACE_S = 5.0


class TrainingError(RuntimeError):
    """The job failed, for the reason in the message."""


class ClaimLostError(RuntimeError):
    """The job was stopped because it no longer belongs to this daemon."""


@dataclass(frozen=True)
class TrainedModel:
    """What a successful job produced."""

    model_bytes: bytes
    metrics: dict[str, Any]
    feature_config: dict[str, Any]


@dataclass(frozen=True)
class _Report:
    """What the job's process sends back, once, just before it exits."""

    outcome: TrainedModel | str  # an error message if the job failed
    measurements: dict[str, float]


async def _train(freki_url: str, job: dict[str, Any]) -> TrainedModel:
    # Reading training data needs neither shared secret.
    # joblib's default backend uses one core in a process started by another,
    # and warns about it outside the JSON log.
    with joblib.parallel_config(backend="threading"):
        async with FrekiClient(freki_url) as client:
            return TrainedModel(*await run_job(client=client, job=job))


def _exit_with_daemon() -> None:
    """End this process if the daemon dies, since nothing else would stop it."""
    daemon = parent_process()
    if daemon is not None:
        daemon.join()
        os._exit(1)


def _prepare_process() -> None:
    """Set up a job's process so that it can be killed at any point."""
    # These can reach the whole process group; the daemon decides what stops.
    signal.signal(signal.SIGINT, signal.SIG_IGN)
    signal.signal(signal.SIGTERM, signal.SIG_IGN)
    threading.Thread(target=_exit_with_daemon, daemon=True).start()
    # Nothing here forks. Under "spawn", though, the locks joblib makes for its
    # threads are files in /dev/shm that a killed process never removes. Under
    # "fork" they are unlinked as soon as they are made.
    set_start_method("fork", force=True)


def _run_child(reports: Connection, freki_url: str, job: dict[str, Any]) -> None:
    """Train one job and send a ``_Report``. The job's process runs this."""
    _prepare_process()
    # Importing main sets up this process's JSON logging.
    from . import main  # noqa: F401, PLC0415

    outcome: TrainedModel | str
    try:
        outcome = asyncio.run(_train(freki_url, job))
    except Exception as exc:  # noqa: BLE001 — whatever failed, the daemon reports it
        outcome = str(exc) or type(exc).__name__
    measurements = {
        name: REGISTRY.get_sample_value(f"{name}_sum") or 0.0
        for name in _JOB_HISTOGRAMS
        if REGISTRY.get_sample_value(f"{name}_count")
    }
    reports.send(_Report(outcome, measurements))


def _receive(reports: Connection) -> _Report | None:
    """Wait for the report. None means the process ended without sending one."""
    try:
        return reports.recv()
    except (EOFError, OSError):  # OSError if it died partway through sending
        return None


def _describe_exit(exitcode: int | None) -> str:
    if exitcode == -signal.SIGKILL:
        return (
            "the training process was killed, most likely for using too much memory. "
            "Train on a shorter period, or lower n_estimators or max_depth."
        )
    return f"the training process exited early, with code {exitcode}"


async def run_job_in_process(
    *, freki_url: str, job: dict[str, Any], lost: asyncio.Event, timeout_s: float
) -> TrainedModel:
    """Train a job in a new process, and kill it if it shouldn't go on.

    Raises ``ClaimLostError`` as soon as ``lost`` is set, and
    ``TrainingError`` when the job fails, dies, or takes longer than
    ``timeout_s``. The process is gone by the time this returns or raises.
    """
    # Forking a process that runs threads isn't safe, so start a fresh one.
    context = get_context("spawn")
    reader, writer = context.Pipe(duplex=False)
    process = context.Process(
        target=_run_child, args=(writer, freki_url, job), name=f"job-{job['id']}", daemon=True
    )
    process.start()
    # With this copy closed, the reader sees the end when the process dies.
    writer.close()
    report_task = asyncio.create_task(asyncio.to_thread(_receive, reader))
    lost_task = asyncio.create_task(lost.wait())
    try:
        done, _ = await asyncio.wait(
            {report_task, lost_task}, timeout=timeout_s, return_when=asyncio.FIRST_COMPLETED
        )
    finally:
        lost_task.cancel()
        if report_task.done():
            # It is on its way out. Let it finish, or its exit code would say
            # it was killed.
            await asyncio.to_thread(process.join, EXIT_GRACE_S)
        process.kill()  # does nothing if it already exited
        await asyncio.to_thread(process.join)
        report = await report_task
        reader.close()

    if report is not None:
        for name, value in report.measurements.items():
            _JOB_HISTOGRAMS[name].observe(value)
    if lost.is_set():
        raise ClaimLostError(f"job {job['id']} no longer belongs to this daemon")
    if not done:
        raise TrainingError(
            f"stopped after {timeout_s:g} seconds, the TRAINING_TIMEOUT_S limit. Train on a "
            "shorter period, or lower n_estimators or max_depth."
        )
    if report is None:
        raise TrainingError(_describe_exit(process.exitcode))
    if isinstance(report.outcome, str):
        raise TrainingError(report.outcome)
    return report.outcome
