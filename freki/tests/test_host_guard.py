"""Tests for the Host header check in freki.host_guard."""

from __future__ import annotations

import os
import subprocess
import sys

import httpx
import pytest
from csi_models.client_header import CLIENT_HEADER

# freki.main reads DATABASE_URL at import time. Nothing here touches the
# database: ASGITransport doesn't run the lifespan, and the guard answers first.
os.environ.setdefault("DATABASE_URL", "postgresql+asyncpg://unused@localhost/unused")

from freki.host_guard import (  # noqa: E402
    HostGuardMiddleware,
    host_is_allowed,
    parse_allowed_hosts,
)
from freki.main import app  # noqa: E402
from starlette.responses import PlainTextResponse  # noqa: E402
from starlette.types import Receive, Scope, Send  # noqa: E402

LISTED = parse_allowed_hosts("freki, grimnir.lan, *.home.example")


@pytest.mark.parametrize(
    "header",
    [
        "127.0.0.1",
        "127.0.0.1:8000",
        "10.42.0.17:8000",
        "[::1]:8000",
        "[fd00::5]",
        "localhost",
        "LOCALHOST:8000",
        "freki",
        "freki:8000",
        "Grimnir.LAN",
        "grimnir.lan.",
        "dash.home.example:443",
        "a.b.home.example",
    ],
)
def test_allowed_hosts(header: str) -> None:
    assert host_is_allowed(header, LISTED)


@pytest.mark.parametrize(
    "header",
    [
        "",
        "attacker.example",
        "attacker.example:8000",
        "home.example",
        "evilhome.example",
        "freki.attacker.example",
        "grimnir.lan.attacker.example",
        "localhost.attacker.example",
        "127.0.0.1.nip.io",
        "[::1",
        "freki:8000:1",
        "attacker.example:80:a.home.example",
        "[::1]attacker.example",
        "freki\t",
        " freki",
        "freki:",
        "freki:123456",
    ],
)
def test_rejected_hosts(header: str) -> None:
    assert not host_is_allowed(header, LISTED)


def test_unset_allows_only_ips_and_localhost() -> None:
    none = parse_allowed_hosts("")
    assert host_is_allowed("192.168.1.20:8000", none)
    assert host_is_allowed("localhost", none)
    assert not host_is_allowed("grimnir.lan", none)


def test_star_turns_the_check_off() -> None:
    assert host_is_allowed("anything.example", parse_allowed_hosts("freki,*"))


def test_parse_normalizes_names() -> None:
    assert parse_allowed_hosts(" Freki , GRIMNIR.lan. ,, ") == {"freki", "grimnir.lan"}
    assert parse_allowed_hosts("xn--bcher-kva.example") == {"xn--bcher-kva.example"}


# Verifies GRM-037's startup rule: a bad value stops Freki before it serves.
def test_bad_value_stops_freki_at_import() -> None:
    env = {**os.environ, "ALLOWED_HOSTS": "grimnir.lan:8000"}
    result = subprocess.run(
        [sys.executable, "-c", "import freki.main"],
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )
    assert result.returncode != 0
    assert "ALLOWED_HOSTS" in result.stderr


async def test_middleware_passes_an_allowed_websocket_and_lifespan() -> None:
    seen: list[str] = []

    async def downstream(scope: Scope, receive: Receive, send: Send) -> None:
        seen.append(scope["type"])

    guard = HostGuardMiddleware(downstream, allowed_hosts=LISTED)
    await guard({"type": "websocket", "path": "/ws", "headers": [(b"host", b"freki")]}, None, None)
    await guard({"type": "lifespan"}, None, None)
    assert seen == ["websocket", "lifespan"]


@pytest.mark.parametrize(
    "value",
    [
        "grimnir.lan:8000",
        "http://grimnir.lan",
        "grimnir.*.lan",
        "*grimnir.lan",
        "grimnir lan",
        "grimnir.lan/path",
        "-grimnir.lan",
        "*.io",
        "*.",
        "*..",
        "**",
        ".",
        "grimnir..lan",
        "bücher.example",
        "my_host.lan",
    ],
)
def test_parse_rejects_bad_entries(value: str) -> None:
    with pytest.raises(ValueError, match="ALLOWED_HOSTS"):
        parse_allowed_hosts(value)


async def _status(header: str) -> tuple[int, bool]:
    reached: list[bool] = []

    async def downstream(scope: Scope, receive: Receive, send: Send) -> None:
        reached.append(True)
        await PlainTextResponse("ok")(scope, receive, send)

    guarded = HostGuardMiddleware(downstream, allowed_hosts=LISTED)
    transport = httpx.ASGITransport(app=guarded)
    async with httpx.AsyncClient(transport=transport, base_url="http://127.0.0.1") as http:
        response = await http.get("/health", headers={"Host": header})
    return response.status_code, bool(reached)


async def test_middleware_rejects_before_the_app_runs() -> None:
    assert await _status("attacker.example") == (400, False)
    assert await _status("grimnir.lan:8000") == (200, True)


async def test_middleware_closes_a_websocket_from_an_unknown_host() -> None:
    sent: list[dict] = []

    async def downstream(scope: Scope, receive: Receive, send: Send) -> None:
        raise AssertionError("the app must not run")

    async def receive() -> dict:
        return {"type": "websocket.connect"}

    async def send(message: dict) -> None:
        sent.append(message)

    scope = {"type": "websocket", "path": "/ws", "headers": [(b"host", b"attacker.example")]}
    await HostGuardMiddleware(downstream, allowed_hosts=LISTED)(scope, receive, send)
    assert sent == [{"type": "websocket.close", "code": 1008}]


# Verifies GRM-037 on the shipped app: a DNS-rebinding request carries the
# client header, as a same-origin page can, but names the attacker's host.
async def test_real_app_rejects_a_rebinding_request() -> None:
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(
        transport=transport, base_url="http://attacker.example:8000"
    ) as http:
        response = await http.post(
            "/api/models/1/activate", headers={CLIENT_HEADER: "rebinding-page"}
        )

    assert response.status_code == 400
    assert response.headers["X-Frame-Options"] == "DENY"


# Verifies GRM-037: probes, scrapes, and the healthcheck address Freki by IP.
async def test_real_app_answers_by_ip_with_nothing_configured() -> None:
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://10.42.0.17:8000") as http:
        response = await http.get("/health")

    assert response.status_code == 200
