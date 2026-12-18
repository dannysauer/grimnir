"""FrekiClient request defaults, retries, and error translation."""

from __future__ import annotations

from collections.abc import Callable

import httpx
import pytest
from csi_models.client_header import CLIENT_HEADER
from nornir.freki_client import FrekiClient, FrekiError

Handler = Callable[[httpx.Request], httpx.Response]


def _client(handler: Handler) -> FrekiClient:
    return FrekiClient(
        base_url="http://freki.test",
        retry_delays_s=(0, 0, 0),
        transport=httpx.MockTransport(handler),
    )


def _failing_then(responses: list[httpx.Response | Exception], calls: list[str]) -> Handler:
    """Answer each request with the next item; an exception is raised instead."""

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(f"{request.method} {request.url.path}")
        item = responses.pop(0)
        if isinstance(item, Exception):
            raise item
        return item

    return handler


# Freki requires the client header on Nornir's state-changing calls (GRM-035),
# so Nornir names itself on every request.
async def test_client_sends_the_grimnir_client_header() -> None:
    client = FrekiClient(base_url="http://freki.test")
    try:
        assert client._client.headers[CLIENT_HEADER] == "nornir"
    finally:
        await client.aclose()


async def test_a_refused_connection_is_retried_then_succeeds() -> None:
    calls: list[str] = []
    refused = httpx.ConnectError("connection refused")
    ok = httpx.Response(200, json={"id": 4})
    async with _client(_failing_then([refused, refused, ok], calls)) as client:
        daemon = await client.heartbeat_daemon("n", "h", None, {})

    assert daemon == {"id": 4}
    assert len(calls) == 3


# Verifies GRM-045: an outage reaches callers as FrekiError, which they catch.
async def test_a_lasting_outage_raises_freki_error_with_no_status() -> None:
    calls: list[str] = []
    refusals = [httpx.ConnectError("connection refused") for _ in range(4)]
    async with _client(_failing_then(refusals, calls)) as client:
        with pytest.raises(FrekiError, match="no response: ConnectError") as excinfo:
            await client.heartbeat_job(1, 2, "token")

    assert excinfo.value.status is None
    assert len(calls) == 4  # the first try and three retries


async def test_a_timeout_is_not_retried() -> None:
    # Each try can take the whole timeout; four of them would hold shutdown
    # for minutes, and the heartbeat loop tries again on its next beat.
    calls: list[str] = []
    async with _client(_failing_then([httpx.ReadTimeout("timed out")], calls)) as client:
        with pytest.raises(FrekiError, match="no response: ReadTimeout"):
            await client.heartbeat_job(1, 2, "token")

    assert len(calls) == 1


async def test_a_training_data_page_is_retried() -> None:
    calls: list[str] = []
    page = httpx.Response(200, json={"rows": [{"time": "t"}], "next_cursor": None})
    async with _client(_failing_then([httpx.ConnectError("refused"), page], calls)) as client:
        rows = [
            row
            async for row in client.iter_training_data(
                time_start="a", time_end="b", rooms=["kitchen", "office"]
            )
        ]

    assert rows == [{"time": "t"}]
    assert len(calls) == 2


async def test_a_wrong_url_scheme_fails_at_once() -> None:
    client = FrekiClient(base_url="ftp://freki.test", retry_delays_s=(0, 0, 0))
    try:
        with pytest.raises(httpx.UnsupportedProtocol):
            await client.list_queued_jobs()
    finally:
        await client.aclose()


def test_a_secret_that_cannot_be_a_header_is_refused_without_showing_it() -> None:
    with pytest.raises(ValueError, match="ML_CONTROL_SHARED_SECRET") as excinfo:
        FrekiClient(
            base_url="http://freki.test",
            ml_control_shared_secret="s3cr3t\n",  # pragma: allowlist secret
        )

    assert "s3cr3t" not in str(excinfo.value)


async def test_a_refused_header_is_not_quoted_in_the_error() -> None:
    calls: list[str] = []
    refused = httpx.LocalProtocolError("Illegal header value b's3cr3t '")
    async with _client(_failing_then([refused] * 4, calls)) as client:
        with pytest.raises(FrekiError) as excinfo:
            await client.heartbeat_job(1, 2, "token")

    assert "s3cr3t" not in str(excinfo.value)
    assert "LocalProtocolError" in str(excinfo.value)


async def test_a_gateway_error_is_retried_but_a_client_error_is_not() -> None:
    calls: list[str] = []
    responses: list[httpx.Response | Exception] = [
        httpx.Response(503, text="restarting"),
        httpx.Response(200, json=[]),
        httpx.Response(422, text="bad"),
    ]
    async with _client(_failing_then(responses, calls)) as client:
        assert await client.list_queued_jobs() == []
        with pytest.raises(FrekiError) as excinfo:
            await client.list_queued_jobs()

    assert excinfo.value.status == 422
    assert len(calls) == 3


async def test_a_call_that_is_unsafe_to_repeat_is_not_retried() -> None:
    calls: list[str] = []
    refused = httpx.ConnectError("connection refused")
    async with _client(_failing_then([refused], calls)) as client:
        with pytest.raises(FrekiError, match="no response"):
            await client.claim_job(1, 2)

    assert calls == ["POST /api/training-jobs/1/claim"]


async def test_a_body_that_is_not_json_raises_freki_error() -> None:
    calls: list[str] = []
    page = httpx.Response(200, text="<html>proxy error</html>")
    async with _client(_failing_then([page], calls)) as client:
        with pytest.raises(FrekiError, match="invalid JSON"):
            await client.list_queued_jobs()


# A job's model is sent with its claim and the control secret (#106).
async def test_a_job_upload_sends_the_claim_and_both_secrets() -> None:
    seen: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return httpx.Response(201, json={"id": 3})

    client = FrekiClient(
        base_url="http://freki.test",
        ml_control_shared_secret="control",  # pragma: allowlist secret
        model_upload_shared_secret="upload",  # pragma: allowlist secret
        retry_delays_s=(0, 0, 0),
        transport=httpx.MockTransport(handler),
    )
    async with client:
        await client.upload_model(
            name="m",
            model_bytes=b"x",
            metrics={},
            feature_config={"version": 1},
            training_job_id=5,
            daemon_id=7,
            claim_token="t" * 16,
        )

    (request,) = seen
    body = request.content.decode("latin-1")
    for field, value in (("training_job_id", "5"), ("daemon_id", "7"), ("claim_token", "t" * 16)):
        assert f'name="{field}"\r\n\r\n{value}\r\n' in body
    assert request.headers["X-Grimnir-ML-Control-Secret"] == "control"  # pragma: allowlist secret
    assert request.headers["X-Grimnir-Model-Upload-Secret"] == "upload"  # pragma: allowlist secret


async def test_a_manual_upload_sends_no_claim() -> None:
    seen: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return httpx.Response(201, json={"id": 3})

    async with _client(handler) as client:
        await client.upload_model(
            name="m", model_bytes=b"x", metrics={}, feature_config={}, training_job_id=None
        )

    body = seen[0].content.decode("latin-1")
    assert "daemon_id" not in body and "claim_token" not in body
    assert "X-Grimnir-ML-Control-Secret" not in seen[0].headers
