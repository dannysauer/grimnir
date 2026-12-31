"""Clients that leave an event stream mid-query, against a real database."""

from __future__ import annotations

import asyncio
from types import ModuleType

import pytest
from csi_models import create_session_factory
from freki.routers import csi_stream, predictions, stream
from freki.sse import EventStream
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncEngine, create_async_engine
from starlette.types import Message, Scope

from freki import sse

STREAM_CONNECTIONS = text(
    "SELECT count(*), count(*) FILTER (WHERE wait_event_type = 'Lock') "
    "FROM pg_stat_activity WHERE application_name = 'stream-test'"
)


# Verifies GRM-054.
@pytest.mark.parametrize("router", [stream, csi_stream, predictions])
async def test_leaving_mid_query_returns_the_connection(
    engine: AsyncEngine,
    migrated_database_url: str,
    monkeypatch: pytest.MonkeyPatch,
    router: ModuleType,
) -> None:
    pooled = create_async_engine(
        migrated_database_url, connect_args={"server_settings": {"application_name": "stream-test"}}
    )
    factory = create_session_factory(pooled)
    monkeypatch.setattr(router, "get_session_factory", lambda: factory)

    gone = asyncio.Event()

    async def open_and_waiting() -> tuple[int, int]:
        async with engine.connect() as conn:
            row = (await conn.execute(STREAM_CONNECTIONS)).one()
            return row[0], row[1]

    async def receive() -> Message:
        while (await open_and_waiting())[1] == 0:
            await asyncio.sleep(0.02)
        gone.set()
        return {"type": "http.disconnect"}

    async def send(_message: Message) -> None:
        return None

    scope: Scope = {"type": "http", "method": "GET", "asgi": {"spec_version": "2.3"}}
    try:
        async with asyncio.timeout(20):
            # The lock holds the stream's query still while the client leaves.
            async with engine.begin() as blocker:
                await blocker.execute(
                    text("LOCK TABLE receivers, csi_samples, current_predictions")
                )
                # Still open while its query is blocked, so it still counts.
                left = asyncio.create_task(
                    EventStream("/test", router._event_generator())(scope, receive, send)
                )
                await gone.wait()
                await asyncio.sleep(0.2)
                assert sse._open_streams["/test"] == 1
            await left

        assert sse._open_streams["/test"] == 0
        # The pool reuses its one connection. A leaked one would be a second.
        async with pooled.connect() as conn:
            await conn.execute(text("SELECT 1"))
            assert (await open_and_waiting())[0] == 1
    finally:
        await pooled.dispose()
