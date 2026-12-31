"""Völva refuses settings that would publish predictions that go stale."""

from __future__ import annotations

import os
import subprocess
import sys

import pytest


@pytest.mark.parametrize(
    ("settings", "named"),
    [
        ({"PUBLISH_INTERVAL_S": "60", "PREDICTION_TTL_S": "90"}, "PREDICTION_TTL_S"),
        ({"PREDICTION_TTL_S": "7200"}, "PREDICTION_TTL_S"),
        ({"PUBLISH_INTERVAL_S": "nan"}, "PUBLISH_INTERVAL_S"),
        ({"VOTE_MAX_AGE_S": "inf"}, "VOTE_MAX_AGE_S"),
        ({"MIN_CONFIDENCE": "1.5"}, "MIN_CONFIDENCE"),
    ],
    ids=[
        "ttl-under-twice-interval",
        "ttl-over-freki-limit",
        "nan-interval",
        "inf-age",
        "confidence",
    ],
)
# Verifies GRM-026's configuration half: Völva won't start with a TTL a
# healthy prediction could outlive between publishes.
def test_a_bad_setting_stops_volva_at_import(settings: dict[str, str], named: str) -> None:
    env = {**os.environ, **settings}
    result = subprocess.run(
        [sys.executable, "-c", "import volva.main"],
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )
    assert result.returncode != 0
    assert named in result.stderr
