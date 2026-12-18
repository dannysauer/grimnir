"""The training-job spec that Freki validates and Nornir runs.

Freki checks a spec when a job is created, so a typo fails there, not hours
later inside Nornir. Nornir parses the same model when it claims the job.

Requires the ``features`` optional extra on ``csi-models``.
"""

from __future__ import annotations

from typing import Annotated, Literal, Self

from pydantic import AwareDatetime, BaseModel, ConfigDict, Field, StringConstraints, model_validator

from .features import FEATURE_VERSION, FeatureConfig

ModelType = Literal["random_forest"]

DEFAULT_WINDOW_SIZE = 50  # about 5 s of CSI at 10 Hz beacons
DEFAULT_MIN_WINDOWS_PER_ROOM = 10
MAX_ROOMS = 32

RoomName = Annotated[str, StringConstraints(min_length=1, max_length=64)]


class RandomForestParams(BaseModel):
    """Settings for a random-forest job.

    ``window_size`` is how many rows make one window; the rest go to
    scikit-learn's ``RandomForestClassifier``. ``class_weight`` defaults to
    ``balanced``, so a room with fewer windows isn't drowned out. The upper
    bounds keep one request from tying up Nornir for hours or exhausting its
    memory; Nornir also refuses a forest whose worst-case size is too large.
    """

    model_config = ConfigDict(extra="forbid")

    window_size: int = Field(default=DEFAULT_WINDOW_SIZE, ge=2, le=1_000)
    n_estimators: int = Field(default=100, ge=1, le=500)
    max_depth: int = Field(default=12, ge=1, le=30)
    min_samples_leaf: int = Field(default=1, ge=1, le=1_000)
    class_weight: Literal["balanced", "balanced_subsample"] | None = "balanced"
    random_state: int = Field(default=42, ge=0, le=2**32 - 1)


class JobSpec(BaseModel):
    """What to train on and how.

    The times must carry a time zone, and ``feature_config.version`` must be
    the version this code extracts, so a model is never stamped with features
    it wasn't trained on.
    """

    model_config = ConfigDict(extra="forbid")

    model_type: ModelType = "random_forest"
    hyperparams: RandomForestParams = Field(default_factory=RandomForestParams)
    feature_config: FeatureConfig = Field(default_factory=FeatureConfig)
    time_start: AwareDatetime
    time_end: AwareDatetime
    rooms: list[RoomName] = Field(min_length=2, max_length=MAX_ROOMS)
    min_windows_per_room: int = Field(default=DEFAULT_MIN_WINDOWS_PER_ROOM, ge=2, le=100_000)

    @model_validator(mode="after")
    def _check(self) -> Self:
        if self.time_end <= self.time_start:
            raise ValueError("time_end must be after time_start")
        if len(set(self.rooms)) != len(self.rooms):
            raise ValueError("rooms must not repeat")
        if self.feature_config.version != FEATURE_VERSION:
            raise ValueError(
                f"feature_config.version must be {FEATURE_VERSION}, the version this build extracts"
            )
        return self
