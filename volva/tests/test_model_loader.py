"""Tests for fetching the active model and reading what it recorded."""

from __future__ import annotations

import asyncio
import io
from typing import Any

import httpx
import joblib
import pytest
from csi_models.model_limits import MAX_MODEL_BYTES
from sklearn.dummy import DummyClassifier
from volva.model_loader import ModelHolder, ModelLoadError, _trained_layout, fetch_active

from volva import model_loader


class _Freki:
    """Serves one active model and records which paths were asked for."""

    def __init__(self, model_id: int = 1, size_bytes: int | None = None) -> None:
        buf = io.BytesIO()
        joblib.dump(DummyClassifier().fit([[0], [1]], ["kitchen", "office"]), buf)
        self.data = buf.getvalue()
        self.model_id = model_id
        self.size_bytes = len(self.data) if size_bytes is None else size_bytes
        self.paths: list[str] = []

    def _handle(self, request: httpx.Request) -> httpx.Response:
        self.paths.append(request.url.path)
        if request.url.path == "/api/models/active":
            meta = {
                "id": self.model_id,
                "name": f"m{self.model_id}",
                "feature_config": {"version": 1},
                "metrics": {},
                "size_bytes": self.size_bytes,
                "created_at": "2026-12-01T00:00:00+00:00",
            }
            return httpx.Response(200, json=meta)
        return httpx.Response(200, content=self.data)

    def client(self) -> httpx.AsyncClient:
        return httpx.AsyncClient(
            transport=httpx.MockTransport(self._handle), base_url="http://freki"
        )


async def test_an_unchanged_model_is_not_downloaded_again() -> None:
    freki = _Freki()
    async with freki.client() as client:
        first = await fetch_active(client)
        again = await fetch_active(client, first)
        assert again is first
        assert freki.paths.count("/api/models/1/data") == 1

        freki.model_id = 2
        changed = await fetch_active(client, first)

    assert changed is not None and changed.id == 2
    assert freki.paths[-1] == "/api/models/2/data"


# Verifies GRM-049: Völva turns an oversized model away without downloading it.
async def test_an_oversized_model_is_refused_before_the_download() -> None:
    freki = _Freki(size_bytes=MAX_MODEL_BYTES + 1)
    async with freki.client() as client:
        with pytest.raises(ModelLoadError, match="128 MiB limit"):
            await fetch_active(client)
        assert freki.paths == ["/api/models/active"]

        freki.size_bytes = MAX_MODEL_BYTES
        assert await fetch_active(client) is not None


# Verifies GRM-024: a refresh that fails leaves the loaded model serving.
async def test_the_loaded_model_keeps_serving_when_the_next_is_refused(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    freki = _Freki()
    holder = ModelHolder()
    stop = asyncio.Event()
    async with freki.client() as client:
        loaded = await fetch_active(client)
        holder.set(loaded)
        freki.model_id, freki.size_bytes = 2, MAX_MODEL_BYTES + 1
        refused: list[str] = []

        def _warning(event: str, **_: Any) -> None:
            refused.append(event)
            stop.set()

        monkeypatch.setattr(model_loader.log, "warning", _warning)
        await asyncio.wait_for(model_loader.refresh_loop(client, holder, 0.01, stop), timeout=5)

    assert refused == ["model.refresh_load_failed"]
    assert holder.current is loaded


def test_trained_layout_reads_what_nornir_records() -> None:
    metrics = {"dataset": {"layout": {"bandwidth": 20, "amplitude_values": 64, "phase_values": 0}}}

    assert _trained_layout(metrics) == (20, 64, 0)


@pytest.mark.parametrize(
    "metrics",
    [None, {}, {"dataset": {}}, {"dataset": {"layout": {"bandwidth": "wide"}}}],
)
def test_trained_layout_is_none_for_a_model_that_did_not_record_one(metrics: Any) -> None:
    assert _trained_layout(metrics) is None


async def test_the_refresh_loop_downloads_a_model_once() -> None:
    freki = _Freki()
    holder = ModelHolder()
    stop = asyncio.Event()
    async with freki.client() as client:
        loop = asyncio.create_task(model_loader.refresh_loop(client, holder, 0.01, stop))
        async with asyncio.timeout(5):
            while freki.paths.count("/api/models/active") < 3:
                await asyncio.sleep(0.01)
        stop.set()
        await loop

    assert holder.current is not None
    assert freki.paths.count("/api/models/1/data") == 1
