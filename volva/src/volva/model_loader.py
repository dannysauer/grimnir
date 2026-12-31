"""
model_loader.py — fetch and load the currently-active model from Freki.

The loader lives behind a single `ActiveModel` dataclass the rest of the
service consumes. A background task periodically re-queries
``/api/models/active`` and swaps the in-memory model atomically when the
active id changes. Feature-version mismatches are refused at load time
(see plan A11).
"""

from __future__ import annotations

import asyncio
import io
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any

import httpx
import joblib
import structlog
from csi_models.features import FEATURE_VERSION, FeatureConfig, Layout
from csi_models.model_limits import MAX_MODEL_BYTES

log = structlog.get_logger(__name__)


class ModelLoadError(RuntimeError):
    pass


@dataclass
class ActiveModel:
    id: int
    name: str
    classifier: Any  # sklearn RandomForestClassifier
    feature_config: FeatureConfig
    classes: list[str]
    created_at: datetime
    # The row layout the model was trained on, from its metrics, or None for a
    # model that didn't record one.
    layout: Layout | None = None


def _trained_layout(metrics: Any) -> Layout | None:
    """Read ``metrics.dataset.layout``, as Nornir records it."""
    try:
        raw = metrics["dataset"]["layout"]
        layout = (
            int(raw["bandwidth"]),
            int(raw["amplitude_values"]),
            int(raw["phase_values"]),
        )
    except (KeyError, TypeError, ValueError):
        return None
    return layout


async def fetch_active(
    client: httpx.AsyncClient, loaded: ActiveModel | None = None
) -> ActiveModel | None:
    """Return the active model, or None if Freki has none.

    Returns ``loaded`` itself when it is still the active one, without
    downloading it again: a stored model never changes. Refuses a model over
    ``MAX_MODEL_BYTES`` before downloading it, since loading it could take
    more memory than Völva is given.
    """
    meta_resp = await client.get("/api/models/active")
    if meta_resp.status_code == 404:
        return None
    meta_resp.raise_for_status()
    meta = meta_resp.json()
    if loaded is not None and meta["id"] == loaded.id:
        return loaded

    fc = FeatureConfig.model_validate(meta["feature_config"])
    if fc.version != FEATURE_VERSION:
        raise ModelLoadError(
            f"model {meta['id']} feature_config.version={fc.version} "
            f"but this Völva build is at {FEATURE_VERSION}"
        )

    if meta["size_bytes"] > MAX_MODEL_BYTES:
        raise ModelLoadError(
            f"model {meta['id']} is {meta['size_bytes'] / 2**20:.0f} MiB, over the "
            f"{MAX_MODEL_BYTES // 2**20} MiB limit"
        )

    data_resp = await client.get(f"/api/models/{meta['id']}/data")
    data_resp.raise_for_status()
    # joblib.load is synchronous and can take a while on a large forest; run it
    # off the event loop so the refresh poll doesn't stall inference (#60).
    clf = await asyncio.to_thread(joblib.load, io.BytesIO(data_resp.content))

    if not hasattr(clf, "predict") or not hasattr(clf, "classes_"):
        raise ModelLoadError("loaded object is not a sklearn classifier")

    return ActiveModel(
        id=meta["id"],
        name=meta["name"],
        classifier=clf,
        feature_config=fc,
        classes=sorted(clf.classes_.tolist()),
        created_at=datetime.fromisoformat(meta["created_at"]),
        layout=_trained_layout(meta.get("metrics")),
    )


async def refresh_loop(
    client: httpx.AsyncClient,
    holder: ModelHolder,
    interval_s: float,
    stop: asyncio.Event,
) -> None:
    while not stop.is_set():
        try:
            latest = await fetch_active(client, holder.current)
        except httpx.HTTPError as exc:
            log.warning("model.refresh_fetch_failed", error=str(exc))
        except ModelLoadError as exc:
            log.warning("model.refresh_load_failed", error=str(exc))
        except Exception as exc:
            # joblib.load raises arbitrary errors on a corrupt blob or a
            # sklearn-version mismatch between the nornir and volva images.
            # Log and retry next tick rather than letting the loop die and
            # freeze the active model forever.
            log.warning("model.refresh_unexpected_error", error=str(exc), exc_info=True)
        else:
            if latest is None:
                if holder.current is not None:
                    log.info("model.unloaded")
                    holder.set(None)
            elif holder.current is None or holder.current.id != latest.id:
                log.info("model.loaded", model_id=latest.id, classes=latest.classes)
                holder.set(latest)

        try:
            await asyncio.wait_for(stop.wait(), timeout=interval_s)
            return
        except TimeoutError:
            continue


class ModelHolder:
    """Atomic holder for the currently-active model."""

    def __init__(self) -> None:
        self._model: ActiveModel | None = None

    @property
    def current(self) -> ActiveModel | None:
        return self._model

    def set(self, model: ActiveModel | None) -> None:
        # Simple atomic swap — reads via `current` see either old or new.
        self._model = model

    def age_seconds(self) -> float:
        if self._model is None:
            return 0.0
        return (datetime.now(tz=UTC) - self._model.created_at).total_seconds()
