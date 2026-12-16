"""Tests for reading what a stored model recorded about its training data."""

from __future__ import annotations

from typing import Any

import pytest
from volva.model_loader import _trained_layout


def test_trained_layout_reads_what_nornir_records() -> None:
    metrics = {"dataset": {"layout": {"bandwidth": 20, "amplitude_values": 64, "phase_values": 0}}}

    assert _trained_layout(metrics) == (20, 64, 0)


@pytest.mark.parametrize(
    "metrics",
    [None, {}, {"dataset": {}}, {"dataset": {"layout": {"bandwidth": "wide"}}}],
)
def test_trained_layout_is_none_for_a_model_that_did_not_record_one(metrics: Any) -> None:
    assert _trained_layout(metrics) is None
