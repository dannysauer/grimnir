"""The client-header guard as installed on the real Freki app."""

from __future__ import annotations

import os
import re

import httpx
import pytest
from csi_models.client_header import CLIENT_HEADER

# freki.main reads DATABASE_URL at import time. Nothing here touches the
# database: ASGITransport doesn't run the lifespan, and the guard answers first.
os.environ.setdefault("DATABASE_URL", "postgresql+asyncpg://unused@localhost/unused")

from fastapi.routing import APIRoute  # noqa: E402
from freki.client_guard import OPENAPI_SCHEME, ClientHeaderMiddleware  # noqa: E402
from freki.main import app  # noqa: E402
from starlette.responses import PlainTextResponse  # noqa: E402
from starlette.types import Receive, Scope, Send  # noqa: E402


@pytest.fixture
async def client() -> httpx.AsyncClient:
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://freki.test") as http:
        yield http


# Verifies GRM-035 on the shipped app, not a stand-in.
async def test_real_app_rejects_a_write_without_the_header(client: httpx.AsyncClient) -> None:
    response = await client.post("/api/rooms", json={"name": "office", "floor": 1})

    assert response.status_code == 403
    assert CLIENT_HEADER in response.json()["detail"]


# Verifies GRM-035: every route that can change state sits under /api/, where
# the guard applies. A new route elsewhere would fail this test.
def test_every_state_changing_route_is_under_api() -> None:
    outside = [
        (route.path, sorted(route.methods - {"GET", "HEAD", "OPTIONS"}))
        for route in app.routes
        if isinstance(route, APIRoute)
        and route.methods - {"GET", "HEAD", "OPTIONS"}
        and not route.path.startswith("/api/")
    ]

    assert outside == []


# The design depends on Freki never approving a cross-origin preflight for the
# client header (see docs/adrs/2026-12-12-require-client-header.md).
async def test_cross_origin_preflight_is_not_approved(client: httpx.AsyncClient) -> None:
    response = await client.options(
        "/api/models/1/activate",
        headers={
            "Origin": "http://attacker.example",
            "Access-Control-Request-Method": "POST",
            "Access-Control-Request-Headers": CLIENT_HEADER.lower(),
        },
    )

    granted = {k for k in response.headers if k.lower().startswith("access-control-")}
    assert granted == set()


async def _guard_rejects(method: str, path: str) -> bool:
    """Ask the real middleware whether it would reject this request unheadered."""
    reached: list[bool] = []

    async def downstream(scope: Scope, receive: Receive, send: Send) -> None:
        reached.append(True)
        await PlainTextResponse("ok")(scope, receive, send)

    guarded = ClientHeaderMiddleware(downstream)
    transport = httpx.ASGITransport(app=guarded)
    async with httpx.AsyncClient(transport=transport, base_url="http://freki.test") as http:
        response = await http.request(method.upper(), re.sub(r"\{[^}]+\}", "1", path))
    return response.status_code == 403 and not reached


# Verifies GRM-035 in the schema: the header is declared on exactly the
# operations the middleware rejects without it, so /docs can send it and other
# clients can see it. The rule comes from the middleware, not a copy here.
async def test_openapi_declares_the_header_where_the_guard_requires_it(
    client: httpx.AsyncClient,
) -> None:
    schema = (await client.get("/openapi.json")).json()

    scheme = schema["components"]["securitySchemes"][OPENAPI_SCHEME]
    assert (scheme["type"], scheme["in"], scheme["name"]) == ("apiKey", "header", CLIENT_HEADER)

    for path, operations in schema["paths"].items():
        for method, operation in operations.items():
            declared = any(OPENAPI_SCHEME in req for req in operation.get("security", []))
            assert declared == await _guard_rejects(method, path), (method, path)


# Behind a path prefix, the schema still tells /docs where the API lives.
async def test_openapi_keeps_servers_under_a_root_path() -> None:
    app.openapi_schema = None
    try:
        transport = httpx.ASGITransport(app=app, root_path="/grimnir")
        async with httpx.AsyncClient(transport=transport, base_url="http://freki.test") as http:
            schema = (await http.get("/grimnir/openapi.json")).json()
        assert {"url": "/grimnir"} in schema.get("servers", [])
        assert OPENAPI_SCHEME in schema["components"]["securitySchemes"]
    finally:
        app.openapi_schema = None
        app.servers = [s for s in app.servers if s.get("url") != "/grimnir"]


async def test_docs_page_keeps_the_entered_header(client: httpx.AsyncClient) -> None:
    page = await client.get("/docs")

    assert page.status_code == 200
    assert '"persistAuthorization": true' in page.text


# Verifies GRM-036 on the shipped app: every response, including the client
# guard's 403, tells browsers not to frame Freki.
@pytest.mark.parametrize(
    ("method", "path"), [("GET", "/health"), ("GET", "/docs"), ("POST", "/api/rooms")]
)
async def test_real_app_responses_block_framing(
    client: httpx.AsyncClient, method: str, path: str
) -> None:
    response = await client.request(method, path)

    assert response.headers["X-Frame-Options"] == "DENY"
    assert response.headers["Content-Security-Policy"] == "frame-ancestors 'none'"
