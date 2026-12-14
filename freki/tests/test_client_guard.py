"""The client-header guard on state-changing API requests."""

from __future__ import annotations

import httpx
import pytest
from csi_models.client_header import CLIENT_HEADER
from fastapi import FastAPI
from freki.client_guard import ClientHeaderMiddleware


def _app() -> FastAPI:
    app = FastAPI()
    app.add_middleware(ClientHeaderMiddleware)

    @app.api_route("/api/thing", methods=["GET", "POST", "PUT", "PATCH", "DELETE"])
    async def thing() -> dict[str, str]:
        return {"ok": "yes"}

    @app.post("/not-api")
    async def not_api() -> dict[str, str]:
        return {"ok": "yes"}

    return app


@pytest.fixture
async def client() -> httpx.AsyncClient:
    transport = httpx.ASGITransport(app=_app())
    async with httpx.AsyncClient(transport=transport, base_url="http://freki.test") as http:
        yield http


# Verifies GRM-035: state-changing /api/ requests need the client header.
@pytest.mark.parametrize("method", ["POST", "PUT", "PATCH", "DELETE"])
async def test_state_changing_request_without_header_is_rejected(
    client: httpx.AsyncClient, method: str
) -> None:
    response = await client.request(method, "/api/thing")

    assert response.status_code == 403
    assert CLIENT_HEADER in response.json()["detail"]


# Verifies GRM-035.
async def test_blank_header_is_rejected(client: httpx.AsyncClient) -> None:
    response = await client.post("/api/thing", headers={CLIENT_HEADER: "  "})

    assert response.status_code == 403


@pytest.mark.parametrize("method", ["POST", "PUT", "PATCH", "DELETE"])
async def test_state_changing_request_with_header_passes(
    client: httpx.AsyncClient, method: str
) -> None:
    response = await client.request(method, "/api/thing", headers={CLIENT_HEADER: "test"})

    assert response.status_code == 200


async def test_reads_and_non_api_paths_need_no_header(client: httpx.AsyncClient) -> None:
    assert (await client.get("/api/thing")).status_code == 200
    assert (await client.post("/not-api")).status_code == 200


# Verifies GRM-035: a root_path prefix can't hide an /api/ route from the guard.
async def test_root_path_prefix_is_still_guarded() -> None:
    transport = httpx.ASGITransport(app=_app(), root_path="/grimnir")
    async with httpx.AsyncClient(transport=transport, base_url="http://freki.test") as http:
        response = await http.post("/grimnir/api/thing")

    assert response.status_code == 403


# Verifies GRM-035: methods beyond the usual four are guarded too.
async def test_unlisted_method_is_guarded(client: httpx.AsyncClient) -> None:
    response = await client.request("PROPFIND", "/api/thing")

    assert response.status_code == 403
