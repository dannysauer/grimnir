from __future__ import annotations

import asyncio
import json
import time
from contextlib import asynccontextmanager
from datetime import UTC, datetime
from types import SimpleNamespace
from typing import Any

import httpx
import numpy as np
import pytest
from csi_models.features import FeatureConfig, Layout
from volva.model_loader import ActiveModel, ModelHolder

from volva import predict

NOW = 1_000.0
MAX_AGE = 30.0


def _model(
    classes: list[str], classifier: object | None = None, layout: Layout | None = None
) -> ActiveModel:
    return ActiveModel(
        id=1,
        name="test",
        classifier=classifier if classifier is not None else object(),
        feature_config=FeatureConfig(),
        classes=classes,
        created_at=datetime(2026, 6, 1, tzinfo=UTC),
        layout=layout,
    )


def _row(width: int = 2, receiver_id: int = 7, t: float = 0.0) -> dict[str, Any]:
    return {
        "time": datetime.fromtimestamp(1_780_000_000 + t, tz=UTC).isoformat(),
        "receiver_id": receiver_id,
        "bandwidth": 20,
        "amplitude": [1.0] * width,
        "phase": [0.0] * width,
    }


def _receivers(*vote_lists: list[tuple[predict.Vote, float]]) -> dict[int, predict._ReceiverState]:
    receivers: dict[int, predict._ReceiverState] = {}
    for rid, votes in enumerate(vote_lists, start=1):
        rs = predict._ReceiverState()
        rs.votes.extend(votes)
        receivers[rid] = rs
    return receivers


ROOMS = ["empty", "garage", "kitchen"]


def test_aggregate_marks_every_receiver_winner_present() -> None:
    receivers = _receivers(
        [("kitchen", NOW), ("kitchen", NOW), ("garage", NOW)],
        [("garage", NOW)],
    )

    state, rooms = predict._aggregate(receivers, ROOMS, NOW, MAX_AGE)

    assert state == "occupied"
    assert rooms == {"garage": {"human_count": 1}, "kitchen": {"human_count": 1}}


# Verifies GRM-027: an empty-house prediction reports every room at zero, and
# "empty" is a state, not a room.
def test_aggregate_reports_an_empty_house_as_every_room_at_zero() -> None:
    receivers = _receivers([("empty", NOW)], [(None, NOW), ("empty", NOW), ("empty", NOW)])

    state, rooms = predict._aggregate(receivers, ROOMS, NOW, MAX_AGE)

    assert state == "empty"
    assert rooms == {"garage": {"human_count": 0}, "kitchen": {"human_count": 0}}


def test_aggregate_prefers_a_room_over_another_receivers_empty() -> None:
    receivers = _receivers([("empty", NOW)], [("kitchen", NOW)])

    state, rooms = predict._aggregate(receivers, ROOMS, NOW, MAX_AGE)

    assert state == "occupied"
    assert rooms == {"garage": {"human_count": 0}, "kitchen": {"human_count": 1}}


# Verifies GRM-027: one unsure receiver is enough to withhold "empty".
@pytest.mark.parametrize(
    "vote_lists",
    [
        [[("empty", NOW)], [(None, NOW)]],
        [[("empty", NOW)], [(None, NOW), ("kitchen", NOW), (None, NOW)]],
    ],
    ids=["one-unsure", "one-mostly-unsure"],
)
def test_aggregate_wont_call_the_house_empty_while_a_receiver_is_unsure(
    vote_lists: list[list[tuple[predict.Vote, float]]],
) -> None:
    state, rooms = predict._aggregate(_receivers(*vote_lists), ROOMS, NOW, MAX_AGE)

    assert state == "unknown"
    assert rooms == {}


@pytest.mark.parametrize(
    ("votes", "winner"),
    [
        ([(None, NOW - 2), ("kitchen", NOW - 1)], "kitchen"),
        (
            [("empty", NOW - 4), ("empty", NOW - 3), ("garage", NOW - 2), ("garage", NOW - 1)],
            "garage",
        ),
    ],
)
def test_a_tied_receiver_goes_with_its_newest_vote(
    votes: list[tuple[predict.Vote, float]], winner: str
) -> None:
    assert predict._receiver_winner(votes, NOW, MAX_AGE) == (True, winner)


def test_aggregate_ignores_a_vote_for_a_room_the_model_lacks() -> None:
    state, rooms = predict._aggregate(_receivers([("office", NOW)]), ROOMS, NOW, MAX_AGE)

    assert state == "unknown"
    assert rooms == {}


def test_aggregate_ignores_votes_older_than_the_max_age() -> None:
    receivers = _receivers(
        [("kitchen", NOW - MAX_AGE - 1)],
        [("garage", NOW - MAX_AGE)],
    )

    state, rooms = predict._aggregate(receivers, ROOMS, NOW, MAX_AGE)

    assert state == "occupied"
    assert rooms == {"garage": {"human_count": 1}, "kitchen": {"human_count": 0}}


@pytest.mark.parametrize(
    "vote_lists",
    [
        [],
        [[]],
        [[("kitchen", NOW - MAX_AGE - 1)]],
        [[(None, NOW), (None, NOW), ("kitchen", NOW)]],
    ],
    ids=["no-receivers", "no-votes", "only-stale-votes", "mostly-unsure"],
)
def test_aggregate_reports_unknown_without_a_confident_fresh_vote(
    vote_lists: list[list[tuple[predict.Vote, float]]],
) -> None:
    state, rooms = predict._aggregate(_receivers(*vote_lists), ROOMS, NOW, MAX_AGE)

    assert state == "unknown"
    assert rooms == {}


# Verifies GRM-028: no model, or no fresh vote (as when the CSI stream has
# been down longer than VOTE_MAX_AGE_S), means unknown with no rooms.
@pytest.mark.parametrize(
    ("has_model", "vote_age"), [(False, 0.0), (True, MAX_AGE + 1)], ids=["no-model", "no-stream"]
)
def test_envelope_is_unknown_without_a_model_or_fresh_votes(
    has_model: bool, vote_age: float
) -> None:
    live = predict.LiveState(receivers=_receivers([("kitchen", NOW - vote_age)]), model_id=1)
    model = _model(ROOMS) if has_model else None

    envelope = predict.build_envelope(model, live, now=NOW, vote_max_age_s=MAX_AGE, ttl_s=60)

    assert envelope["state"] == "unknown"
    assert envelope["rooms"] == {}
    assert envelope["model_id"] == (1 if has_model else None)
    assert envelope["ttl_seconds"] == 60


def test_envelope_ignores_votes_cast_by_the_previous_model() -> None:
    # The holder swapped models while the stream was silent, so stream_loop
    # hasn't reset the votes yet.
    live = predict.LiveState(receivers=_receivers([("kitchen", NOW)]), model_id=1)
    new_model = _model(ROOMS)
    new_model.id = 2

    envelope = predict.build_envelope(new_model, live, now=NOW, vote_max_age_s=MAX_AGE, ttl_s=60)

    assert envelope["state"] == "unknown"
    assert envelope["model_id"] == 2


class _ProbaClassifier:
    classes_ = np.array(["empty", "kitchen"])

    def __init__(self, proba: list[float]) -> None:
        self._proba = np.array([proba])

    def predict(self, features: np.ndarray) -> np.ndarray:
        return self.classes_[[int(np.argmax(self._proba[0]))]]

    def predict_proba(self, features: np.ndarray) -> np.ndarray:
        return self._proba


@pytest.mark.parametrize(
    ("proba", "min_confidence", "expected"),
    [
        ([0.3, 0.7], 0.0, "kitchen"),
        ([0.3, 0.7], 0.7, "kitchen"),
        ([0.4, 0.6], 0.7, None),
        ([0.9, 0.1], 0.5, "empty"),
    ],
)
def test_predict_once_withholds_an_unsure_vote(
    monkeypatch: pytest.MonkeyPatch,
    proba: list[float],
    min_confidence: float,
    expected: str | None,
) -> None:
    monkeypatch.setattr(predict, "extract_features", lambda buf, cfg: np.zeros(3))
    model = _model(["empty", "kitchen"], _ProbaClassifier(proba))

    assert predict._predict_once(model, [], min_confidence) == expected


def test_handle_row_rejects_row_without_receiver_id() -> None:
    receivers: dict[int, predict._ReceiverState] = {}

    changed = predict._handle_row({"rssi": -40}, _model(ROOMS), receivers, 5, 0.0)

    assert changed is False
    assert receivers == {}


def test_handle_row_buffers_until_window_is_full(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(predict, "_predict_once", lambda model, buf, conf: "kitchen")
    model = _model(ROOMS)
    receivers: dict[int, predict._ReceiverState] = {}

    for _ in range(2):
        assert predict._handle_row(_row(), model, receivers, 3, 0.0) is False
    assert len(receivers[7].buf) == 2

    changed = predict._handle_row(_row(), model, receivers, 3, 0.0)

    assert changed is True
    assert receivers[7].buf == []  # window consumed
    assert [vote for vote, _ in receivers[7].votes] == ["kitchen"]


def test_handle_row_clears_window_on_extract_error(monkeypatch: pytest.MonkeyPatch) -> None:
    def _boom(model: object, buf: object, conf: float) -> str:
        raise ValueError("inconsistent window width")

    monkeypatch.setattr(predict, "_predict_once", _boom)
    receivers = {7: predict._ReceiverState()}
    receivers[7].buf = [_row(), _row()]
    receivers[7].layout = (20, 2, 0)

    changed = predict._handle_row(_row(), _model(ROOMS), receivers, 3, 0.0)

    assert changed is False
    assert receivers[7].buf == []  # window dropped so a bad frame can't wedge it
    assert list(receivers[7].votes) == []


def _dropped(reason: str) -> float:
    return predict.csi_rows_dropped.labels(reason=reason)._value.get()


def test_handle_row_drops_and_counts_a_row_it_cannot_use(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(predict, "_predict_once", lambda model, buf, conf: "kitchen")
    receivers: dict[int, predict._ReceiverState] = {}
    before = _dropped("bad_row")

    changed = predict._handle_row(_row(width=0), _model(ROOMS), receivers, 3, 0.0)

    assert changed is False
    assert receivers == {}
    assert _dropped("bad_row") == before + 1


def test_handle_row_drops_rows_of_a_layout_the_model_was_not_trained_on(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(predict, "_predict_once", lambda model, buf, conf: "kitchen")
    model = _model(ROOMS, layout=(20, 2, 0))
    receivers: dict[int, predict._ReceiverState] = {}
    before = _dropped("other_layout")

    assert predict._handle_row(_row(width=4), model, receivers, 3, 0.0) is False
    assert predict._handle_row(_row(width=2), model, receivers, 3, 0.0) is False

    assert _dropped("other_layout") == before + 1
    assert len(receivers[7].buf) == 1


def test_a_row_in_another_layout_ends_the_window_as_in_training(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Nornir discards a partial window at any layout change, so widths
    # 2, 2, 4, 2 with a three-row window make no training window, and must
    # make no vote either.
    votes: list[int] = []
    monkeypatch.setattr(
        predict, "_predict_once", lambda model, buf, conf: votes.append(len(buf)) or "kitchen"
    )
    model = _model(ROOMS, layout=(20, 2, 0))
    receivers: dict[int, predict._ReceiverState] = {}
    before = _dropped("layout_change")

    for width in (2, 2, 4, 2):
        predict._handle_row(_row(width=width), model, receivers, 3, 0.0)

    assert votes == []
    assert _dropped("layout_change") == before + 2

    for width in (2, 2):
        predict._handle_row(_row(width=width), model, receivers, 3, 0.0)

    assert votes == [3]


def test_handle_row_ends_the_window_when_a_receivers_layout_changes(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    votes: list[int] = []

    def _vote(model: object, buf: list[dict[str, Any]], conf: float) -> str:
        votes.append(len(buf[0]["amplitude"]))
        return "kitchen"

    monkeypatch.setattr(predict, "_predict_once", _vote)
    model = _model(ROOMS)  # records no layout, so any one layout per window
    receivers: dict[int, predict._ReceiverState] = {}
    before = _dropped("layout_change")

    for row in [_row(2), _row(2), _row(4), _row(4), _row(4)]:
        predict._handle_row(row, model, receivers, 3, 0.0)

    assert _dropped("layout_change") == before + 2
    assert votes == [4]  # the one full window is all width 4


def test_handle_row_ends_the_window_when_a_receiver_goes_quiet(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(predict, "_predict_once", lambda model, buf, conf: "kitchen")
    model = _model(ROOMS)
    receivers: dict[int, predict._ReceiverState] = {}
    before = _dropped("gap")

    for t in [0.0, 0.1, 61.0]:  # a minute of silence before the third row
        assert predict._handle_row(_row(t=t), model, receivers, 3, 0.0) is False

    assert _dropped("gap") == before + 2
    assert len(receivers[7].buf) == 1


class _RecordingFreki:
    """Records each PUT, can fail the first few, and stops the loop after a count."""

    def __init__(self, stop: asyncio.Event, stop_after: int, fail_first: int = 0) -> None:
        self.puts: list[dict[str, Any]] = []
        self.on_put: Any = None
        self._stop = stop
        self._stop_after = stop_after
        self._fail_first = fail_first

    async def put(self, url: str, json: dict[str, Any]) -> httpx.Response:
        self.puts.append(json)
        if self.on_put:
            self.on_put(len(self.puts))
        if len(self.puts) >= self._stop_after:
            self._stop.set()
        status = 422 if len(self.puts) <= self._fail_first else 204
        return httpx.Response(status, text="bad", request=httpx.Request("PUT", url))


async def _run_publish_loop(
    monkeypatch: pytest.MonkeyPatch,
    live: predict.LiveState,
    holder: ModelHolder,
    *,
    freki: _RecordingFreki,
    stop: asyncio.Event,
    interval_s: float,
) -> list[dict[str, Any]]:
    monkeypatch.setattr(predict, "PUBLISH_TICK_S", 0.01)
    await asyncio.wait_for(
        predict.publish_loop(
            freki,  # type: ignore[arg-type]
            holder,
            live,
            stop,
            publish_interval_s=interval_s,
            ttl_s=60,
            vote_max_age_s=3600,
        ),
        timeout=5,
    )
    return freki.puts


def _holder_and_live(*votes: predict.Vote) -> tuple[ModelHolder, predict.LiveState]:
    holder = ModelHolder()
    holder.set(_model(ROOMS))
    now = time.monotonic()
    live = predict.LiveState(receivers=_receivers([(v, now) for v in votes]), model_id=1)
    return holder, live


# Verifies GRM-026's publishing half: an unchanged prediction is republished
# on the interval, so it doesn't go stale while Völva is running.
async def test_publish_loop_republishes_an_unchanged_prediction(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    holder, live = _holder_and_live("kitchen")
    stop = asyncio.Event()

    puts = await _run_publish_loop(
        monkeypatch, live, holder, freki=_RecordingFreki(stop, 2), stop=stop, interval_s=0.05
    )

    assert [p["state"] for p in puts] == ["occupied", "occupied"]
    assert puts[0]["rooms"] == puts[1]["rooms"]


# Verifies GRM-026: an interval shorter than the tick still republishes on
# time, so a short TTL doesn't lapse while Völva is healthy.
async def test_a_short_interval_is_not_held_back_by_the_tick(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(predict, "PUBLISH_TICK_S", 30.0)
    holder, live = _holder_and_live("kitchen")
    stop = asyncio.Event()
    freki = _RecordingFreki(stop, 2)

    await asyncio.wait_for(
        predict.publish_loop(
            freki,  # type: ignore[arg-type]
            holder,
            live,
            stop,
            publish_interval_s=0.05,
            ttl_s=60,
            vote_max_age_s=3600,
        ),
        timeout=5,
    )

    assert len(freki.puts) == 2


async def test_publish_loop_publishes_a_change_before_the_interval(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    holder, live = _holder_and_live("kitchen")
    stop = asyncio.Event()
    freki = _RecordingFreki(stop, 2)

    def _person_leaves(count: int) -> None:
        if count == 1:
            live.receivers[1].votes.append(("empty", time.monotonic()))
            live.receivers[1].votes.append(("empty", time.monotonic()))

    freki.on_put = _person_leaves

    puts = await _run_publish_loop(
        monkeypatch, live, holder, freki=freki, stop=stop, interval_s=3600
    )

    assert [p["state"] for p in puts] == ["occupied", "empty"]


async def test_publish_loop_retries_after_a_refused_publish(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    holder, live = _holder_and_live("kitchen")
    stop = asyncio.Event()

    puts = await _run_publish_loop(
        monkeypatch,
        live,
        holder,
        freki=_RecordingFreki(stop, 3, fail_first=2),
        stop=stop,
        interval_s=3600,
    )

    assert len(puts) == 3  # two refusals, then the same envelope succeeds
    assert puts[0]["rooms"] == puts[2]["rooms"]


# Verifies GRM-028's no-model half end to end through the publisher.
async def test_publish_loop_publishes_unknown_with_no_model(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    stop = asyncio.Event()

    puts = await _run_publish_loop(
        monkeypatch,
        predict.LiveState(),
        ModelHolder(),
        freki=_RecordingFreki(stop, 1),
        stop=stop,
        interval_s=60,
    )

    assert puts == [
        {
            "timestamp": puts[0]["timestamp"],
            "model_id": None,
            "state": "unknown",
            "rooms": {},
            "ttl_seconds": 60,
        }
    ]


class _FakeSource:
    def __init__(self, rows: list[dict[str, Any]], response: httpx.Response) -> None:
        self._rows = rows
        self.response = response

    async def aiter_sse(self) -> Any:
        for row in self._rows:
            yield SimpleNamespace(event="message", data=json.dumps(row))
        raise httpx.ReadError("stream dropped")


def _fake_connect(sessions: list[_FakeSource], stop: asyncio.Event) -> Any:
    @asynccontextmanager
    async def _connect(*args: Any, **kwargs: Any) -> Any:
        if not sessions:
            stop.set()
            raise httpx.ConnectError("no more sessions")
        yield sessions.pop(0)

    return _connect


def _ok() -> httpx.Response:
    return httpx.Response(200, request=httpx.Request("GET", "http://freki/api/csi-stream"))


async def test_stream_loop_resets_votes_on_a_model_swap_and_keeps_them_over_a_reconnect(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(predict, "_predict_once", lambda model, buf, conf: "kitchen")
    holder = ModelHolder()
    holder.set(_model(ROOMS))
    live = predict.LiveState(receivers=_receivers([("garage", NOW)]), model_id=99)
    stop = asyncio.Event()
    rows = [_row(), _row(), _row()]
    # The first session casts one vote and leaves a partial window; the second
    # finds the partial window gone and the vote still there.
    sessions = [_FakeSource(rows[:3] + rows[:1], _ok()), _FakeSource([], _ok())]
    monkeypatch.setattr(predict, "aconnect_sse", _fake_connect(sessions, stop))

    await asyncio.wait_for(
        predict.stream_loop(
            None,  # type: ignore[arg-type]
            holder,
            live,
            stop,
            window_size=3,
            reconnect_backoff_s=0.01,
        ),
        timeout=5,
    )

    assert live.model_id == 1
    assert set(live.receivers) == {7}  # the old model's receiver 1 is gone
    assert [v for v, _ in live.receivers[7].votes] == ["kitchen"]
    assert live.receivers[7].buf == []


async def test_stream_loop_treats_an_error_status_as_a_lost_stream(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    holder = ModelHolder()
    holder.set(_model(ROOMS))
    live = predict.LiveState()
    stop = asyncio.Event()
    bad = httpx.Response(503, request=httpx.Request("GET", "http://freki/api/csi-stream"))
    sessions = [_FakeSource([_row()], bad)]
    monkeypatch.setattr(predict, "aconnect_sse", _fake_connect(sessions, stop))

    await asyncio.wait_for(
        predict.stream_loop(
            None,  # type: ignore[arg-type]
            holder,
            live,
            stop,
            window_size=1,
            reconnect_backoff_s=0.01,
        ),
        timeout=5,
    )

    assert live.receivers == {}
