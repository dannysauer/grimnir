"""The shared feature extractor, checked against vectors worked out by hand."""

from __future__ import annotations

from typing import Any

import numpy as np
import pytest
from csi_models.features import FeatureConfig, extract_features, row_layout
from pydantic import ValidationError

ROWS = [
    {"amplitude": [1.0, 2.0], "phase": [0.0, 4.0]},
    {"amplitude": [3.0, 2.0], "phase": [2.0, 4.0]},
]


# Verifies GRM-029: the extractor's output for fixed rows. Each block is one
# statistic over the window per value, in the configured order, amplitude
# before phase.
@pytest.mark.parametrize(
    ("config", "expected"),
    [
        (FeatureConfig(), [2.0, 2.0, 1.0, 0.0]),
        (FeatureConfig(stats=["var", "mean"]), [1.0, 0.0, 2.0, 2.0]),
        (
            FeatureConfig(include_phase=True),
            [2.0, 2.0, 1.0, 0.0, 1.0, 4.0, 1.0, 0.0],
        ),
        (FeatureConfig(include_amplitude=False, include_phase=True, stats=["mean"]), [1.0, 4.0]),
    ],
    ids=["default", "stat-order", "with-phase", "phase-only"],
)
def test_extract_features_matches_hand_worked_vectors(
    config: FeatureConfig, expected: list[float]
) -> None:
    vector = extract_features(ROWS, config)

    assert vector.dtype == np.float32
    np.testing.assert_array_equal(vector, np.asarray(expected, dtype=np.float32))


def test_extract_features_rejects_an_empty_window() -> None:
    with pytest.raises(ValueError, match="at least one row"):
        extract_features([], FeatureConfig())


def test_extract_features_rejects_ragged_rows() -> None:
    rows = [{"amplitude": [1.0, 2.0], "phase": []}, {"amplitude": [1.0], "phase": []}]

    with pytest.raises(ValueError):
        extract_features(rows, FeatureConfig())


def test_feature_config_rejects_an_unknown_key() -> None:
    with pytest.raises(ValidationError, match="normalize"):
        FeatureConfig.model_validate({"version": 1, "normalize": True})


@pytest.mark.parametrize(
    ("row", "config", "expected"),
    [
        ({"bandwidth": 20, "amplitude": [1, 2], "phase": [0]}, FeatureConfig(), (20, 2, 0)),
        (
            {"bandwidth": 40, "amplitude": [1, 2], "phase": [0, 0]},
            FeatureConfig(include_phase=True),
            (40, 2, 2),
        ),
        ({"bandwidth": 20, "amplitude": [], "phase": [0]}, FeatureConfig(), None),
        (
            {"bandwidth": 20, "amplitude": [1, 2], "phase": [0]},
            FeatureConfig(include_phase=True),
            None,
        ),
        ({"amplitude": [1, 2], "phase": []}, FeatureConfig(), None),
        ({"bandwidth": 20, "amplitude": None, "phase": []}, FeatureConfig(), None),
    ],
    ids=[
        "unused-phase-ignored",
        "both-channels",
        "empty-amplitude",
        "widths-disagree",
        "no-bandwidth",
        "amplitude-not-a-list",
    ],
)
def test_row_layout(row: dict[str, Any], config: FeatureConfig, expected: Any) -> None:
    assert row_layout(row, config) == expected
