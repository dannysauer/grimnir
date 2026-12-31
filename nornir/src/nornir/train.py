"""
train.py — run one training job end-to-end.

1. Page labeled CSI rows from Freki's ``/api/training-data``. Rows are windowed
   and discarded as they arrive, so the full dataset is never held as rows.
2. Split the rows into sessions: a new session starts when the label changes
   or the rows stop for more than ``SESSION_GAP_S``. A window never spans two
   sessions.
3. Build windows per receiver, and extract one feature vector per window
   with ``csi_models.features.extract_features``. A window never spans a
   receiver's outage or a change in its row layout (bandwidth and values per
   row). If more than one layout forms windows, the layout with the most
   windows is kept, because one model takes one vector width, and the job
   fails if the others hold more than ``MAX_OTHER_LAYOUT_SHARE`` of them.
   Every row left out is counted by reason in the model's metrics.
4. Check the dataset before fitting: every room in the job needs at least
   ``min_windows_per_room`` windows, and the forest's worst-case size must fit
   under ``MAX_FOREST_BYTES``. ``MAX_WINDOWS``, ``MAX_BUFFERED_ROWS``, and
   ``MAX_DATA_BYTES`` stop a job early, while the data is read, before it can
   fill Nornir's memory.
5. Evaluate on held-out sessions, when every room has at least two sessions,
   and store accuracy, macro F1, per-room precision and recall, per-receiver
   accuracy, and a confusion matrix.
6. Fit the uploaded model on every window.

The training target is the ``label`` column (room name). Völva treats the
``empty`` room as the nobody-home state.
"""

from __future__ import annotations

import asyncio
import io
import time
import zlib
from collections import Counter
from collections.abc import AsyncIterator
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any

import joblib
import numpy as np
import structlog
from csi_models.features import (
    FEATURE_VERSION,
    MAX_ROW_GAP_S,
    FeatureConfig,
    Layout,
    extract_features,
    row_layout,
)
from csi_models.model_limits import MAX_MODEL_BYTES
from csi_models.training_spec import JobSpec, RandomForestParams
from sklearn.ensemble import RandomForestClassifier
from sklearn.metrics import accuracy_score, confusion_matrix, precision_recall_fscore_support

from .freki_client import FrekiClient
from .metrics import rows_fetched, training_duration_seconds

log = structlog.get_logger(__name__)

# Rows further apart than this belong to different sessions, even under the
# same label.
SESSION_GAP_S = MAX_ROW_GAP_S
# Share of each room's windows to hold out for evaluation, by whole sessions.
TEST_FRACTION = 0.2
# Refuse a job whose forest could take more memory than this. The estimate is
# a worst case; real forests measure 3 to 43% of it. Loading a model takes
# Völva about twice the forest's size, on top of the model it is replacing, so
# this is what keeps a load inside Völva's 2 GiB memory limit.
MAX_FOREST_BYTES = 512 * 2**20
# Refuse a job before it has built more windows than this, so a long time
# range at a small window_size can't fill Nornir's memory.
MAX_WINDOWS = 1_000_000
# Rows held in partial windows across every receiver at once. Geri registers
# any receiver that sends packets, so this bounds what a flood of new
# receivers can make Nornir hold.
MAX_BUFFERED_ROWS = 100_000
# Values held at once, in finished windows' features and in partial windows'
# rows. Building the dataset and evaluating a model each hold about two copies
# of the features, so this keeps a job inside Nornir's 4 GiB memory limit
# whatever its row width.
MAX_DATA_BYTES = 512 * 2**20
# Refuse a job when more than this share of its windows came in layouts other
# than the one kept. A receiver on the wrong bandwidth, or a flood of spoofed
# packets, would otherwise decide what the model learns.
MAX_OTHER_LAYOUT_SHARE = 0.25
# Threads that fit or evaluate a forest. Each holds its own per-window arrays,
# about 60 MiB at MAX_WINDOWS, so one per core could pass Nornir's memory limit
# on a large machine.
MAX_FIT_THREADS = 8
# Receivers listed in a model's metrics, busiest first, so the metrics don't
# grow with the number of receivers.
MAX_REPORTED_RECEIVERS = 64


class TrainingDataError(ValueError):
    """The job's data can't produce a trustworthy model."""


@dataclass
class Dataset:
    """Windows ready to fit, and what was left out."""

    x: np.ndarray
    y: np.ndarray
    receivers: np.ndarray
    sessions: np.ndarray
    layout: Layout
    rows_fetched: int
    rows_used: int
    rows_dropped: Counter[str] = field(default_factory=Counter)


@dataclass(slots=True)
class _Window:
    features: np.ndarray
    label: str
    receiver_id: int
    session: int
    layout: Layout


@dataclass(slots=True)
class _Buffer:
    layout: Layout
    last_time: datetime
    rows: list[dict[str, np.ndarray]] = field(default_factory=list)


def _used_values(row: dict[str, Any], config: FeatureConfig) -> dict[str, np.ndarray]:
    """Keep only the values ``config`` uses, as float32.

    A row as parsed from JSON takes about ten times the memory.
    """
    used = {}
    if config.include_amplitude:
        used["amplitude"] = np.asarray(row["amplitude"], dtype=np.float32)
    if config.include_phase:
        used["phase"] = np.asarray(row["phase"], dtype=np.float32)
    return used


def _row_bytes(layout: Layout) -> int:
    """Size of one buffered row's values."""
    _, n_amp, n_phase = layout
    return (n_amp + n_phase) * np.dtype(np.float32).itemsize


async def _windows(
    row_stream: AsyncIterator[dict[str, Any]],
    *,
    window_size: int,
    feature_config: FeatureConfig,
    rows_dropped: Counter[str],
) -> AsyncIterator[_Window]:
    """Yield one window per ``window_size`` rows of one receiver and layout.

    Rows arrive sorted by ``(time, receiver_id)``. Each receiver fills one
    buffer at a time. A partial window is discarded, and its rows counted,
    when the session changes, when that receiver's rows stop for more than
    ``SESSION_GAP_S``, when its layout changes, and at the end of the data.
    So no window mixes labels, spans an outage, or mixes layouts, and the
    buffered rows never exceed one window per receiver.

    Stops the job once the windows yielded and the rows buffered would hold
    more than ``MAX_DATA_BYTES`` together.
    """
    buffers: dict[int, _Buffer] = {}
    buffered = 0
    held_bytes = 0
    session = -1
    last_label: str | None = None
    last_time: datetime | None = None

    def discard(rid: int, reason: str) -> None:
        nonlocal buffered, held_bytes
        dropped = buffers.pop(rid)
        if dropped.rows:
            rows_dropped[reason] += len(dropped.rows)
            buffered -= len(dropped.rows)
            held_bytes -= len(dropped.rows) * _row_bytes(dropped.layout)

    async for row in row_stream:
        row_time = datetime.fromisoformat(row["time"])
        label = row["label"]
        if (
            label != last_label
            or last_time is None
            or (row_time - last_time).total_seconds() > SESSION_GAP_S
        ):
            session += 1
            for rid in list(buffers):
                discard(rid, "incomplete_window")
        last_label, last_time = label, row_time

        layout = row_layout(row, feature_config)
        if layout is None:
            rows_dropped["bad_row"] += 1
            continue

        rid = int(row["receiver_id"])
        buf = buffers.get(rid)
        if buf is not None and (row_time - buf.last_time).total_seconds() > SESSION_GAP_S:
            discard(rid, "incomplete_window")
            buf = None
        if buf is not None and buf.layout != layout:
            discard(rid, "layout_change")
            buf = None
        if buf is None:
            buf = buffers[rid] = _Buffer(layout=layout, last_time=row_time)
        buf.rows.append(_used_values(row, feature_config))
        buf.last_time = row_time
        buffered += 1
        held_bytes += _row_bytes(layout)
        if buffered > MAX_BUFFERED_ROWS:
            raise TrainingDataError(
                f"over {MAX_BUFFERED_ROWS} rows waiting in partial windows across "
                f"{len(buffers)} receivers at {row['time']}. That many receivers "
                "sending at once is likely spoofed packets; check the receivers table."
            )
        if held_bytes > MAX_DATA_BYTES:
            raise TrainingDataError(
                f"over {MAX_DATA_BYTES // 2**20} MiB of training data by {row['time']}, "
                f"at {layout[1] + layout[2]} values per row. Train on a shorter period "
                "or raise window_size."
            )
        if len(buf.rows) >= window_size:
            features = extract_features(buf.rows, feature_config)
            held_bytes += features.nbytes - len(buf.rows) * _row_bytes(layout)
            yield _Window(
                features=features,
                label=label,
                receiver_id=rid,
                session=session,
                layout=layout,
            )
            buffered -= len(buf.rows)
            buf.rows = []

    for rid in list(buffers):
        discard(rid, "incomplete_window")


async def _collect(
    row_stream: AsyncIterator[dict[str, Any]],
    *,
    window_size: int,
    feature_config: FeatureConfig,
) -> Dataset:
    """Build the dataset, keeping only the most common row layout."""
    rows_dropped: Counter[str] = Counter()
    row_count = 0

    async def counted() -> AsyncIterator[dict[str, Any]]:
        nonlocal row_count
        async for r in row_stream:
            row_count += 1
            yield r

    windows: list[_Window] = []
    async for w in _windows(
        counted(),
        window_size=window_size,
        feature_config=feature_config,
        rows_dropped=rows_dropped,
    ):
        windows.append(w)
        if len(windows) > MAX_WINDOWS:
            raise TrainingDataError(
                f"over {MAX_WINDOWS} windows after {row_count} rows. Train on a "
                "shorter period or raise window_size."
            )
    if not windows:
        raise TrainingDataError(
            f"no training windows: {row_count} rows fetched, none formed a full "
            f"window of {window_size}. Rows dropped: {_describe_drops(rows_dropped)}. "
            "Label longer stretches or lower window_size."
        )

    layouts = Counter(w.layout for w in windows)
    layout, _ = layouts.most_common(1)[0]
    _check_layout_share(windows, layouts, layout)
    for other, count in layouts.items():
        if other != layout:
            rows_dropped["other_layout"] += count * window_size
    kept = [w for w in windows if w.layout == layout]

    return Dataset(
        x=np.vstack([w.features for w in kept], dtype=np.float32),
        y=np.asarray([w.label for w in kept]),
        receivers=np.asarray([w.receiver_id for w in kept]),
        sessions=np.asarray([w.session for w in kept]),
        layout=layout,
        rows_fetched=row_count,
        rows_used=len(kept) * window_size,
        rows_dropped=rows_dropped,
    )


def _describe_layout(layout: Layout) -> str:
    bandwidth, n_amp, n_phase = layout
    return f"bandwidth {bandwidth}, {n_amp} amplitude and {n_phase} phase values per row"


def _check_layout_share(windows: list[_Window], layouts: Counter[Layout], kept: Layout) -> None:
    """Refuse a job when too many of its windows are in a layout that lost."""
    lost = len(windows) - layouts[kept]
    if lost <= MAX_OTHER_LAYOUT_SHARE * len(windows):
        return
    seen = "; ".join(f"{_describe_layout(lay)}: {n} windows" for lay, n in layouts.most_common(3))
    receivers = Counter(w.receiver_id for w in windows if w.layout != kept)
    ids = ", ".join(str(rid) for rid, _ in receivers.most_common(5))
    raise TrainingDataError(
        f"{lost} of {len(windows)} windows aren't in the most common row layout, over "
        f"the {MAX_OTHER_LAYOUT_SHARE:.0%} limit. Most common: {seen}. The rest came mostly "
        f"from receivers {ids}. Set every receiver to the same bandwidth, or, if you don't "
        "recognize a receiver, look for spoofed packets, then label a new period."
    )


def _describe_drops(rows_dropped: Counter[str]) -> str:
    if not rows_dropped:
        return "none"
    return ", ".join(f"{n} {reason}" for reason, n in sorted(rows_dropped.items()))


def _check_dataset(data: Dataset, rooms: list[str], min_windows: int) -> None:
    """Refuse a dataset that would give a misleading model."""
    counts = Counter(data.y.tolist())
    short = {room: counts.get(room, 0) for room in rooms if counts.get(room, 0) < min_windows}
    if short:
        detail = ", ".join(f"{room} has {n}" for room, n in sorted(short.items()))
        raise TrainingDataError(
            f"not enough windows: {detail}; each room needs at least {min_windows}. "
            f"Windows use the most common layout ({_describe_layout(data.layout)}). Rows dropped: "
            f"{_describe_drops(data.rows_dropped)}. Label more time in those rooms, "
            "or leave them out of the job."
        )


# ── Model fit, evaluation, serialisation ──────────────────────────────────────


def _new_classifier(params: RandomForestParams) -> RandomForestClassifier:
    return RandomForestClassifier(
        n_estimators=params.n_estimators,
        max_depth=params.max_depth,
        min_samples_leaf=params.min_samples_leaf,
        class_weight=params.class_weight,
        random_state=params.random_state,
        n_jobs=min(MAX_FIT_THREADS, joblib.cpu_count()),
    )


def _held_out_sessions(
    data: Dataset, sessions_per_room: dict[str, set[int]], seed: int
) -> np.ndarray:
    """Pick whole sessions to hold out: about TEST_FRACTION of each room.

    Sessions are tried in a seeded random order. One is held out when it
    keeps the room under 1.5 times the target; if none fits, the smallest
    is. At least one session always stays in training. Each room gets its
    own random order, so adding a room to a job doesn't reshuffle another
    room's sessions. Every room must have at least two sessions.
    """
    session_sizes = Counter(data.sessions.tolist())
    room_sizes = Counter(data.y.tolist())
    held_out: list[int] = []
    for room in sorted(sessions_per_room):
        sessions = sorted(sessions_per_room[room])
        rng = np.random.default_rng([seed, zlib.crc32(room.encode())])
        rng.shuffle(sessions)
        target = TEST_FRACTION * room_sizes[room]
        picked: list[int] = []
        held = 0
        for session in sessions:
            # The 1.5x cap keeps held-out windows under 30% of the room, so
            # this loop can't take every session; the length check is a guard.
            if held >= target or len(picked) == len(sessions) - 1:
                break
            if held + session_sizes[session] <= 1.5 * target:
                picked.append(session)
                held += session_sizes[session]
        if not picked:
            picked = [min(sessions, key=lambda s: (session_sizes[s], s))]
        held_out.extend(picked)
    return np.isin(data.sessions, held_out)


def _evaluate(
    data: Dataset, sessions_per_room: dict[str, set[int]], params: RandomForestParams
) -> dict[str, Any]:
    """Score a model fitted without the held-out sessions."""
    single = sorted(room for room, s in sessions_per_room.items() if len(s) < 2)
    if single:
        rooms = ", ".join(single)
        verb = "has" if len(single) == 1 else "have"
        return {
            "skipped": (
                f"{rooms} {verb} only one labeled session; label each room at least "
                "twice to evaluate on data the model hasn't seen"
            )
        }

    test = _held_out_sessions(data, sessions_per_room, params.random_state)
    clf = _new_classifier(params)
    clf.fit(data.x[~test], data.y[~test])
    y_true = data.y[test]
    y_pred = clf.predict(data.x[test])
    test_receivers = data.receivers[test]
    labels = sorted(sessions_per_room)
    precision, recall, f1, support = precision_recall_fscore_support(
        y_true, y_pred, labels=labels, zero_division=0
    )
    per_receiver = {
        str(rid): float(accuracy_score(y_true[mask], y_pred[mask]))
        for rid in sorted(_windows_per_receiver(test_receivers))
        for mask in [test_receivers == rid]
    }
    return {
        "split": "held_out_sessions",
        "train_windows": int((~test).sum()),
        "test_windows": int(test.sum()),
        "test_sessions": len(set(data.sessions[test].tolist())),
        "accuracy": float(accuracy_score(y_true, y_pred)),
        "f1_macro": float(np.mean(f1)),
        "per_room": {
            room: {
                "precision": float(precision[i]),
                "recall": float(recall[i]),
                "f1": float(f1[i]),
                "support": int(support[i]),
            }
            for i, room in enumerate(labels)
        },
        "per_receiver_accuracy": per_receiver,
        "confusion_matrix": {
            "labels": labels,
            "rows": confusion_matrix(y_true, y_pred, labels=labels).tolist(),
        },
    }


def _windows_per_receiver(receivers: np.ndarray) -> dict[int, int]:
    """Count windows for the ``MAX_REPORTED_RECEIVERS`` busiest receivers."""
    return dict(Counter(receivers.tolist()).most_common(MAX_REPORTED_RECEIVERS))


def _sessions_per_room(data: Dataset) -> dict[str, set[int]]:
    sessions: dict[str, set[int]] = {}
    for label, session in zip(data.y.tolist(), data.sessions.tolist(), strict=True):
        sessions.setdefault(label, set()).add(session)
    return sessions


def _estimated_forest_bytes(data: Dataset, params: RandomForestParams) -> int:
    """Upper bound on the fitted forest's size in memory.

    A tree has at most ``2**(max_depth+1) - 1`` nodes and at most
    ``2 * windows / min_samples_leaf - 1``. Each node costs about 64 bytes
    plus one float64 per class.
    """
    n_windows = len(data.y)
    n_classes = len(set(data.y.tolist()))
    by_depth = 2 ** (params.max_depth + 1) - 1
    by_samples = 2 * -(-n_windows // params.min_samples_leaf) - 1
    nodes = min(by_depth, by_samples)
    return params.n_estimators * nodes * (64 + 8 * n_classes)


def _check_budget(data: Dataset, params: RandomForestParams) -> None:
    """Refuse a job whose forest could exhaust Nornir's memory."""
    estimate = _estimated_forest_bytes(data, params)
    if estimate > MAX_FOREST_BYTES:
        raise TrainingDataError(
            f"model too large: up to {estimate / 2**30:.1f} GiB for {len(data.y)} "
            f"windows, over the {MAX_FOREST_BYTES / 2**30:.1f} GiB limit. Lower "
            "n_estimators or max_depth, raise min_samples_leaf or window_size, or "
            "train on a shorter period."
        )


def _fit_model(
    data: Dataset, params: RandomForestParams
) -> tuple[RandomForestClassifier, dict[str, Any]]:
    """Evaluate on held-out sessions, then fit the final model on everything."""
    eval_start = time.perf_counter()
    evaluation = _evaluate(data, _sessions_per_room(data), params)
    eval_duration = time.perf_counter() - eval_start

    fit_start = time.perf_counter()
    clf = _new_classifier(params)
    clf.fit(data.x, data.y)
    fit_duration = time.perf_counter() - fit_start
    training_duration_seconds.observe(fit_duration)
    return clf, {
        "accuracy": evaluation.get("accuracy"),
        "f1_macro": evaluation.get("f1_macro"),
        "evaluation": evaluation,
        "feature_dim": int(data.x.shape[1]),
        "fit_duration_s": round(fit_duration, 3),
        "evaluation_duration_s": round(eval_duration, 3),
        "classes": sorted(clf.classes_.tolist()),
    }


def _serialize(clf: RandomForestClassifier) -> bytes:
    buf = io.BytesIO()
    joblib.dump(clf, buf, compress=3)
    return buf.getvalue()


def _dataset_summary(data: Dataset, spec: JobSpec) -> dict[str, Any]:
    sessions_per_room = _sessions_per_room(data)
    return {
        "time_start": spec.time_start.isoformat(),
        "time_end": spec.time_end.isoformat(),
        "rooms": spec.rooms,
        "rows_fetched": data.rows_fetched,
        "rows_used": data.rows_used,
        "rows_dropped": dict(sorted(data.rows_dropped.items())),
        "windows": int(len(data.y)),
        "windows_per_room": dict(sorted(Counter(data.y.tolist()).items())),
        "sessions_per_room": {r: len(s) for r, s in sorted(sessions_per_room.items())},
        "receivers": len(set(data.receivers.tolist())),
        "windows_per_receiver": {
            str(r): n for r, n in sorted(_windows_per_receiver(data.receivers).items())
        },
        "layout": {
            "bandwidth": data.layout[0],
            "amplitude_values": data.layout[1],
            "phase_values": data.layout[2],
        },
    }


# ── Entry point ───────────────────────────────────────────────────────────────


async def run_job(
    *,
    client: FrekiClient,
    job: dict[str, Any],
) -> tuple[bytes, dict[str, Any], dict[str, Any]]:
    """Train one job end-to-end.

    Returns ``(model_bytes, metrics, feature_config_dict)``. Raises on any
    failure, and the caller (main.py) reports the message to Freki.
    """
    spec = JobSpec.model_validate(job["spec"])
    if spec.model_type != "random_forest":  # pragma: no cover — JobSpec allows only this
        raise TrainingDataError(f"unsupported model_type {spec.model_type!r}")
    params = spec.hyperparams

    log.info(
        "train.started",
        job_id=job["id"],
        rooms=spec.rooms,
        window_size=params.window_size,
        feature_version=spec.feature_config.version,
    )

    row_stream = client.iter_training_data(
        time_start=spec.time_start.isoformat(),
        time_end=spec.time_end.isoformat(),
        rooms=spec.rooms,
    )
    data = await _collect(
        row_stream, window_size=params.window_size, feature_config=spec.feature_config
    )
    rows_fetched.observe(data.rows_fetched)
    summary = _dataset_summary(data, spec)
    log.info(
        "train.dataset_built",
        job_id=job["id"],
        rows=data.rows_fetched,
        rows_dropped=summary["rows_dropped"],
        windows=summary["windows"],
        windows_per_room=summary["windows_per_room"],
    )
    _check_dataset(data, spec.rooms, spec.min_windows_per_room)
    _check_budget(data, params)

    # Fit and serialize are CPU-bound and synchronous; run them off the event
    # loop so the daemon's job and daemon heartbeats keep flowing. A fit that
    # blocked the loop past ORPHAN_TIMEOUT_S would let Freki's reaper mark the
    # job orphaned and requeue it mid-train (#60).
    clf, metrics = await asyncio.to_thread(_fit_model, data, params)
    metrics.update(
        model_type=spec.model_type,
        window_size=params.window_size,
        feature_version=FEATURE_VERSION,
        dataset=summary,
    )

    model_bytes = await asyncio.to_thread(_serialize, clf)
    if len(model_bytes) > MAX_MODEL_BYTES:
        raise TrainingDataError(
            f"model too large: {len(model_bytes) / 2**20:.0f} MiB serialized, over the "
            f"{MAX_MODEL_BYTES // 2**20} MiB limit. Lower n_estimators or max_depth, or raise "
            "min_samples_leaf."
        )
    log.info(
        "train.finished",
        job_id=job["id"],
        accuracy=metrics["accuracy"],
        f1_macro=metrics["f1_macro"],
        evaluation_skipped=metrics["evaluation"].get("skipped"),
        model_bytes=len(model_bytes),
    )

    return model_bytes, metrics, spec.feature_config.model_dump(mode="json")
