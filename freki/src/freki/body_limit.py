"""Refuse a request body over 64 KiB, before it's all in memory.

FastAPI reads a whole JSON body before any model sees it, so a field's own
length limit comes too late to save memory. Checking a large body is slow too:
a 1 MiB one full of mistakes held up every other request for over half a
second. A model upload is the one request that is meant to be large, and its
route has its own limits.
"""

from __future__ import annotations

from starlette.datastructures import Headers
from starlette.types import ASGIApp, Message, Receive, Scope, Send

from .client_guard import route_path
from .errors import ApiError, error_response

MAX_BODY_BYTES = 64 * 2**10
TOO_LARGE = f"The request body must be at most {MAX_BODY_BYTES // 2**10} KiB"


class BodyLimitMiddleware:
    """Return 413 for a body that is, or turns out to be, too large."""

    def __init__(self, app: ASGIApp) -> None:
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        # The exact path only: a spelling the upload route doesn't match gets
        # the small limit.
        if scope["type"] != "http" or (
            scope["method"] == "POST" and route_path(scope) == "/api/models"
        ):
            await self.app(scope, receive, send)
            return

        length = Headers(scope=scope).get("content-length", "")
        if length.isdecimal() and int(length) > MAX_BODY_BYTES:
            await error_response(413, TOO_LARGE)(scope, receive, send)
            return

        received = 0

        async def limited_receive() -> Message:
            nonlocal received
            message = await receive()
            received += len(message.get("body", b""))
            if received > MAX_BODY_BYTES:
                raise ApiError(413, "too_large", TOO_LARGE)
            return message

        await self.app(scope, limited_receive, send)
