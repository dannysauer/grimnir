"""Error bodies, the request size limit, and the cap on open streams."""

from __future__ import annotations

import asyncio
import json
import os
from collections.abc import AsyncIterator
from pathlib import Path
from typing import Any

import httpx
import pytest
from csi_models import CLIENT_HEADER
from fastapi import FastAPI, HTTPException
from pydantic import BaseModel
from sqlalchemy.exc import DBAPIError
from starlette.exceptions import HTTPException as StarletteHTTPException
from starlette.types import Message, Scope

# freki.main reads DATABASE_URL at import time; nothing here uses it.
os.environ.setdefault("DATABASE_URL", "postgresql+asyncpg://unused@localhost/unused")

from freki.body_limit import MAX_BODY_BYTES  # noqa: E402
from freki.errors import install_error_handlers  # noqa: E402
from freki.main import _Frontend, app  # noqa: E402
from freki.routers import stream  # noqa: E402
from freki.sse import EventStream  # noqa: E402

from freki import sse  # noqa: E402


class _Body(BaseModel):
    values: list[int]


class _Refusal(Exception):
    def __init__(self, sqlstate: str | None) -> None:
        super().__init__("refused")
        self.sqlstate = sqlstate


def _broken_app() -> FastAPI:
    broken = FastAPI()
    install_error_handlers(broken)

    @broken.get("/status/{status}")
    async def status(status: int) -> None:
        raise HTTPException(status, "text", headers={"X-Kept": "yes"})

    @broken.get("/database/{sqlstate}")
    async def database(sqlstate: str) -> None:
        raise DBAPIError("SELECT 1", None, _Refusal(sqlstate))

    @broken.get("/unencodable")
    async def unencodable() -> None:
        refusal = _Refusal(None)
        refusal.__cause__ = ValueError("value out of int32 range")
        raise DBAPIError("SELECT 1", None, refusal)

    @broken.get("/crash")
    async def crash() -> None:
        raise RuntimeError("secret detail")

    @broken.post("/body")
    async def body(body: _Body) -> None:
        return None

    return broken


@pytest.fixture
async def broken() -> AsyncIterator[httpx.AsyncClient]:
    transport = httpx.ASGITransport(app=_broken_app(), raise_app_exceptions=False)
    async with httpx.AsyncClient(transport=transport, base_url="http://127.0.0.1") as http:
        yield http


@pytest.fixture
async def real() -> AsyncIterator[httpx.AsyncClient]:
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app),
        base_url="http://127.0.0.1",
        headers={CLIENT_HEADER: "tests"},
    ) as http:
        yield http


@pytest.mark.parametrize(
    ("status", "code"), [(404, "not_found"), (409, "conflict"), (503, "busy"), (418, "error")]
)
async def test_an_error_gets_the_code_for_its_status(
    broken: httpx.AsyncClient, status: int, code: str
) -> None:
    response = await broken.get(f"/status/{status}")

    assert response.status_code == status
    assert response.json() == {"detail": "text", "code": code}
    assert response.headers["x-kept"] == "yes"


@pytest.mark.parametrize(
    ("sqlstate", "status", "code"),
    [
        ("22003", 422, "invalid_value"),
        ("23505", 409, "conflict"),
        ("57014", 500, "internal_error"),  # a timeout isn't the client's doing
    ],
)
async def test_only_a_refused_value_is_blamed_on_the_client(
    broken: httpx.AsyncClient, sqlstate: str, status: int, code: str
) -> None:
    response = await broken.get(f"/database/{sqlstate}")

    assert (response.status_code, response.json()["code"]) == (status, code)


async def test_a_value_the_driver_cannot_encode_is_blamed_on_the_client(
    broken: httpx.AsyncClient,
) -> None:
    response = await broken.get("/unencodable")

    assert (response.status_code, response.json()["code"]) == (422, "invalid_value")


async def test_a_crash_says_nothing_about_its_cause(broken: httpx.AsyncClient) -> None:
    response = await broken.get("/crash")

    assert response.status_code == 500
    assert response.json() == {"detail": "Internal server error", "code": "internal_error"}


async def test_a_validation_error_is_short_and_leaves_out_the_input(
    broken: httpx.AsyncClient,
) -> None:
    response = await broken.post("/body", json={"values": ["not a number"] * 1_000})

    assert response.json()["code"] == "validation_failed"
    assert len(response.json()["detail"]) == 20
    assert "not a number" not in response.text


async def test_a_null_character_in_a_file_path_is_a_404(tmp_path: Path) -> None:
    files = _Frontend(directory=tmp_path, html=True)

    with pytest.raises(StarletteHTTPException) as refused:
        await files.get_response("a\x00b", {"type": "http", "method": "GET", "headers": []})

    assert refused.value.status_code == 404


# Verifies GRM-053.
@pytest.mark.parametrize("declared", [True, False])
async def test_a_large_body_is_refused(real: httpx.AsyncClient, declared: bool) -> None:
    sent = 0

    async def chunks() -> AsyncIterator[bytes]:
        nonlocal sent
        for _ in range(64):
            sent += MAX_BODY_BYTES // 2
            yield b" " * (MAX_BODY_BYTES // 2)

    headers = {"content-length": str(32 * MAX_BODY_BYTES)} if declared else {}
    response = await real.post("/api/labels", content=chunks(), headers=headers)

    assert (response.status_code, response.json()["code"]) == (413, "too_large")
    # A declared length is refused unread; otherwise reading stops at the limit.
    assert sent == 0 if declared else sent <= 1.5 * MAX_BODY_BYTES


async def test_a_body_at_the_limit_is_read(real: httpx.AsyncClient) -> None:
    response = await real.post("/api/labels", content=b" " * MAX_BODY_BYTES)

    assert response.status_code == 422


async def _open(stream: EventStream, started: asyncio.Event) -> list[Message]:
    sent: list[Message] = []

    async def receive() -> Message:
        await asyncio.Event().wait()
        raise AssertionError("unreachable")

    async def send(message: Message) -> None:
        sent.append(message)
        started.set()

    scope: Scope = {"type": "http", "method": "GET", "asgi": {"spec_version": "2.3"}}
    await stream(scope, receive, send)
    return sent


async def _endless() -> AsyncIterator[str]:
    yield "data: 1\n\n"
    await asyncio.Event().wait()


# Verifies GRM-053.
async def test_streams_are_capped_for_each_endpoint(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(sse, "MAX_STREAMS_PER_ENDPOINT", 1)
    started = asyncio.Event()
    first = asyncio.create_task(_open(EventStream("/a", _endless()), started))
    await started.wait()

    refused = await _open(EventStream("/a", _endless()), asyncio.Event())
    assert refused[0]["status"] == 503
    assert b"too_many_streams" in refused[1]["body"]

    other_started = asyncio.Event()
    other = asyncio.create_task(_open(EventStream("/b", _endless()), other_started))
    await asyncio.wait_for(other_started.wait(), timeout=5)

    # Closing a stream frees its place, even when it ends by cancellation.
    for task in (first, other):
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
    assert sse._open_streams.total() == 0


# Verifies GRM-053 on the shipped routes.
@pytest.mark.parametrize("url", ["/api/stream", "/api/csi-stream", "/api/predictions/stream"])
async def test_a_full_stream_endpoint_answers_503(
    real: httpx.AsyncClient, monkeypatch: pytest.MonkeyPatch, url: str
) -> None:
    monkeypatch.setitem(sse._open_streams, url, sse.MAX_STREAMS_PER_ENDPOINT)

    response = await real.get(url)

    assert (response.status_code, response.json()["code"]) == (503, "too_many_streams")
    assert response.headers["retry-after"]


async def test_the_schema_declares_the_error_body(real: httpx.AsyncClient) -> None:
    schema = (await real.get("/openapi.json")).json()

    responses = schema["paths"]["/api/labels"]["post"]["responses"]
    assert responses["default"]["content"]["application/json"]["schema"]["$ref"].endswith(
        "/ErrorBody"
    )
    assert "code" in schema["components"]["schemas"]["ErrorBody"]["required"]


async def test_a_failing_stream_says_nothing_about_the_cause(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def fail() -> dict[str, Any]:
        raise RuntimeError("secret detail")

    monkeypatch.setattr(stream, "_fetch_snapshot", fail)
    events = stream._event_generator()

    event = await anext(events)
    await events.aclose()

    name, data = event.strip().split("\n")
    assert name == "event: error"
    assert json.loads(data.removeprefix("data: ")) == {
        "detail": "Receiver status is unavailable",
        "code": "internal_error",
    }


def test_every_stream_endpoint_has_the_cap() -> None:
    """A new event stream has to go through EventStream."""
    routers = Path(sse.__file__).parent / "routers"
    assert [p.name for p in routers.glob("*.py") if "StreamingResponse" in p.read_text()] == []
