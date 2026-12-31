"""
main.py — Nornir training daemon.

Startup sequence:
  1. Configure structlog (JSON).
  2. Start Prometheus HTTP server on ``METRICS_PORT``.
  3. Register with Freki via ``/api/training-daemons/heartbeat``.
  4. Enter the claim-loop: poll queued jobs, race to claim, train in a
     separate process, then upload, which completes the job, or report a
     failure. Heartbeat the daemon row every ``DAEMON_HEARTBEAT_S`` seconds
     and the job row every ``JOB_HEARTBEAT_S`` seconds while a job is running,
     and stop training if the job is no longer ours.

Environment variables:
  FREKI_URL                base URL for Freki (default http://freki:8000)
  DAEMON_NAME              unique daemon name (default socket.gethostname())
  DAEMON_HOST              human-readable host label (default DAEMON_NAME)
  POLL_INTERVAL_S          how often to scan for queued jobs (default 10)
  DAEMON_HEARTBEAT_S       daemon-row heartbeat cadence (default 30)
  JOB_HEARTBEAT_S          job-row heartbeat cadence (default 15)
  TRAINING_TIMEOUT_S       longest a job may train, fetching included (default 7200)
  METRICS_PORT             Prometheus port, 0 to disable (default 8001)
  LOG_LEVEL                debug | info | warning | error (default info)
  ML_CONTROL_SHARED_SECRET shared secret sent on daemon/job ML control writes
  MODEL_UPLOAD_SHARED_SECRET shared secret sent on POST /api/models when set

The training target is the ``label`` column on ``training_samples`` (room
name). Per issue #14, ``labels.occupants`` is out of scope for v1; Völva
maps the predicted room to ``{room: {human_count: 1}}`` downstream.
"""

from __future__ import annotations

import asyncio
import logging
import os
import signal
import socket

import structlog
from prometheus_client import start_http_server

from .freki_client import FrekiClient, FrekiError
from .metrics import jobs_claimed, jobs_completed, jobs_failed, queue_depth
from .worker import ClaimLostError, run_job_in_process

# ── Config ────────────────────────────────────────────────────────────────────

FREKI_URL = os.environ.get("FREKI_URL", "http://freki:8000")
DAEMON_NAME = os.environ.get("DAEMON_NAME", socket.gethostname())
DAEMON_HOST = os.environ.get("DAEMON_HOST", DAEMON_NAME)
POLL_INTERVAL_S = float(os.environ.get("POLL_INTERVAL_S", "10"))
DAEMON_HEARTBEAT_S = float(os.environ.get("DAEMON_HEARTBEAT_S", "30"))
JOB_HEARTBEAT_S = float(os.environ.get("JOB_HEARTBEAT_S", "15"))
TRAINING_TIMEOUT_S = float(os.environ.get("TRAINING_TIMEOUT_S", "7200"))
if not 0 < TRAINING_TIMEOUT_S < float("inf"):
    raise ValueError("TRAINING_TIMEOUT_S must be a finite number of seconds above 0")
METRICS_PORT = int(os.environ.get("METRICS_PORT", "8001"))
LOG_LEVEL = os.environ.get("LOG_LEVEL", "info").upper()
ML_CONTROL_SHARED_SECRET = os.environ.get("ML_CONTROL_SHARED_SECRET", "")
MODEL_UPLOAD_SHARED_SECRET = os.environ.get("MODEL_UPLOAD_SHARED_SECRET", "")

CAPABILITIES = {
    "model_types": ["random_forest"],
    "max_rooms": 32,
}

_log_level_int = getattr(logging, LOG_LEVEL, logging.INFO)
_shared_processors = [
    structlog.contextvars.merge_contextvars,
    structlog.stdlib.add_log_level,
    structlog.stdlib.add_logger_name,
    structlog.processors.StackInfoRenderer(),
    structlog.processors.TimeStamper(fmt="iso"),
    structlog.processors.ExceptionRenderer(),
]
structlog.configure(
    processors=[
        *_shared_processors,
        structlog.stdlib.ProcessorFormatter.wrap_for_formatter,
    ],
    logger_factory=structlog.stdlib.LoggerFactory(),
    wrapper_class=structlog.make_filtering_bound_logger(_log_level_int),
    context_class=dict,
    cache_logger_on_first_use=True,
)
_handler = logging.StreamHandler()
_handler.setFormatter(
    structlog.stdlib.ProcessorFormatter(
        processor=structlog.processors.JSONRenderer(),
        foreign_pre_chain=_shared_processors,
    )
)
logging.root.handlers = [_handler]
logging.root.setLevel(_log_level_int)
log = structlog.get_logger(__name__)


# ── Helpers ───────────────────────────────────────────────────────────────────


def _local_ip() -> str | None:
    try:
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as s:
            s.connect(("8.8.8.8", 53))
            return s.getsockname()[0]
    except OSError:
        return None


async def _periodic_job_heartbeat(
    client: FrekiClient,
    job_id: int,
    daemon_id: int,
    claim_token: str,
    lost: asyncio.Event,
    stop: asyncio.Event,
) -> None:
    """Ping Freki every JOB_HEARTBEAT_S while a job is training.

    A ``409`` means the job is no longer this daemon's: it was cancelled, or
    Freki's reaper failed it and queued a copy. That sets ``lost`` and ends
    the heartbeats. Any other failure is logged, and the next beat tries
    again.
    """
    while not stop.is_set():
        try:
            await asyncio.wait_for(stop.wait(), timeout=JOB_HEARTBEAT_S)
            return
        except TimeoutError:
            try:
                await client.heartbeat_job(job_id, daemon_id, claim_token)
            except FrekiError as exc:
                if exc.status == 409:
                    log.warning("job.claim_lost", job_id=job_id, error=str(exc))
                    lost.set()
                    return
                log.warning("job.heartbeat_failed", job_id=job_id, error=str(exc))


async def _register_daemon(client: FrekiClient) -> int:
    daemon = await client.heartbeat_daemon(
        name=DAEMON_NAME,
        host=DAEMON_HOST,
        ip_address=_local_ip(),
        capabilities=CAPABILITIES,
    )
    log.info("daemon.registered", daemon_id=daemon["id"], name=DAEMON_NAME)
    return daemon["id"]


async def _register_until_ready(client: FrekiClient, stop: asyncio.Event) -> int | None:
    """Register every POLL_INTERVAL_S until Freki answers, or until stopped.

    Returns the daemon id, or None if ``stop`` was set first.
    """
    while not stop.is_set():
        try:
            return await _register_daemon(client)
        except FrekiError as exc:
            log.warning("daemon.registration_failed", error=str(exc))
        try:
            await asyncio.wait_for(stop.wait(), timeout=POLL_INTERVAL_S)
        except TimeoutError:
            continue
    return None


async def _report_upload_failure(
    client: FrekiClient, job_id: int, daemon_id: int, claim_token: str, exc: FrekiError
) -> None:
    """Fail a job whose upload failed, unless the job is no longer ours."""
    try:
        await client.fail_job(job_id, daemon_id, claim_token, f"model upload error: {exc}")
    except FrekiError as report_exc:
        if report_exc.status == 409 and exc.status is None:
            # The upload got no response, and the job isn't running any more:
            # Freki may have stored the model and completed the job before the
            # response was lost, or the job was cancelled or reaped meanwhile.
            log.warning("job.upload_unconfirmed", job_id=job_id, error=str(exc))
            return
        if report_exc.status == 409:
            jobs_failed.labels(stage="claim_lost").inc()
            log.warning("job.result_discarded", job_id=job_id, error=str(exc))
            return
        log.error("job.upload_failed", job_id=job_id, error=str(exc))
        jobs_failed.labels(stage="upload").inc()
        jobs_failed.labels(stage="report").inc()
        log.error("job.fail_report_failed", job_id=job_id, error=str(report_exc))
        return
    log.error("job.upload_failed", job_id=job_id, error=str(exc))
    jobs_failed.labels(stage="upload").inc()


async def _execute_job(client: FrekiClient, job: dict, daemon_id: int) -> None:
    """Run one claimed job to completion: train, then upload, which completes it."""
    job_id = job["id"]
    claim_token = job["claim_token"]
    lost = asyncio.Event()
    stop_hb = asyncio.Event()
    hb_task = asyncio.create_task(
        _periodic_job_heartbeat(client, job_id, daemon_id, claim_token, lost, stop_hb)
    )

    try:
        try:
            trained = await run_job_in_process(
                freki_url=FREKI_URL, job=job, lost=lost, timeout_s=TRAINING_TIMEOUT_S
            )
        except ClaimLostError:
            # Freki would refuse a report; the job isn't ours any more.
            jobs_failed.labels(stage="claim_lost").inc()
            log.warning("job.training_stopped", job_id=job_id)
            return
        except Exception as exc:
            log.error("job.training_failed", job_id=job_id, error=str(exc))
            jobs_failed.labels(stage="train").inc()
            try:
                await client.fail_job(job_id, daemon_id, claim_token, f"training error: {exc}")
            except FrekiError as report_exc:
                jobs_failed.labels(stage="report").inc()
                log.error("job.fail_report_failed", job_id=job_id, error=str(report_exc))
            return

        if not lost.is_set():
            # A heartbeat is up to JOB_HEARTBEAT_S old; ask once more, so a
            # cancel near the end of the fit is still seen.
            try:
                await client.heartbeat_job(job_id, daemon_id, claim_token)
            except FrekiError as exc:
                if exc.status == 409:
                    lost.set()
                else:
                    log.warning("job.heartbeat_failed", job_id=job_id, error=str(exc))
        if lost.is_set():
            # Lost just as training finished. The job was cancelled, or a copy
            # of it is already queued, so its model mustn't be uploaded.
            jobs_failed.labels(stage="claim_lost").inc()
            log.warning("job.result_discarded", job_id=job_id)
            return

        try:
            # The upload completes the job in the same Freki transaction.
            uploaded = await client.upload_model(
                name=f"job-{job_id}-{DAEMON_NAME}",
                model_bytes=trained.model_bytes,
                metrics=trained.metrics,
                feature_config=trained.feature_config,
                training_job_id=job_id,
                daemon_id=daemon_id,
                claim_token=claim_token,
            )
        except FrekiError as exc:
            if exc.status == 409:
                # Cancelled or reaped since the last heartbeat; Freki kept
                # no model, and the job isn't ours to fail.
                jobs_failed.labels(stage="claim_lost").inc()
                log.warning("job.result_discarded", job_id=job_id, error=str(exc))
                return
            await _report_upload_failure(client, job_id, daemon_id, claim_token, exc)
            return

        jobs_completed.inc()
        log.info(
            "job.done",
            job_id=job_id,
            model_id=uploaded["id"],
            accuracy=trained.metrics.get("accuracy"),
        )
    finally:
        stop_hb.set()
        await hb_task


async def _claim_and_run(client: FrekiClient, daemon_id: int) -> bool:
    """Try to claim and run one queued job. Returns True if something ran."""
    try:
        queued = await client.list_queued_jobs()
    except FrekiError as exc:
        log.warning("jobs.list_failed", error=str(exc))
        return False

    queue_depth.set(len(queued))
    if not queued:
        return False

    # Freki returns newest first; reverse so we favour the oldest queued job.
    for job in reversed(queued):
        try:
            claimed = await client.claim_job(job["id"], daemon_id)
        except FrekiError as exc:
            log.warning("job.claim_failed", job_id=job["id"], error=str(exc))
            continue
        if claimed is None:
            continue
        jobs_claimed.inc()
        log.info("job.claimed", job_id=claimed["id"], rooms=claimed["spec"]["rooms"])
        await _execute_job(client, claimed, daemon_id)
        return True

    return False


async def _daemon_heartbeat_loop(client: FrekiClient, stop: asyncio.Event) -> None:
    while not stop.is_set():
        try:
            await asyncio.wait_for(stop.wait(), timeout=DAEMON_HEARTBEAT_S)
            return
        except TimeoutError:
            try:
                await client.heartbeat_daemon(
                    name=DAEMON_NAME,
                    host=DAEMON_HOST,
                    ip_address=_local_ip(),
                    capabilities=CAPABILITIES,
                )
            except FrekiError as exc:
                log.warning("daemon.heartbeat_failed", error=str(exc))


async def main() -> None:
    log.info(
        "nornir.starting",
        freki=FREKI_URL,
        daemon_name=DAEMON_NAME,
        ml_control_secret=bool(ML_CONTROL_SHARED_SECRET),
        model_upload_secret=bool(MODEL_UPLOAD_SHARED_SECRET),
    )

    if METRICS_PORT > 0:
        start_http_server(METRICS_PORT)
        log.info("metrics.listening", port=METRICS_PORT)

    stop_event = asyncio.Event()
    loop = asyncio.get_running_loop()
    for sig in (signal.SIGINT, signal.SIGTERM):
        loop.add_signal_handler(sig, stop_event.set)

    async with FrekiClient(
        FREKI_URL,
        ml_control_shared_secret=ML_CONTROL_SHARED_SECRET,
        model_upload_shared_secret=MODEL_UPLOAD_SHARED_SECRET,
    ) as client:
        daemon_id = await _register_until_ready(client, stop_event)
        if daemon_id is None:
            return

        hb_task = asyncio.create_task(_daemon_heartbeat_loop(client, stop_event))
        try:
            while not stop_event.is_set():
                ran = await _claim_and_run(client, daemon_id)
                if not ran:
                    try:
                        await asyncio.wait_for(stop_event.wait(), timeout=POLL_INTERVAL_S)
                    except TimeoutError:
                        pass
        finally:
            stop_event.set()
            await hb_task

    log.info("nornir.stopped")


def run() -> None:
    asyncio.run(main())


if __name__ == "__main__":
    run()
