"""Frame-blocking headers on Freki's responses."""

from __future__ import annotations

import os
import subprocess
import sys

import httpx
import pytest
from fastapi import FastAPI
from fastapi.responses import PlainTextResponse, StreamingResponse
from freki.frame_guard import FrameGuardMiddleware, validate_frame_ancestors


def _app(frame_ancestors: str) -> FastAPI:
    app = FastAPI()
    app.add_middleware(FrameGuardMiddleware, frame_ancestors=frame_ancestors)

    @app.get("/page")
    async def page() -> PlainTextResponse:
        return PlainTextResponse("ok")

    @app.get("/own-csp")
    async def own_csp() -> PlainTextResponse:
        return PlainTextResponse("ok", headers={"Content-Security-Policy": "default-src 'self'"})

    return app


async def _get(frame_ancestors: str, path: str = "/page") -> httpx.Response:
    transport = httpx.ASGITransport(app=_app(frame_ancestors))
    async with httpx.AsyncClient(transport=transport, base_url="http://freki.test") as http:
        return await http.get(path)


# Verifies GRM-036: by default no site may frame Freki.
@pytest.mark.parametrize("configured", ["", "   "])
async def test_default_denies_all_framing(configured: str) -> None:
    response = await _get(configured)

    assert response.headers["X-Frame-Options"] == "DENY"
    assert response.headers["Content-Security-Policy"] == "frame-ancestors 'none'"


# Verifies GRM-036: an allowlist is sent as CSP only, since X-Frame-Options
# can't express one and would override it in older browsers.
async def test_allowlist_is_sent_as_csp_only() -> None:
    response = await _get("'self'   https://ha.example.com")

    assert "X-Frame-Options" not in response.headers
    assert (
        response.headers["Content-Security-Policy"]
        == "frame-ancestors 'self' https://ha.example.com"
    )


# Verifies GRM-036: a route's own CSP can't switch framing protection off,
# in either mode. Browsers enforce every CSP header they receive.
@pytest.mark.parametrize(
    ("configured", "expected"),
    [
        ("", "frame-ancestors 'none'"),
        ("https://ha.example.com", "frame-ancestors https://ha.example.com"),
    ],
)
async def test_route_set_csp_is_kept_alongside_ours(configured: str, expected: str) -> None:
    response = await _get(configured, "/own-csp")

    assert sorted(response.headers.get_list("Content-Security-Policy")) == sorted(
        ["default-src 'self'", expected]
    )


async def test_streamed_response_gets_the_headers() -> None:
    app = FastAPI()
    app.add_middleware(FrameGuardMiddleware, frame_ancestors="")

    @app.get("/stream")
    async def stream() -> StreamingResponse:
        async def chunks():
            yield b"data: 1\n\n"
            yield b"data: 2\n\n"

        return StreamingResponse(chunks(), media_type="text/event-stream")

    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://freki.test") as http:
        response = await http.get("/stream")

    assert response.text == "data: 1\n\ndata: 2\n\n"
    assert response.headers["X-Frame-Options"] == "DENY"


@pytest.mark.parametrize(
    "bad",
    [
        "'self'; script-src *",
        "https://a.example, https://b.example",
        "x\r\nSet-Cookie: y",
        "*",
        "https://ha.example.com *",
        "https://hä.example.com",
        "https://ha.example.com\x00",
        "https:",
        "https://*.example.com",
    ],
)
def test_values_that_could_break_the_header_are_refused(bad: str) -> None:
    with pytest.raises(ValueError, match="FRAME_ANCESTORS"):
        validate_frame_ancestors(bad)


# A bad value stops Freki when it loads. Under uvicorn, an error raised while
# the app first builds its middleware is logged and the server starts anyway.
def test_bad_setting_stops_freki_at_import() -> None:
    env = {
        **os.environ,
        "DATABASE_URL": "postgresql+asyncpg://unused@localhost/unused",
        "FRAME_ANCESTORS": "*",
    }
    result = subprocess.run(
        [sys.executable, "-c", "import freki.main"], env=env, capture_output=True, text=True
    )

    assert result.returncode != 0
    assert "FRAME_ANCESTORS" in result.stderr
