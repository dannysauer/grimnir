"""
freki_client.py — thin async HTTP client for Freki's ML endpoints.

Every Nornir interaction with the backend goes through here so that timeouts,
retries, and error translation live in a single place. The client raises
``FrekiError`` for an unexpected status, a response that isn't JSON, or no
response at all, so a caller that catches ``FrekiError`` survives a Freki
restart (#109). Calls that are safe to repeat, reads and heartbeats, are
retried a few times with backoff when the connection fails or Freki answers
502, 503, or 504. A timeout isn't retried: each try can take ``timeout_s``,
and the heartbeat loops try again on their next beat anyway.
"""

from __future__ import annotations

import asyncio
import json
from collections.abc import AsyncIterator, Sequence
from typing import Any

import httpx
import structlog
from csi_models.client_header import CLIENT_HEADER

log = structlog.get_logger(__name__)

ML_CONTROL_SECRET_HEADER = "X-Grimnir-ML-Control-Secret"  # pragma: allowlist secret
MODEL_UPLOAD_SECRET_HEADER = "X-Grimnir-Model-Upload-Secret"  # pragma: allowlist secret

# Seconds to wait before each retry of a call that's safe to repeat. Three
# retries cover a Freki restart of a few seconds.
RETRY_DELAYS_S: tuple[float, ...] = (0.5, 1.0, 2.0)
# Statuses that mean Freki, or a proxy in front of it, is briefly unavailable.
RETRY_STATUSES = frozenset({502, 503, 504})


def _check_secret(name: str, value: str | None) -> str | None:
    """Refuse a secret that can't be sent as a header, without showing it.

    httpx would otherwise fail on every request with an error that quotes
    the header value, and that text would reach logs and job errors.
    """
    if not value:
        return None
    if not all("!" <= ch <= "~" for ch in value):
        raise ValueError(
            f"{name} may contain only printable ASCII, with no spaces or line "
            "breaks; check for a trailing newline from the file it came from"
        )
    return value


def _describe(exc: httpx.HTTPError) -> str:
    """Name a transport failure without echoing request headers.

    Only connection and timeout errors carry their message, which names the
    socket error. Others, such as a refused header, can quote a secret.
    """
    if isinstance(exc, httpx.TimeoutException | httpx.NetworkError):
        return f"{type(exc).__name__}: {exc}"
    return type(exc).__name__


class FrekiError(RuntimeError):
    """A Freki call failed: an unexpected status, a bad body, or no response.

    ``status`` is None when no response arrived, such as a refused
    connection or a timeout.
    """

    def __init__(self, method: str, url: str, status: int | None, body: str) -> None:
        shown = "no response" if status is None else str(status)
        super().__init__(f"{method} {url} → {shown}: {body[:200]}")
        self.status = status
        self.body = body


class FrekiClient:
    """Async HTTP wrapper around Freki's training/model endpoints."""

    def __init__(
        self,
        base_url: str,
        timeout_s: float = 30.0,
        ml_control_shared_secret: str | None = None,
        model_upload_shared_secret: str | None = None,
        retry_delays_s: Sequence[float] = RETRY_DELAYS_S,
        transport: httpx.AsyncBaseTransport | None = None,
    ) -> None:
        self._ml_control_shared_secret = _check_secret(
            "ML_CONTROL_SHARED_SECRET", ml_control_shared_secret
        )
        self._model_upload_shared_secret = _check_secret(
            "MODEL_UPLOAD_SHARED_SECRET", model_upload_shared_secret
        )
        self._client = httpx.AsyncClient(
            base_url=base_url.rstrip("/"),
            timeout=timeout_s,
            headers={CLIENT_HEADER: "nornir"},
            transport=transport,
        )
        self._retry_delays_s = tuple(retry_delays_s)

    async def aclose(self) -> None:
        await self._client.aclose()

    async def __aenter__(self) -> FrekiClient:
        return self

    async def __aexit__(self, *_exc: object) -> None:
        await self.aclose()

    # ── internal helpers ──────────────────────────────────────────────────────

    async def _request(
        self,
        method: str,
        path: str,
        *,
        json_body: Any = None,
        params: dict[str, Any] | None = None,
        data: dict[str, Any] | None = None,
        files: dict[str, Any] | None = None,
        headers: dict[str, str] | None = None,
        expected: tuple[int, ...] = (200, 201, 204),
        retry: bool = False,
    ) -> httpx.Response:
        """Send one request, retrying first if ``retry`` and Freki is unreachable.

        Only pass ``retry`` for a call that's safe to send twice: a request
        that reached Freki before the connection dropped may have taken
        effect.
        """
        delays = self._retry_delays_s if retry else ()
        for attempt in range(len(delays) + 1):
            try:
                response = await self._client.request(
                    method,
                    path,
                    json=json_body,
                    params=params,
                    data=data,
                    files=files,
                    headers=headers,
                )
            except httpx.UnsupportedProtocol:
                raise  # FREKI_URL is wrong; retrying can't fix it
            except httpx.TimeoutException as exc:
                raise FrekiError(method, path, None, _describe(exc)) from exc
            except httpx.HTTPError as exc:
                error = FrekiError(method, path, None, _describe(exc))
            else:
                if response.status_code in expected:
                    return response
                error = FrekiError(method, path, response.status_code, response.text)
                if response.status_code not in RETRY_STATUSES:
                    raise error
            if attempt == len(delays):
                raise error
            log.info("freki.retrying", path=path, attempt=attempt + 1, error=str(error))
            await asyncio.sleep(delays[attempt])
        raise AssertionError("unreachable")  # pragma: no cover

    @staticmethod
    def _json(response: httpx.Response) -> Any:
        """Decode a response, raising FrekiError when it isn't JSON."""
        try:
            return response.json()
        except ValueError as exc:
            request = response.request
            raise FrekiError(
                request.method,
                request.url.path,
                response.status_code,
                f"invalid JSON: {exc}",
            ) from exc

    # ── daemon lifecycle ──────────────────────────────────────────────────────

    def _ml_control_headers(self) -> dict[str, str] | None:
        if not self._ml_control_shared_secret:
            return None
        return {
            ML_CONTROL_SECRET_HEADER: self._ml_control_shared_secret,
        }

    async def heartbeat_daemon(
        self,
        name: str,
        host: str,
        ip_address: str | None,
        capabilities: dict[str, Any],
    ) -> dict[str, Any]:
        response = await self._request(
            "POST",
            "/api/training-daemons/heartbeat",
            json_body={
                "name": name,
                "host": host,
                "ip_address": ip_address,
                "capabilities": capabilities,
            },
            headers=self._ml_control_headers(),
            retry=True,
        )
        return self._json(response)

    # ── jobs ──────────────────────────────────────────────────────────────────

    async def list_queued_jobs(self, limit: int = 50) -> list[dict[str, Any]]:
        response = await self._request(
            "GET",
            "/api/training-jobs",
            params={"status": "queued", "limit": limit},
            retry=True,
        )
        return self._json(response)

    async def claim_job(self, job_id: int, daemon_id: int) -> dict[str, Any] | None:
        """Returns the claimed job on success, or None if someone else won."""
        try:
            response = await self._request(
                "POST",
                f"/api/training-jobs/{job_id}/claim",
                json_body={"daemon_id": daemon_id},
                headers=self._ml_control_headers(),
            )
        except FrekiError as exc:
            if exc.status == 409:
                return None
            raise
        return self._json(response)

    async def heartbeat_job(self, job_id: int, daemon_id: int, claim_token: str) -> None:
        await self._request(
            "POST",
            f"/api/training-jobs/{job_id}/heartbeat",
            json_body={"daemon_id": daemon_id, "claim_token": claim_token},
            headers=self._ml_control_headers(),
            retry=True,
        )

    async def fail_job(self, job_id: int, daemon_id: int, claim_token: str, error: str) -> None:
        await self._request(
            "POST",
            f"/api/training-jobs/{job_id}/fail",
            json_body={
                "daemon_id": daemon_id,
                "claim_token": claim_token,
                "error": error[:2000],
            },
            headers=self._ml_control_headers(),
        )

    # ── training data (cursor-paginated) ──────────────────────────────────────

    async def iter_training_data(
        self,
        *,
        time_start: str,
        time_end: str,
        rooms: list[str],
        page_size: int = 2000,
    ) -> AsyncIterator[dict[str, Any]]:
        """Yield training sample rows page-by-page until the cursor exhausts."""
        cursor: str | None = None
        while True:
            params: dict[str, Any] = {
                "time_start": time_start,
                "time_end": time_end,
                "rooms": ",".join(rooms),
                "page_size": page_size,
            }
            if cursor is not None:
                params["cursor"] = cursor
            response = await self._request("GET", "/api/training-data", params=params, retry=True)
            page = self._json(response)
            for row in page["rows"]:
                yield row
            cursor = page.get("next_cursor")
            if cursor is None:
                return

    # ── model upload ──────────────────────────────────────────────────────────

    async def upload_model(
        self,
        *,
        name: str,
        model_bytes: bytes,
        metrics: dict[str, Any],
        feature_config: dict[str, Any],
        training_job_id: int | None,
        daemon_id: int | None = None,
        claim_token: str | None = None,
    ) -> dict[str, Any]:
        """Upload a model. For a training job, this also completes the job.

        A job's model needs the claim (``daemon_id`` and ``claim_token``).
        Freki answers ``409`` when the job is no longer running under it.
        Not retried: a retry after a lost response would find the job
        already complete.
        """
        form: dict[str, Any] = {
            "name": name,
            "metrics": json.dumps(metrics),
            "feature_config": json.dumps(feature_config),
        }
        headers: dict[str, str] = {}
        if training_job_id is not None:
            form["training_job_id"] = str(training_job_id)
            form["daemon_id"] = str(daemon_id)
            form["claim_token"] = str(claim_token)
            headers.update(self._ml_control_headers() or {})
        if self._model_upload_shared_secret:
            headers[MODEL_UPLOAD_SECRET_HEADER] = self._model_upload_shared_secret
        response = await self._request(
            "POST",
            "/api/models",
            data=form,
            files={"model_data": (f"{name}.joblib", model_bytes, "application/octet-stream")},
            headers=headers or None,
            expected=(201,),
        )
        return self._json(response)
