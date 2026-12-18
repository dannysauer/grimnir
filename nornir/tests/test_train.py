from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator, Iterable
from datetime import UTC, datetime, timedelta
from typing import Any

import numpy as np
import pytest
from csi_models.features import FEATURE_VERSION, FeatureConfig
from csi_models.training_spec import RandomForestParams

from nornir import train

T0 = datetime(2026, 6, 1, tzinfo=UTC)


def _row(
    t: float,
    label: str,
    level: float,
    *,
    receiver_id: int = 1,
    width: int = 4,
    phase_width: int | None = None,
    bandwidth: int = 20,
) -> dict[str, Any]:
    return {
        "time": (T0 + timedelta(seconds=t)).isoformat(),
        "receiver_id": receiver_id,
        "bandwidth": bandwidth,
        "amplitude": [level + 0.01 * (t % 3)] * width,
        "phase": [0.0] * (width if phase_width is None else phase_width),
        "label": label,
    }


def _session(start: float, label: str, level: float, n: int, **kw: Any) -> list[dict[str, Any]]:
    return [_row(start + i * 0.1, label, level, **kw) for i in range(n)]


async def _stream(rows: Iterable[dict[str, Any]]) -> AsyncIterator[dict[str, Any]]:
    for row in rows:
        yield row


def _by_time(rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
    return sorted(rows, key=lambda r: (r["time"], r["receiver_id"]))


def _assert_every_row_accounted_for(data: train.Dataset) -> None:
    assert data.rows_fetched == data.rows_used + sum(data.rows_dropped.values())


async def _collect(
    rows: list[dict[str, Any]], window_size: int = 5, config: FeatureConfig | None = None
) -> train.Dataset:
    data = await train._collect(
        _stream(rows), window_size=window_size, feature_config=config or FeatureConfig()
    )
    _assert_every_row_accounted_for(data)
    return data


# Verifies GRM-043 here and in every test that collects through _collect,
# which checks that each fetched row was used or counted.
async def test_windows_never_span_a_label_change_or_a_gap() -> None:
    rows = (
        _session(0, "kitchen", 1, 7)  # one window, two rows left over
        + _session(1, "office", 9, 5)  # label change: new session
        + _session(200, "office", 9, 5)  # gap: another session
    )

    data = await _collect(rows)

    assert data.y.tolist() == ["kitchen", "office", "office"]
    assert data.sessions.tolist() == [0, 1, 2]
    assert data.rows_dropped == {"incomplete_window": 2}


# Verifies GRM-043: a receiver's own gap ends its window.
async def test_a_window_never_spans_one_receivers_outage() -> None:
    # Receiver 1 streams for 10 minutes. Receiver 2 sends 3 rows at level 100,
    # goes quiet for 9 minutes, and comes back for 7 at level 1: the 3 must
    # not join them.
    rows = _session(0, "kitchen", 1, 6000)
    rows += _session(0, "kitchen", 100, 3, receiver_id=2)
    rows += _session(540, "kitchen", 1, 7, receiver_id=2)

    data = await _collect(_by_time(rows))

    assert data.rows_dropped == {"incomplete_window": 5}  # the 3, and 2 at the end
    receiver_2 = data.x[data.receivers == 2]
    assert len(receiver_2) == 1
    assert receiver_2[0, 0] == pytest.approx(1.0, abs=0.05)  # mean amplitude


async def test_an_odd_row_is_dropped_and_counted_not_fatal() -> None:
    # One row whose phase length disagrees with its amplitude, mid-window.
    rows = _session(0, "kitchen", 1, 3)
    rows.append(_row(0.35, "kitchen", 1, phase_width=2))
    rows += _session(0.4, "kitchen", 1, 2)

    data = await _collect(rows, config=FeatureConfig(include_phase=True))

    assert data.rows_dropped == {"bad_row": 1}
    assert len(data.y) == 1


async def test_an_unused_channel_does_not_split_rows() -> None:
    # Phase isn't used by default, so its length can't matter.
    rows = _session(0, "kitchen", 1, 3) + _session(0.3, "kitchen", 1, 2, phase_width=0)

    data = await _collect(rows)

    assert data.layout == (20, 4, 0)
    assert len(data.y) == 1
    assert data.rows_dropped == {}


async def test_one_wider_row_ends_the_window_and_is_counted() -> None:
    rows = _session(0, "kitchen", 1, 3)
    rows.append(_row(0.35, "kitchen", 1, width=8))
    rows += _session(0.4, "kitchen", 1, 5)

    data = await _collect(rows)

    # The 3 rows before it and the wide row itself end their windows.
    assert data.rows_dropped == {"layout_change": 4}
    assert data.layout == (20, 4, 0)
    assert len(data.y) == 1


async def test_the_most_common_layout_wins_and_the_rest_is_counted() -> None:
    rows = _session(0, "kitchen", 1, 10, width=4)
    rows += _session(0.05, "kitchen", 1, 7, width=8, receiver_id=2)

    data = await _collect(_by_time(rows))

    assert data.layout == (20, 4, 0)
    assert data.x.shape == (2, 8)  # mean and variance of 4 values
    # 5 rows made a width-8 window that wasn't kept; 2 never filled one.
    assert data.rows_dropped == {"other_layout": 5, "incomplete_window": 2}


async def test_a_job_with_too_many_windows_stops_while_reading(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(train, "MAX_WINDOWS", 3)
    read: list[int] = []

    async def _counting(rows: list[dict[str, Any]]) -> AsyncIterator[dict[str, Any]]:
        for i, row in enumerate(rows):
            read.append(i)
            yield row

    with pytest.raises(train.TrainingDataError, match="over 3 windows"):
        await train._collect(
            _counting(_session(0, "kitchen", 1, 100)), window_size=5, feature_config=FeatureConfig()
        )
    assert len(read) == 20  # stopped at the fourth window, not the twentieth


async def test_a_flood_of_receivers_stops_the_job(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(train, "MAX_BUFFERED_ROWS", 10)
    # 11 receivers, 1 row each, none fills a window of 5.
    rows = [_row(0.01 * rid, "kitchen", 1, receiver_id=rid) for rid in range(11)]

    with pytest.raises(train.TrainingDataError, match="over 10 rows waiting.*11 receivers"):
        await _collect(rows)


async def test_buffered_rows_are_released_when_a_window_forms(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(train, "MAX_BUFFERED_ROWS", 5)

    data = await _collect(_session(0, "kitchen", 1, 50))

    assert len(data.y) == 10


async def test_no_full_window_fails_with_a_clear_message() -> None:
    with pytest.raises(train.TrainingDataError, match="no training windows.*4 incomplete_window"):
        await _collect(_session(0, "kitchen", 1, 4))


async def _dataset(*sessions: tuple[str, float, int]) -> train.Dataset:
    """Sessions of (label, level, windows), one minute apart."""
    rows: list[dict[str, Any]] = []
    for i, (label, level, windows) in enumerate(sessions):
        rows += _session(i * 120, label, level, windows * 5)
    return await _collect(rows)


@pytest.mark.parametrize(
    ("sessions", "message"),
    [
        ((("kitchen", 1, 12),), "office has 0"),
        ((("kitchen", 1, 12), ("office", 9, 1)), "office has 1"),
    ],
    ids=["missing-room", "one-window-room"],
)
async def test_a_room_with_too_few_windows_fails_before_fitting(
    sessions: tuple[tuple[str, float, int], ...], message: str
) -> None:
    data = await _dataset(*sessions)

    with pytest.raises(train.TrainingDataError, match=message) as excinfo:
        train._check_dataset(data, ["kitchen", "office"], min_windows=10)
    assert "bandwidth 20, 4 amplitude and 0 phase values" in str(excinfo.value)


def _held_out(data: train.Dataset, seed: int) -> np.ndarray:
    return train._held_out_sessions(data, train._sessions_per_room(data), seed)


# Verifies GRM-044.
@pytest.mark.parametrize("seed", range(6))
async def test_evaluation_holds_out_whole_sessions(seed: int) -> None:
    data = await _dataset(
        ("kitchen", 1, 6), ("office", 9, 6), ("kitchen", 1, 6), ("office", 9, 6), ("kitchen", 1, 3)
    )

    test = _held_out(data, seed)

    for session in set(data.sessions.tolist()):
        in_session = test[data.sessions == session]
        assert in_session.all() or not in_session.any()
    for room in ("kitchen", "office"):
        assert test[data.y == room].any()
        assert (~test[data.y == room]).any()
    assert np.array_equal(test, _held_out(data, seed))  # deterministic


@pytest.mark.parametrize("seed", range(6))
async def test_a_large_session_is_not_held_out_when_a_small_one_fits(seed: int) -> None:
    # Kitchen has a 20-window and a 3-window session; holding out the large
    # one would leave the model 3 windows to learn the room from.
    data = await _dataset(("kitchen", 1, 20), ("office", 9, 6), ("kitchen", 1, 3), ("office", 9, 6))

    test = _held_out(data, seed)

    assert int(test[data.y == "kitchen"].sum()) == 3


# Ten 2-window sessions per room, so many choices fit and the shuffle decides.
SMALL_SESSIONS = [("kitchen", 1, 2), ("office", 9, 2)] * 10


def _held_sessions(data: train.Dataset, seed: int, room: str) -> frozenset[int]:
    return frozenset(data.sessions[_held_out(data, seed) & (data.y == room)].tolist())


async def test_the_seed_chooses_which_sessions_are_held_out() -> None:
    data = await _dataset(*SMALL_SESSIONS)

    choices = {_held_sessions(data, seed, "kitchen") for seed in range(10)}

    assert len(choices) > 1
    assert all(len(held) == 2 for held in choices)  # 4 of 20 windows: a fifth


async def test_adding_a_room_does_not_reshuffle_another_rooms_sessions() -> None:
    # "garage" sorts first, so one random stream shared by every room in
    # sorted order would shift kitchen's and office's choices.
    two = await _dataset(*SMALL_SESSIONS)
    three = await _dataset(*SMALL_SESSIONS, ("garage", 5, 2), ("garage", 5, 2))

    for seed in range(10):
        for room in ("kitchen", "office"):
            assert _held_sessions(two, seed, room) == _held_sessions(three, seed, room)


class _FixedClassifier:
    """Predicts one class for everything, so the metrics have known values."""

    def __init__(self, answer: str) -> None:
        self.answer = answer
        self.fitted_on: list[int] = []

    def fit(self, x: np.ndarray, y: np.ndarray) -> _FixedClassifier:
        self.fitted_on.append(len(x))
        self.classes_ = np.unique(y)
        return self

    def predict(self, x: np.ndarray) -> np.ndarray:
        return np.asarray([self.answer] * len(x))


async def test_fit_reports_per_room_results_and_trains_on_everything(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Two 6-window sessions per room hold out one session each: 6 kitchen and
    # 6 office test windows, every one predicted "office".
    data = await _dataset(("kitchen", 1, 6), ("office", 9, 6), ("kitchen", 1, 6), ("office", 9, 6))
    made: list[_FixedClassifier] = []

    def _fixed(params: RandomForestParams) -> _FixedClassifier:
        made.append(_FixedClassifier("office"))
        return made[-1]

    monkeypatch.setattr(train, "_new_classifier", _fixed)

    clf, metrics = train._fit_model(data, RandomForestParams())

    evaluation = metrics["evaluation"]
    assert evaluation["split"] == "held_out_sessions"
    assert evaluation["test_windows"] == 12
    assert metrics["accuracy"] == evaluation["accuracy"] == 0.5
    # rows[i][j] counts windows of labels[i] predicted as labels[j].
    assert evaluation["confusion_matrix"] == {
        "labels": ["kitchen", "office"],
        "rows": [[0, 6], [0, 6]],
    }
    assert evaluation["per_room"]["kitchen"] == {
        "precision": 0.0,
        "recall": 0.0,
        "f1": 0.0,
        "support": 6,
    }
    assert evaluation["per_room"]["office"]["precision"] == 0.5
    assert evaluation["per_room"]["office"]["recall"] == 1.0
    assert evaluation["per_receiver_accuracy"] == {"1": 0.5}
    # The evaluation model never saw the held-out windows; the uploaded model,
    # fitted last, saw every window.
    assert [m.fitted_on for m in made] == [[12], [24]]
    assert clf is made[-1]


# Verifies GRM-044: no score from a room with one session.
async def test_evaluation_is_skipped_when_a_room_has_one_session() -> None:
    data = await _dataset(("kitchen", 1, 6), ("office", 9, 6), ("kitchen", 1, 6))

    _, metrics = train._fit_model(data, RandomForestParams(n_estimators=5))

    assert metrics["accuracy"] is None
    assert "office has only one labeled session" in metrics["evaluation"]["skipped"]


async def test_evaluation_names_every_room_with_one_session() -> None:
    data = await _dataset(("kitchen", 1, 6), ("office", 9, 6))

    _, metrics = train._fit_model(data, RandomForestParams(n_estimators=5))

    assert metrics["evaluation"]["skipped"].startswith("kitchen, office have only one")


async def test_a_forest_that_could_exhaust_memory_is_refused(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    data = await _dataset(("kitchen", 1, 6), ("office", 9, 6))
    params = RandomForestParams(n_estimators=500, max_depth=30)
    # 12 windows cap each tree at 23 nodes: 500 * 23 * (64 + 8 * 2) bytes.
    assert train._estimated_forest_bytes(data, params) == 500 * 23 * 80
    monkeypatch.setattr(train, "MAX_FOREST_BYTES", 500 * 23 * 80 - 1)

    with pytest.raises(train.TrainingDataError, match="model too large"):
        train._check_budget(data, params)


class _FakeClient:
    def __init__(self, rows: list[dict[str, Any]]) -> None:
        self.rows = rows
        self.calls: list[dict[str, Any]] = []

    def iter_training_data(self, **kwargs: Any) -> AsyncIterator[dict[str, Any]]:
        self.calls.append(kwargs)
        return _stream(self.rows)


def _spy_on_to_thread(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    """Record what run_job hands to asyncio.to_thread."""
    submitted: list[str] = []
    real_to_thread = asyncio.to_thread

    async def _spy(func: Any, /, *args: Any, **kwargs: Any) -> Any:
        submitted.append(getattr(func, "__name__", repr(func)))
        return await real_to_thread(func, *args, **kwargs)

    monkeypatch.setattr(asyncio, "to_thread", _spy)
    return submitted


def _job(**spec: Any) -> dict[str, Any]:
    return {
        "id": 1,
        "spec": {
            "rooms": ["kitchen", "office"],
            "time_start": "2026-06-01T00:00:00Z",
            "time_end": "2026-06-01T01:00:00Z",
            "feature_config": {"version": FEATURE_VERSION},
            "hyperparams": {"n_estimators": 5, "window_size": 5},
            "min_windows_per_room": 2,
            **spec,
        },
    }


async def test_run_job_trains_and_serializes_via_offloaded_path(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    rows: list[dict[str, Any]] = []
    for i, (label, level) in enumerate([("kitchen", 1), ("office", 9)] * 2):
        rows += _session(i * 120, label, level, 15)
    client = _FakeClient(rows)
    # Reverting either offload to a direct call would starve the heartbeats
    # (#60) and fail this.
    submitted = _spy_on_to_thread(monkeypatch)

    model_bytes, metrics, feature_config = await train.run_job(client=client, job=_job())

    assert isinstance(model_bytes, bytes) and model_bytes
    assert submitted == ["_fit_model", "_serialize"]
    assert client.calls[0]["rooms"] == ["kitchen", "office"]
    assert metrics["window_size"] == 5
    assert metrics["feature_version"] == FEATURE_VERSION
    assert metrics["model_type"] == "random_forest"
    assert metrics["dataset"]["rows_fetched"] == 60
    assert metrics["dataset"]["rows_used"] == 60
    assert metrics["dataset"]["rows_dropped"] == {}
    assert metrics["dataset"]["windows_per_room"] == {"kitchen": 6, "office": 6}
    assert metrics["dataset"]["sessions_per_room"] == {"kitchen": 2, "office": 2}
    assert metrics["classes"] == ["kitchen", "office"]
    assert feature_config["version"] == FEATURE_VERSION


async def test_run_job_counts_one_odd_width_row_and_still_trains(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    rows: list[dict[str, Any]] = []
    for i, (label, level) in enumerate([("kitchen", 1), ("office", 9)] * 2):
        rows += _session(i * 120, label, level, 15)
    rows.insert(7, _row(0.65, "kitchen", 1, width=8))
    _spy_on_to_thread(monkeypatch)

    _, metrics, _ = await train.run_job(client=_FakeClient(rows), job=_job())

    dataset = metrics["dataset"]
    assert dataset["rows_fetched"] == 61
    assert dataset["layout"] == {"bandwidth": 20, "amplitude_values": 4, "phase_values": 0}
    # 2 narrow rows and then the wide row end their windows.
    assert dataset["rows_dropped"]["layout_change"] == 3
    assert dataset["rows_used"] + sum(dataset["rows_dropped"].values()) == 61


async def test_run_job_fails_before_fitting_when_a_room_is_short(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    rows = _session(0, "kitchen", 1, 50)
    submitted = _spy_on_to_thread(monkeypatch)

    with pytest.raises(train.TrainingDataError, match="office has 0"):
        await train.run_job(client=_FakeClient(rows), job=_job())
    assert submitted == []


async def test_run_job_rejects_a_spec_with_an_unknown_key() -> None:
    with pytest.raises(ValueError, match="normalize"):
        await train.run_job(
            client=_FakeClient([]),
            job=_job(feature_config={"version": FEATURE_VERSION, "normalize": True}),
        )


def test_dataset_arrays_line_up() -> None:
    # Guard the invariant every helper relies on.
    data = asyncio.run(_dataset(("kitchen", 1, 2), ("office", 9, 2)))
    assert len(data.x) == len(data.y) == len(data.receivers) == len(data.sessions)
    assert isinstance(data.x, np.ndarray)
