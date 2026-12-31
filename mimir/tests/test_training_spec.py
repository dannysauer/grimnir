"""The training-job spec Freki validates and Nornir runs."""

from __future__ import annotations

from typing import Any

import pytest
from csi_models.training_spec import JobSpec
from pydantic import ValidationError


def _spec(**overrides: Any) -> dict[str, Any]:
    spec: dict[str, Any] = {
        "time_start": "2026-06-01T00:00:00Z",
        "time_end": "2026-06-01T01:00:00Z",
        "rooms": ["kitchen", "office"],
    }
    spec.update(overrides)
    return spec


def test_defaults_fill_in_a_minimal_spec() -> None:
    spec = JobSpec.model_validate(_spec())

    assert spec.model_type == "random_forest"
    assert spec.hyperparams.window_size == 50
    assert spec.hyperparams.class_weight == "balanced"
    assert spec.min_windows_per_room == 10


@pytest.mark.parametrize(
    ("overrides", "message"),
    [
        ({"normalize": True}, "normalize"),
        ({"feature_config": {"version": 1, "normalize": True}}, "normalize"),
        ({"hyperparams": {"n_estimator": 10}}, "n_estimator"),
        ({"model_type": "svm"}, "model_type"),
        ({"rooms": ["kitchen"]}, "rooms"),
        ({"rooms": ["kitchen", "kitchen"]}, "repeat"),
        ({"time_end": "2026-05-31T00:00:00Z"}, "time_end"),
        ({"min_windows_per_room": 1}, "min_windows_per_room"),
        ({"hyperparams": {"window_size": 1}}, "window_size"),
        ({"hyperparams": {"window_size": 1001}}, "window_size"),
        ({"hyperparams": {"n_estimators": 501}}, "n_estimators"),
        ({"hyperparams": {"max_depth": None}}, "max_depth"),
        ({"hyperparams": {"max_depth": 31}}, "max_depth"),
        ({"hyperparams": {"min_samples_leaf": 1001}}, "min_samples_leaf"),
        ({"hyperparams": {"random_state": -1}}, "random_state"),
        ({"hyperparams": {"random_state": 2**32}}, "random_state"),
        ({"feature_config": {"version": 2}}, "version"),
        ({"time_start": "2026-06-01T00:00:00"}, "time_start"),
        ({"rooms": ["kitchen", "x" * 65]}, "rooms"),
    ],
    ids=[
        "unknown-spec-key",
        "unknown-feature-key",
        "unknown-hyperparam",
        "unknown-model-type",
        "one-room",
        "repeated-room",
        "time-backwards",
        "min-windows-too-low",
        "window-too-small",
        "window-too-large",
        "too-many-trees",
        "unbounded-depth",
        "too-deep",
        "leaf-too-large",
        "negative-seed",
        "seed-too-large",
        "other-feature-version",
        "naive-time",
        "long-room-name",
    ],
)
def test_a_bad_spec_is_rejected(overrides: dict[str, Any], message: str) -> None:
    with pytest.raises(ValidationError, match=message):
        JobSpec.model_validate(_spec(**overrides))
