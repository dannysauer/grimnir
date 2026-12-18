"""
predict.py — live inference and prediction publishing.

``stream_loop`` follows Freki's ``/api/csi-stream`` and keeps a window of rows
per receiver. Each full window gives that receiver one vote: a room, the
reserved ``empty`` class, or no answer (``None``) when the classifier's top
class probability is below ``min_confidence``. Each receiver keeps its last
``VOTE_HISTORY`` votes, and a vote older than ``vote_max_age_s`` no longer
counts. A receiver's winner is its most common fresh vote, with ties going to
the most recent.

``publish_loop`` turns the receivers' winners into one state and writes it to
``PUT /api/predictions/current``:

- ``occupied``: some receiver's winner is a room. Every room a receiver chose
  gets ``human_count: 1``, and the rest get 0.
- ``empty``: every receiver with fresh votes chose ``empty``. Every room gets
  0.
- ``unknown``: anything else. There's no model, no receiver has a fresh vote
  (as when the CSI stream is down), or some receiver's winner is ``None`` and
  none chose a room. ``rooms`` is empty, because Völva can't say anything
  about any room.

It checks once a second, publishes when the state changes, and republishes
every ``publish_interval_s`` while it doesn't, with ``ttl_seconds`` telling
readers how long the envelope stays current. Freki marks it stale after that,
so a reader can tell when Völva has stopped.
"""

from __future__ import annotations

import asyncio
import json
import time
from collections import Counter, deque
from collections.abc import Iterable
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Any

import httpx
import numpy as np
import structlog
from csi_models.features import MAX_ROW_GAP_S, Layout, extract_features, row_layout
from httpx_sse import aconnect_sse

from .metrics import (
    csi_rows_consumed,
    csi_rows_dropped,
    inference_duration_seconds,
    prediction_errors,
    predictions_served,
)
from .model_loader import ActiveModel, ModelHolder

log = structlog.get_logger(__name__)

DEFAULT_WINDOW_SIZE = 50
VOTE_HISTORY = 5  # last N votes per receiver that the majority is taken over
EMPTY_CLASS = "empty"  # the seeded room that means nobody is home

STATE_OCCUPIED = "occupied"
STATE_EMPTY = "empty"
STATE_UNKNOWN = "unknown"

# How often publish_loop re-checks the votes. Windows take seconds to fill, so
# a second of extra latency costs nothing.
PUBLISH_TICK_S = 1.0
# A repeated publish failure is logged at most this often.
_PUBLISH_WARN_INTERVAL_S = 60.0

# A vote is a room name, EMPTY_CLASS, or None when the classifier wasn't
# confident enough to name anything.
Vote = str | None


@dataclass
class _ReceiverState:
    buf: list[dict[str, Any]] = field(default_factory=list)
    # The layout of the rows in buf, and when the last one was sent.
    layout: Layout | None = None
    last_time: datetime | None = None
    # (vote, time.monotonic() when it was cast)
    votes: deque[tuple[Vote, float]] = field(default_factory=lambda: deque(maxlen=VOTE_HISTORY))


@dataclass
class LiveState:
    """The votes stream_loop has cast, shared with publish_loop.

    ``model_id`` names the model that cast them, so a vote never outlives a
    model swap even when no row arrives to trigger the reset.
    """

    receivers: dict[int, _ReceiverState] = field(default_factory=dict)
    model_id: int | None = None

    def reset(self, model_id: int | None) -> None:
        """Forget every buffered row and vote, and start over for a model."""
        self.receivers.clear()
        self.model_id = model_id


def _predict_once(
    model: ActiveModel,
    buf: list[dict[str, Any]],
    min_confidence: float,
) -> Vote:
    """Classify one window, or return None when the top class is too unsure."""
    features = extract_features(buf, model.feature_config).reshape(1, -1)
    clf = model.classifier
    if min_confidence <= 0 or not hasattr(clf, "predict_proba"):
        return str(clf.predict(features)[0])
    proba = clf.predict_proba(features)[0]
    best = int(np.argmax(proba))
    if proba[best] < min_confidence:
        return None
    return str(clf.classes_[best])


def _receiver_winner(
    votes: Iterable[tuple[Vote, float]],
    now: float,
    max_age_s: float,
) -> tuple[bool, Vote]:
    """Return (has_fresh_votes, most common fresh vote, ties to the newest)."""
    fresh = [vote for vote, cast_at in votes if now - cast_at <= max_age_s]
    if not fresh:
        return False, None
    # most_common breaks ties by first appearance, so count newest first.
    winner, _ = Counter(reversed(fresh)).most_common(1)[0]
    return True, winner


def _aggregate(
    receivers: dict[int, _ReceiverState],
    classes: list[str],
    now: float,
    max_age_s: float,
) -> tuple[str, dict[str, dict[str, int]]]:
    """Merge every receiver's fresh votes into a state and per-room counts.

    Each receiver's winner counts once. A room any receiver chose is
    occupied; the winners are a union until one model sees every link at once
    (#135). Nobody-home needs every receiver with fresh votes to agree, because
    a false empty house is the costly mistake for an automation.
    """
    rooms = [c for c in classes if c != EMPTY_CLASS]
    winners: set[Vote] = set()
    for rs in receivers.values():
        has_fresh, winner = _receiver_winner(rs.votes, now, max_age_s)
        if has_fresh:
            winners.add(winner)

    occupied = winners & set(rooms)
    if occupied:
        return STATE_OCCUPIED, {r: {"human_count": 1 if r in occupied else 0} for r in rooms}
    if winners == {EMPTY_CLASS}:
        return STATE_EMPTY, {r: {"human_count": 0} for r in rooms}
    return STATE_UNKNOWN, {}


def build_envelope(
    model: ActiveModel | None,
    live: LiveState,
    *,
    now: float,
    vote_max_age_s: float,
    ttl_s: int,
) -> dict[str, Any]:
    """Build the prediction envelope for the current model and votes."""
    if model is None or live.model_id != model.id:
        # No model, or the votes belong to the one before it.
        state, rooms = STATE_UNKNOWN, {}
    else:
        state, rooms = _aggregate(live.receivers, model.classes, now, vote_max_age_s)
    return {
        "timestamp": datetime.now(tz=UTC).isoformat(),
        "model_id": model.id if model else None,
        "state": state,
        "rooms": rooms,
        "ttl_seconds": ttl_s,
    }


def _same_prediction(a: dict[str, Any] | None, b: dict[str, Any]) -> bool:
    if a is None:
        return False
    return all(a[k] == b[k] for k in ("model_id", "state", "rooms"))


async def publish_loop(
    client: httpx.AsyncClient,
    holder: ModelHolder,
    live: LiveState,
    stop: asyncio.Event,
    *,
    publish_interval_s: float,
    ttl_s: int,
    vote_max_age_s: float,
) -> None:
    """Publish the prediction when it changes, and every interval regardless."""
    last: dict[str, Any] | None = None
    last_at = float("-inf")
    last_warned_at = float("-inf")
    failures = 0
    while True:
        now = time.monotonic()
        envelope = build_envelope(
            holder.current, live, now=now, vote_max_age_s=vote_max_age_s, ttl_s=ttl_s
        )
        if not _same_prediction(last, envelope) or now - last_at >= publish_interval_s:
            try:
                response = await client.put("/api/predictions/current", json=envelope)
                response.raise_for_status()
            except httpx.HTTPError as exc:
                prediction_errors.labels(stage="publish").inc()
                failures += 1
                if now - last_warned_at >= _PUBLISH_WARN_INTERVAL_S:
                    last_warned_at = now
                    body = (
                        exc.response.text[:500] if isinstance(exc, httpx.HTTPStatusError) else None
                    )
                    log.warning(
                        "predict.publish_failed",
                        error=str(exc),
                        response=body,
                        failures_since_last_success=failures,
                    )
            else:
                if not _same_prediction(last, envelope):
                    log.info(
                        "predict.published",
                        state=envelope["state"],
                        model_id=envelope["model_id"],
                        occupied=sorted(
                            r for r, v in envelope["rooms"].items() if v["human_count"]
                        ),
                    )
                predictions_served.inc()
                last, last_at, failures = envelope, now, 0
                last_warned_at = float("-inf")

        try:
            # A short interval needs a shorter tick, or the gap between two
            # publishes could outlast the TTL while Völva is healthy.
            await asyncio.wait_for(stop.wait(), timeout=min(PUBLISH_TICK_S, publish_interval_s / 2))
            return
        except TimeoutError:
            continue


def _row_time(row: dict[str, Any]) -> datetime | None:
    try:
        return datetime.fromisoformat(row["time"])
    except (KeyError, TypeError, ValueError):
        return None


def _handle_row(
    row: dict[str, Any],
    model: ActiveModel,
    receivers: dict[int, _ReceiverState],
    window_size: int,
    min_confidence: float,
) -> bool:
    """Buffer one row. Returns True if it completed a window and cast a vote."""
    csi_rows_consumed.inc()
    rid = row.get("receiver_id")
    if rid is None:
        prediction_errors.labels(stage="row").inc()
        log.warning("predict.malformed_row", keys=sorted(row.keys()))
        return False
    layout = row_layout(row, model.feature_config)
    if layout is None:
        csi_rows_dropped.labels(reason="bad_row").inc()
        return False
    rs = receivers.setdefault(rid, _ReceiverState())
    if model.layout is not None and layout != model.layout:
        # Nornir ends a window at any layout change, so a row in another
        # layout ends this one too, even though the row itself is dropped.
        csi_rows_dropped.labels(reason="other_layout").inc()
        if rs.buf:
            csi_rows_dropped.labels(reason="layout_change").inc(len(rs.buf))
            rs.buf.clear()
        rs.layout = layout
        return False
    row_time = _row_time(row)
    if (
        rs.buf
        and row_time is not None
        and rs.last_time is not None
        and (row_time - rs.last_time).total_seconds() > MAX_ROW_GAP_S
    ):
        # Nornir never trains on a window that spans a receiver's outage.
        csi_rows_dropped.labels(reason="gap").inc(len(rs.buf))
        rs.buf.clear()
    rs.last_time = row_time
    if rs.layout != layout:
        # One window feeds one vector, so a layout change ends the window.
        if rs.buf:
            csi_rows_dropped.labels(reason="layout_change").inc(len(rs.buf))
            rs.buf.clear()
        rs.layout = layout
    rs.buf.append(row)

    if len(rs.buf) < window_size:
        return False

    start = time.perf_counter()
    try:
        vote = _predict_once(model, rs.buf, min_confidence)
    except ValueError as exc:
        prediction_errors.labels(stage="extract").inc()
        log.warning("predict.extract_failed", receiver_id=rid, error=str(exc))
        return False
    except Exception as exc:  # sklearn surface — vectorless predict edge cases
        prediction_errors.labels(stage="predict").inc()
        log.warning("predict.inference_failed", receiver_id=rid, error=str(exc))
        return False
    finally:
        # Drop the window whatever happened, so a bad frame can't wedge it.
        rs.buf.clear()
        inference_duration_seconds.observe(time.perf_counter() - start)

    rs.votes.append((vote, time.monotonic()))
    return True


def _start_model(live: LiveState, model: ActiveModel | None, min_confidence: float) -> None:
    """Drop the old model's rows and votes, and note a check the new one can't do."""
    live.reset(model.id if model else None)
    if model and min_confidence > 0 and not hasattr(model.classifier, "predict_proba"):
        log.warning(
            "predict.min_confidence_unsupported",
            model_id=model.id,
            min_confidence=min_confidence,
        )


async def stream_loop(
    client: httpx.AsyncClient,
    holder: ModelHolder,
    live: LiveState,
    stop: asyncio.Event,
    *,
    window_size: int = DEFAULT_WINDOW_SIZE,
    min_confidence: float = 0.0,
    reconnect_backoff_s: float = 2.0,
) -> None:
    """Follow the CSI stream and cast votes into ``live``."""
    # The client carries a finite default timeout for normal requests; the SSE
    # stream must be able to stay open silently between rows, so read is None
    # here while connect/write stay bounded.
    sse_timeout = httpx.Timeout(10.0, read=None)

    while not stop.is_set():
        try:
            async with aconnect_sse(
                client, "GET", "/api/csi-stream", timeout=sse_timeout
            ) as source:
                source.response.raise_for_status()
                log.info("stream.connected")
                async for event in source.aiter_sse():
                    if stop.is_set():
                        return
                    if event.event not in ("message", ""):
                        continue
                    try:
                        row = json.loads(event.data)
                    except json.JSONDecodeError:
                        continue

                    model = holder.current
                    if (model.id if model else None) != live.model_id:
                        _start_model(live, model, min_confidence)
                    if model is None:
                        continue
                    _handle_row(row, model, live.receivers, window_size, min_confidence)
        except httpx.HTTPError as exc:
            log.warning("stream.connection_lost", error=str(exc))
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            # Any other error (a malformed frame that slips past _handle_row)
            # must not kill the only inference task and leave /health
            # reporting ok while nothing is predicted.
            log.warning("stream.unexpected_error", error=str(exc), exc_info=True)

        # Drop each receiver's buffered rows so a window can't span the
        # outage. The votes stay: a brief reconnect shouldn't flap the state,
        # and a long outage turns into unknown once they age out.
        for rs in live.receivers.values():
            rs.buf.clear()

        try:
            await asyncio.wait_for(stop.wait(), timeout=reconnect_backoff_s)
            return
        except TimeoutError:
            continue
