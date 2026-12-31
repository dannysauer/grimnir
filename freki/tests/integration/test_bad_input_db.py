"""Bad input to the real app, against a real database, is never a 500."""

from __future__ import annotations

import base64
import json
import os
from collections.abc import AsyncIterator
from typing import Any
from urllib.parse import quote

import freki.db
import httpx
import pytest
from csi_models import CLIENT_HEADER, create_session_factory, init_engine
from sqlalchemy import text
from sqlalchemy.exc import DBAPIError, IntegrityError
from sqlalchemy.ext.asyncio import AsyncEngine

# freki.main reads DATABASE_URL at import time; the tests swap in their own.
os.environ.setdefault("DATABASE_URL", "postgresql+asyncpg://unused@localhost/unused")

from freki.main import app  # noqa: E402

START, END = "2026-12-30T00:00:00Z", "2026-12-30T00:10:00Z"
NAIVE = "2026-12-30T00:00:00"
# Valid datetimes that overflow when converted to UTC.
FIRST, LAST = "0001-01-01T00:00:00+14:00", "9999-12-31T23:59:00-10:00"
NUL, SURROGATE = "a\x00b", "\ud800"
TOO_BIG = 2**31  # for an INTEGER column
TOKEN = "t" * 20  # pragma: allowlist secret


@pytest.fixture
async def real_client(
    engine: AsyncEngine, monkeypatch: pytest.MonkeyPatch
) -> AsyncIterator[httpx.AsyncClient]:
    """The shipped app, middleware and error handlers included."""
    factory = create_session_factory(engine)
    monkeypatch.setattr(freki.db, "get_session_factory", lambda: factory)
    async with engine.begin() as conn:
        await conn.execute(text("INSERT INTO rooms (name) VALUES ('a'), ('b')"))
    async with httpx.AsyncClient(
        # As uvicorn does, answer 500 for an exception instead of raising it.
        transport=httpx.ASGITransport(app=app, raise_app_exceptions=False),
        base_url="http://127.0.0.1",
        headers={CLIENT_HEADER: "tests"},
    ) as http:
        yield http


def _label(**changes: Any) -> dict[str, Any]:
    return {"time_start": START, "time_end": END, "room": "a", **changes}


def _job(**changes: Any) -> dict[str, Any]:
    return {"spec": {"time_start": START, "time_end": END, "rooms": ["a", "b"], **changes}}


def _daemon(**changes: Any) -> dict[str, Any]:
    return {"name": "d", "host": "h", **changes}


def _prediction(**changes: Any) -> dict[str, Any]:
    return {
        "timestamp": START,
        "model_id": 1,
        "state": "empty",
        "rooms": {},
        "ttl_seconds": 60,
        **changes,
    }


def _control(**changes: Any) -> dict[str, Any]:
    return {"daemon_id": 1, "claim_token": TOKEN, **changes}


def _data(start: str = START, end: str = END, rooms: str = "a", cursor: str = "") -> str:
    url = f"/api/training-data?time_start={quote(start)}&time_end={quote(end)}&rooms={quote(rooms)}"
    return url + (f"&cursor={cursor}" if cursor else "")


def _nested(depth: int) -> dict[str, Any]:
    value: Any = 1
    for _ in range(depth):
        value = [value]
    return {"a": value}


_DEEP_CURSOR = base64.urlsafe_b64encode(b"[" * 30_000).decode()

BAD_REQUESTS: list[tuple[str, str, Any]] = [
    ("POST", "/api/labels", _label(time_start=NAIVE)),
    ("POST", "/api/labels", _label(time_start=FIRST, time_end=FIRST)),
    ("POST", "/api/labels", _label(time_start=LAST, time_end=LAST)),
    ("POST", "/api/labels", _label(room=NUL)),
    ("POST", "/api/labels", _label(room=SURROGATE)),
    ("POST", "/api/labels", _label(notes=NUL)),
    ("POST", "/api/labels", _label(notes=SURROGATE)),
    ("POST", "/api/labels", _label(notes="n" * 1_001)),
    ("POST", "/api/labels", _label(occupants=-1)),
    ("POST", "/api/labels", _label(occupants=40_000)),
    ("GET", "/api/labels?minutes=2000000000", None),
    ("GET", "/api/labels?minutes=-5", None),
    ("PATCH", f"/api/labels/{TOO_BIG}", {"notes": "x"}),
    ("DELETE", f"/api/labels/{TOO_BIG}", None),
    ("POST", "/api/rooms", {"name": NUL}),
    ("POST", "/api/rooms", {"name": "c", "floor": 40_000}),
    ("PATCH", "/api/rooms/a", {"floor": 40_000}),
    ("PATCH", "/api/rooms/x%00y", {"floor": 1}),
    ("DELETE", "/api/rooms/x%00y", None),
    ("GET", f"/api/history/variance?receiver_id={TOO_BIG}", None),
    ("GET", f"/api/history/snapshot?receiver_id={TOO_BIG}", None),
    ("GET", _data(start=NAIVE), None),
    ("GET", _data(start=FIRST), None),
    ("GET", _data(rooms=NUL), None),
    ("GET", _data(cursor=_DEEP_CURSOR), None),
    ("GET", _data(cursor=base64.urlsafe_b64encode(b"[1]").decode()), None),
    ("GET", _data(start=END, end=START), None),
    ("POST", "/api/training-daemons/heartbeat", _daemon(ip_address="nope")),
    ("POST", "/api/training-daemons/heartbeat", _daemon(name=NUL)),
    ("POST", "/api/training-daemons/heartbeat", _daemon(name="n" * 256)),
    ("POST", "/api/training-daemons/heartbeat", _daemon(host="")),
    ("POST", "/api/training-daemons/heartbeat", _daemon(capabilities={"a": "x" * 9_000})),
    ("POST", "/api/training-daemons/heartbeat", _daemon(capabilities=_nested(32))),
    ("POST", "/api/training-daemons/heartbeat", _daemon(capabilities={"a": float("nan")})),
    ("POST", "/api/training-jobs", _job(time_start=NAIVE)),
    ("POST", "/api/training-jobs", _job(time_end=LAST)),
    ("POST", "/api/training-jobs", _job(hyperparams={"n_estimators": 501})),
    ("POST", "/api/training-jobs", _job(rooms=["a", NUL])),
    ("POST", f"/api/training-jobs/{TOO_BIG}/claim", {"daemon_id": 1}),
    ("POST", "/api/training-jobs/1/claim", {"daemon_id": TOO_BIG}),
    ("POST", "/api/training-jobs/1/heartbeat", _control(daemon_id=TOO_BIG)),
    ("POST", "/api/training-jobs/1/complete", _control(claim_token=TOKEN + "\x00")),
    ("POST", f"/api/training-jobs/{TOO_BIG}/fail", _control(error="e")),
    ("POST", f"/api/training-jobs/{TOO_BIG}/cancel", None),
    ("PUT", "/api/predictions/current", _prediction(timestamp=NAIVE)),
    ("PUT", "/api/predictions/current", _prediction(model_id=TOO_BIG)),
    ("PUT", "/api/predictions/current", _prediction(rooms={NUL: {"human_count": 0}})),
    ("PUT", "/api/predictions/current", _prediction(rooms={SURROGATE: {"human_count": 0}})),
    (
        "PUT",
        "/api/predictions/current",
        _prediction(rooms={f"r{i}": {"human_count": 0} for i in range(257)}),
    ),
    ("GET", f"/api/models/{TOO_BIG}/data", None),
    ("POST", f"/api/models/{TOO_BIG}/activate", None),
]


def _request_id(value: object) -> str:
    return ascii(value)[:60]


# Verifies GRM-052.
@pytest.mark.parametrize(("method", "url", "body"), BAD_REQUESTS, ids=_request_id)
async def test_bad_input_is_a_422_with_a_code(
    real_client: httpx.AsyncClient, method: str, url: str, body: Any
) -> None:
    content = None if body is None else json.dumps(body)

    response = await real_client.request(method, url, content=content)

    assert response.status_code == 422, response.text
    # The request model has to catch it, not the database.
    assert response.json()["code"] == (
        "invalid_cursor" if "cursor=" in url else "validation_failed"
    )
    if "cursor=" in url:
        expected = "cursor must be a next_cursor from an earlier page"
        assert response.json()["detail"] == expected


# Verifies GRM-052.
@pytest.mark.parametrize(
    ("fields", "code"),
    [
        ({"name": NUL}, "validation_failed"),
        ({"name": ""}, "validation_failed"),
        ({"name": "n" * 256}, "validation_failed"),
        ({"training_job_id": str(TOO_BIG)}, "validation_failed"),
        ({"metrics": "[]"}, "validation_failed"),
        ({"metrics": "[" * 30_000}, "validation_failed"),
        ({"metrics": json.dumps(_nested(300))}, "validation_failed"),
        # Only PostgreSQL looks inside free-form JSON.
        ({"metrics": '{"a": NaN}'}, "invalid_value"),
        ({"metrics": '{"a": "\\u0000"}'}, "invalid_value"),
    ],
    ids=_request_id,
)
async def test_a_bad_model_upload_is_a_422_with_a_code(
    real_client: httpx.AsyncClient, fields: dict[str, str], code: str
) -> None:
    data = {"name": "m", "metrics": "{}", "feature_config": '{"version": 1}', **fields}

    response = await real_client.post("/api/models", data=data, files={"model_data": b"m"})

    assert (response.status_code, response.json()["code"]) == (422, code), response.text
    assert (await real_client.get("/api/models")).json() == []  # nothing was stored


async def test_free_form_json_as_deep_as_allowed_can_be_read_back(
    real_client: httpx.AsyncClient,
) -> None:
    body = _daemon(capabilities=_nested(31))

    stored = await real_client.post("/api/training-daemons/heartbeat", json=body)

    assert stored.status_code == 200, stored.text
    listed = (await real_client.get("/api/training-daemons")).json()
    assert listed[0]["capabilities"] == body["capabilities"]


async def test_a_bad_feature_config_is_named_without_its_value(
    real_client: httpx.AsyncClient,
) -> None:
    data = {"name": "m", "metrics": "{}", "feature_config": '{"version": "not-a-version"}'}

    response = await real_client.post("/api/models", data=data, files={"model_data": b"m"})

    assert (response.status_code, response.json()["code"]) == (422, "validation_failed")
    assert response.json()["detail"].startswith("feature_config.version: ")
    assert "not-a-version" not in response.text


async def test_a_feature_config_full_of_mistakes_gets_a_short_answer(
    real_client: httpx.AsyncClient,
) -> None:
    many = json.dumps({f"k{i}": 1 for i in range(300)})
    for bad in (many, json.dumps({"k" * 4_000: 1}), json.dumps({"k" * 100_000: 1})):
        data = {"name": "m", "metrics": "{}", "feature_config": bad}
        response = await real_client.post("/api/models", data=data, files={"model_data": b"m"})
        assert (response.status_code, response.json()["code"]) == (422, "validation_failed")
        assert len(response.content) < 2_500
    # The last one is refused for its length, before anything parses it.
    assert response.json()["detail"][0]["type"] == "string_too_long"


async def test_a_database_error_leaves_out_the_values(migrated_database_url: str) -> None:
    engine = init_engine(migrated_database_url)
    try:
        with pytest.raises(DBAPIError) as refused:
            async with engine.connect() as conn:
                await conn.execute(text("SELECT CAST(:value AS integer)"), {"value": "claim-token"})
        assert "claim-token" not in str(refused.value).split("[SQL")[1]
    finally:
        await engine.dispose()


async def test_a_model_for_an_unknown_job_is_a_conflict(real_client: httpx.AsyncClient) -> None:
    data = {
        "name": "m",
        "metrics": "{}",
        "feature_config": '{"version": 1}',
        "training_job_id": "999",
        "daemon_id": "1",
        "claim_token": TOKEN,
    }

    response = await real_client.post("/api/models", data=data, files={"model_data": b"m"})

    assert (response.status_code, response.json()["code"]) == (409, "conflict")


async def test_a_long_key_is_cut_from_a_validation_error(real_client: httpx.AsyncClient) -> None:
    response = await real_client.put(
        "/api/predictions/current", json={"rooms": {"k" * 50_000: {"human_count": 0}}}
    )

    assert response.status_code == 422
    assert len(response.content) < 2_000


async def test_a_null_character_is_traced_to_its_field(real_client: httpx.AsyncClient) -> None:
    response = await real_client.post("/api/labels", json=_label(notes=NUL))

    assert response.json()["code"] == "validation_failed"
    assert response.json()["detail"][0]["loc"] == ["body", "notes"]


async def test_an_unknown_room_has_its_own_code(real_client: httpx.AsyncClient) -> None:
    label = await real_client.post("/api/labels", json=_label(room="attic"))
    job = await real_client.post("/api/training-jobs", json=_job(rooms=["a", "attic"]))

    assert (label.status_code, label.json()["code"]) == (422, "unknown_room")
    assert (job.status_code, job.json()["code"]) == (422, "unknown_room")


async def test_a_long_or_odd_failure_report_is_kept(
    real_client: httpx.AsyncClient, engine: AsyncEngine
) -> None:
    daemon = (await real_client.post("/api/training-daemons/heartbeat", json=_daemon())).json()
    job = (await real_client.post("/api/training-jobs", json=_job())).json()
    url = f"/api/training-jobs/{job['id']}"
    claim = (await real_client.post(f"{url}/claim", json={"daemon_id": daemon["id"]})).json()
    report = {
        "daemon_id": daemon["id"],
        "claim_token": claim["claim_token"],
        "error": NUL + SURROGATE + "x" * 5_000,
    }

    response = await real_client.post(f"{url}/fail", content=json.dumps(report))

    assert response.status_code == 200, response.text
    assert response.json()["error"].startswith("ab?x")
    assert len(response.json()["error"]) == 4_000


async def test_the_database_refuses_a_negative_occupant_count(engine: AsyncEngine) -> None:
    async with engine.begin() as conn:
        await conn.execute(text("INSERT INTO rooms (name) VALUES ('a')"))
    with pytest.raises(IntegrityError, match="labels_occupants_not_negative"):
        async with engine.begin() as conn:
            await conn.execute(
                text(
                    "INSERT INTO labels (time_start, time_end, room, occupants) "
                    "VALUES (now(), now() + interval '1 minute', 'a', -1)"
                )
            )
