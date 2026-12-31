"""Server-sent event responses, with a cap on how many stay open.

Each open stream polls the database on its own, so without a cap one client
could keep Freki too busy to answer anyone else.
"""

from __future__ import annotations

from collections import Counter
from collections.abc import AsyncIterator, Awaitable

import anyio
from fastapi.responses import StreamingResponse
from starlette.types import Receive, Scope, Send

from .errors import error_response

# For each endpoint, so open dashboards can't keep Völva off /api/csi-stream.
MAX_STREAMS_PER_ENDPOINT = 32
_open_streams: Counter[str] = Counter()


async def finish_query[T](query: Awaitable[T]) -> T:
    """Run a stream's query to its end, even when the client leaves first.

    A client that leaves cancels its stream. If that reached a running query,
    the session couldn't clean up either, and its connection would stay open
    outside the pool until PostgreSQL had none left. The stream keeps its place
    until the query ends, so leaving early doesn't get around the cap.
    """
    with anyio.CancelScope(shield=True):
        return await query


class EventStream(StreamingResponse):
    """Stream ``events``, or answer 503 when ``endpoint`` has no room left.

    Counting happens while the response is sent, not when it's created, so a
    client that leaves before the first event can't leak its place.
    """

    def __init__(self, endpoint: str, events: AsyncIterator[str]) -> None:
        super().__init__(
            events,
            media_type="text/event-stream",
            headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
        )
        self._endpoint = endpoint

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        """Send the stream, holding a place for as long as it's open."""
        if _open_streams[self._endpoint] >= MAX_STREAMS_PER_ENDPOINT:
            response = error_response(
                503,
                f"{self._endpoint} already has {MAX_STREAMS_PER_ENDPOINT} open streams",
                "too_many_streams",
                {"Retry-After": "10"},
            )
            await response(scope, receive, send)
            return
        _open_streams[self._endpoint] += 1
        try:
            await super().__call__(scope, receive, send)
        finally:
            _open_streams[self._endpoint] -= 1
