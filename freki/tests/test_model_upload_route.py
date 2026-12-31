"""The checks Freki makes on a model upload before reading it, on the real app."""

from __future__ import annotations

import asyncio
import os
from collections.abc import AsyncIterator, Iterator

import httpx
import pytest
from csi_models.client_header import CLIENT_HEADER

# freki.main reads DATABASE_URL at import time; nothing here touches the database.
os.environ.setdefault("DATABASE_URL", "postgresql+asyncpg://unused@localhost/unused")

from freki.db import _get_session  # noqa: E402
from freki.main import app  # noqa: E402
from freki.routers import models  # noqa: E402
from freki.routers.models import MAX_UPLOAD_BODY_BYTES, MAX_UPLOAD_FIELDS  # noqa: E402
from starlette.types import Message, Scope  # noqa: E402

MULTIPART = {"content-type": "multipart/form-data; boundary=b"}
FITS = {**MULTIPART, "content-length": str(MAX_UPLOAD_BODY_BYTES)}


@pytest.fixture(autouse=True)
def _no_database() -> Iterator[None]:
    app.dependency_overrides[_get_session] = lambda: None
    yield
    app.dependency_overrides.clear()


@pytest.fixture
async def client() -> AsyncIterator[httpx.AsyncClient]:
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app),
        base_url="http://127.0.0.1",
        headers={CLIENT_HEADER: "tests"},
    ) as http:
        yield http


async def _post(
    headers: dict[str, str], path: str = "/api/models", *, disconnected: bool = False
) -> tuple[int, bool]:
    """Post an empty body; return the status and whether the app read the body."""
    read = False
    status = 0

    async def receive() -> Message:
        nonlocal read
        if read:
            if disconnected:
                return {"type": "http.disconnect"}
            await asyncio.Event().wait()  # an open connection with nothing more to send
        read = True
        return {"type": "http.request", "body": b"", "more_body": False}

    async def send(message: Message) -> None:
        nonlocal status
        if message["type"] == "http.response.start":
            status = message["status"]

    sent = {"host": "127.0.0.1", CLIENT_HEADER.lower(): "tests", **headers}
    scope: Scope = {
        "type": "http",
        "http_version": "1.1",
        "method": "POST",
        "scheme": "http",
        "path": path,
        "raw_path": path.encode(),
        "root_path": "",
        "query_string": b"",
        "server": ("127.0.0.1", 80),
        "client": ("127.0.0.1", 1),
        "headers": [(k.encode(), v.encode()) for k, v in sent.items()],
    }
    await app(scope, receive, send)
    return status, read


# Verifies GRM-049: Freki turns an oversized upload away without reading it.
# The router also takes the path with a newline after it.
@pytest.mark.parametrize("path", ["/api/models", "/api/models\n"])
async def test_an_oversized_upload_is_refused_unread(path: str) -> None:
    too_big = {**MULTIPART, "content-length": str(MAX_UPLOAD_BODY_BYTES + 1)}

    assert await _post(too_big, path) == (413, False)


async def test_an_upload_at_the_limit_is_read() -> None:
    assert await _post(FITS) == (422, True)  # it lacks every field
    # Only the documented path gets the large limit.
    assert await _post(FITS, "/api/models\n") == (413, False)


@pytest.mark.parametrize(
    "headers",
    [
        {},
        {"transfer-encoding": "chunked"},
        {"transfer-encoding": "chunked", "content-length": "10"},
        {"content-length": "-1"},
    ],
)
async def test_an_upload_must_declare_its_length(headers: dict[str, str]) -> None:
    assert await _post({**MULTIPART, **headers}) == (411, False)


@pytest.mark.parametrize("content_type", ["application/x-www-form-urlencoded", "", "text/plain"])
async def test_an_upload_must_be_multipart(content_type: str) -> None:
    assert await _post({**FITS, "content-type": content_type}) == (415, False)


# Verifies GRM-030 on the route, before the body is read.
async def test_an_upload_without_the_secret_is_refused_unread(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    secret = "right"  # pragma: allowlist secret
    monkeypatch.setattr(models, "MODEL_UPLOAD_SHARED_SECRET", secret)
    header = models.MODEL_UPLOAD_SECRET_HEADER.lower()

    assert await _post(FITS) == (401, False)
    assert await _post({**FITS, header: "wrong"}) == (401, False)
    assert await _post({**FITS, header: secret}) == (422, True)


async def test_an_upload_with_too_many_fields_is_refused(client: httpx.AsyncClient) -> None:
    async def _upload(fields: int) -> int:
        data = {f"field{i}": "x" for i in range(fields)}
        files = {"other": ("f", b"x")}
        return (await client.post("/api/models", data=data, files=files)).status_code

    assert await _upload(MAX_UPLOAD_FIELDS) == 422
    assert await _upload(MAX_UPLOAD_FIELDS + 1) == 400


async def test_an_abandoned_upload_is_not_stored(monkeypatch: pytest.MonkeyPatch) -> None:
    turn = asyncio.Semaphore(1)
    monkeypatch.setattr(models, "_upload_turn", turn)

    # With the client gone, the route stops before checking the fields.
    assert await _post(FITS, disconnected=True) == (400, True)
    assert not turn.locked()
