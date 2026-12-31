"""
routers/labels.py

GET    /api/labels?minutes=120   recent labels
POST   /api/labels               create a label and relabel its window
PATCH  /api/labels/{id}          change a label's room, occupants, or notes
DELETE /api/labels/{id}          delete a label and relabel its window

Every change to ``labels`` ends by relabeling the samples in the changed
label's window from the ``labels`` table, with one rule for which label
applies where labels overlap (see ``_WINNING_ROOM``). ``csi_samples`` is
relabeled in place. ``training_samples`` is relabeled in place too, and loses
only rows no label covers any more, because its raw source rows in
``csi_samples`` expire after 14 days and can't be copied again (#105).
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from typing import Annotated

import structlog
from csi_models import Label, get_session_factory
from csi_models.fields import STORABLE, RowId, StorableText, Timestamp
from fastapi import APIRouter, BackgroundTasks, HTTPException, Query
from pydantic import AfterValidator, BaseModel, ConfigDict, Field, model_validator
from sqlalchemy import select, text
from sqlalchemy.exc import DBAPIError, IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from ..backfill import BACKGROUND_LABEL_LOCK_WAIT, lock_label_changes
from ..db import SessionDep
from ..errors import ApiError
from ..training_samples_access import is_training_samples_permission_error

router = APIRouter()
log = structlog.get_logger(__name__)

MAX_OCCUPANTS = 100
MAX_NOTES_LENGTH = 1000
MAX_LIST_MINUTES = 10 * 366 * 24 * 60  # ten years
# Caps one window's relabel at a size a single statement can normally finish
# inside BACKFILL_STATEMENT_TIMEOUT; the timeout still bounds it.
MAX_LABEL_DURATION = timedelta(hours=24)


# ── Label resolution ──────────────────────────────────────────────────────────

# The labels that overlap the window, read once per statement. Every
# per-sample lookup below scans this short list instead of the whole labels
# table, which would cost one scan of every label per sample.
_CANDIDATE_LABELS = """
    WITH cand AS MATERIALIZED (
        SELECT room, time_start, time_end, created_at, id FROM labels
        WHERE time_start < :end AND time_end > :start
    )
"""

# The room that applies to a sample at ``{alias}.time``. Of the labels whose
# [time_start, time_end) covers the sample, the one that starts latest wins,
# so a short label inside a long one keeps its room. A tie goes to the label
# created last, then to the higher id. NULL when no label covers the sample.
_WINNING_ROOM = """(
    SELECT c.room FROM cand AS c
    WHERE c.time_start <= {alias}.time AND c.time_end > {alias}.time
    ORDER BY c.time_start DESC, c.created_at DESC, c.id DESC
    LIMIT 1
)"""

# One statement relabels a whole window, whatever the number of overlapping
# labels, so the request is bounded by one statement_timeout (#101). Rows that
# already carry the right label aren't written.
_RELABEL_CSI_SAMPLES = text(f"""
    {_CANDIDATE_LABELS}
    UPDATE csi_samples AS s
    SET label = {_WINNING_ROOM.format(alias="s")}
    WHERE s.time >= :start AND s.time < :end
      AND s.label IS DISTINCT FROM {_WINNING_ROOM.format(alias="s")}
""")

# Copies labeled raw rows that training_samples doesn't hold yet. Existing
# rows keep their label here; _RELABEL_TRAINING_SAMPLES sets it from labels.
_COPY_TRAINING_SAMPLES = text("""
    INSERT INTO training_samples
    SELECT time, receiver_id, transmitter_mac, rssi, noise_floor,
           channel, bandwidth, antenna_count, subcarrier_count,
           amplitude, phase, raw_bytes, label
    FROM csi_samples
    WHERE time >= :start AND time < :end AND label IS NOT NULL
    ON CONFLICT (time, receiver_id) DO NOTHING
""")

# The winning room is computed once per row and joined back on
# (time, receiver_id), the table's unique key.
_RELABEL_TRAINING_SAMPLES = text(f"""
    {_CANDIDATE_LABELS}
    UPDATE training_samples AS t
    SET label = w.room
    FROM (
        SELECT ts.time, ts.receiver_id, {_WINNING_ROOM.format(alias="ts")} AS room
        FROM training_samples AS ts
        WHERE ts.time >= :start AND ts.time < :end
    ) AS w
    WHERE t.time >= :start AND t.time < :end
      AND t.time = w.time AND t.receiver_id = w.receiver_id
      AND w.room IS NOT NULL
      AND t.label IS DISTINCT FROM w.room
""")

# The only training_samples delete: rows that no label covers any more.
_DELETE_UNLABELED_TRAINING_SAMPLES = text(f"""
    {_CANDIDATE_LABELS}
    DELETE FROM training_samples AS t
    WHERE t.time >= :start AND t.time < :end
      AND NOT EXISTS (
          SELECT 1 FROM cand AS c
          WHERE c.time_start <= t.time AND c.time_end > t.time
      )
""")


# ── Pydantic schemas ──────────────────────────────────────────────────────────


def _strip_room(value: str) -> str:
    value = value.strip()
    if not value:
        raise ValueError("room must not be empty")
    return value


TrimmedRoom = Annotated[StorableText, AfterValidator(_strip_room)]
Occupants = Annotated[int, Field(ge=0, le=MAX_OCCUPANTS, strict=True)]
Minutes = Annotated[int, Query(ge=1, le=MAX_LIST_MINUTES)]
Notes = Annotated[str, Field(max_length=MAX_NOTES_LENGTH), STORABLE]


class LabelCreate(BaseModel):
    """Body of ``POST /api/labels``."""

    time_start: Timestamp
    time_end: Timestamp
    room: TrimmedRoom
    occupants: Occupants = 1
    notes: Notes | None = None

    @model_validator(mode="after")
    def bounded_range(self) -> LabelCreate:
        """Reject a range that is empty, inverted, or too long."""
        if self.time_end <= self.time_start:
            raise ValueError("time_end must be after time_start")
        if self.time_end - self.time_start > MAX_LABEL_DURATION:
            raise ValueError("a label can't be longer than 24 hours")
        return self


class LabelUpdate(BaseModel):
    """Body of ``PATCH /api/labels/{id}``.

    The time range can't change: moving a window would mean re-deriving
    training rows the raw table may no longer hold. Unknown fields, the time
    range included, are rejected rather than ignored.
    """

    model_config = ConfigDict(extra="forbid")

    room: TrimmedRoom | None = None
    occupants: Occupants | None = None
    notes: Notes | None = None

    @model_validator(mode="after")
    def no_null_room_or_occupants(self) -> LabelUpdate:
        """Allow null only for notes, which is the one nullable column."""
        for field in ("room", "occupants"):
            if field in self.model_fields_set and getattr(self, field) is None:
                raise ValueError(f"{field} can't be null")
        return self


class LabelOut(BaseModel):
    """A stored label."""

    id: int
    time_start: datetime
    time_end: datetime
    room: str
    occupants: int
    notes: str | None
    created_at: datetime

    model_config = {"from_attributes": True}


# ── Sample relabeling ─────────────────────────────────────────────────────────


async def _relabel_csi_samples(session: AsyncSession, start: datetime, end: datetime) -> None:
    """Relabel raw samples in a window inside the caller's transaction.

    The caller has already called ``lock_label_changes`` in this transaction.
    """
    await session.execute(_RELABEL_CSI_SAMPLES, {"start": start, "end": end})


async def _relabel_csi_samples_best_effort(
    session: AsyncSession,
    start: datetime,
    end: datetime,
) -> bool:
    """Relabel raw samples in their own transaction; False if it failed."""
    try:
        await lock_label_changes(session, BACKGROUND_LABEL_LOCK_WAIT)
        await _relabel_csi_samples(session, start, end)
        await session.commit()
    except DBAPIError as exc:
        await session.rollback()
        log.warning(
            "csi_samples.backfill_skipped",
            reason="db_error",
            error=str(exc.orig),
            start=start.isoformat(),
            end=end.isoformat(),
        )
        return False
    return True


async def _resync_training_samples_best_effort(
    session: AsyncSession,
    start: datetime,
    end: datetime,
) -> bool:
    """Bring training_samples in a window in line with the labels table.

    Runs after the label change has committed, so a failure is logged rather
    than raised: a 500 for a change that succeeded would only mislead the
    client (#64). Raw rows are copied in, every row's label is set from the
    labels table, and only rows no label covers are deleted, so a window whose
    raw rows have expired keeps its training data (#105). Returns False if it
    failed.
    """
    params = {"start": start, "end": end}
    try:
        await lock_label_changes(session, BACKGROUND_LABEL_LOCK_WAIT)
        await session.execute(_COPY_TRAINING_SAMPLES, params)
        await session.execute(_RELABEL_TRAINING_SAMPLES, params)
        await session.execute(_DELETE_UNLABELED_TRAINING_SAMPLES, params)
        await session.commit()
    except DBAPIError as exc:
        await session.rollback()
        reason = "permission_denied" if is_training_samples_permission_error(exc) else "db_error"
        log.warning(
            "training_samples.resync_skipped",
            reason=reason,
            error=str(exc.orig),
            start=start.isoformat(),
            end=end.isoformat(),
        )
        return False
    return True


async def _backfill_label_best_effort(label_id: int, start: datetime, end: datetime) -> None:
    factory = get_session_factory()
    async with factory() as session:
        csi_ok = await _relabel_csi_samples_best_effort(session, start, end)
        training_ok = await _resync_training_samples_best_effort(session, start, end)
    # A failed CSI step leaves the new label off raw samples, and the copy
    # step then has nothing to copy, so either failure means the label's
    # samples aren't all labeled.
    finished = log.info if csi_ok and training_ok else log.warning
    finished(
        "label.backfill_completed" if csi_ok and training_ok else "label.backfill_incomplete",
        label_id=label_id,
        csi_samples_relabeled=csi_ok,
        training_samples_resynced=training_ok,
        start=start.isoformat(),
        end=end.isoformat(),
    )


def _unknown_room(room: str) -> HTTPException:
    return ApiError(
        422, "unknown_room", f"Room '{room}' does not exist — add it via manage rooms first"
    )


def _relabel_timed_out(
    event: str, label_id: int, start: datetime, end: datetime, exc: DBAPIError
) -> HTTPException:
    # Takes plain values: after a rollback the Label's attributes are expired,
    # and reading them would need another round trip.
    log.warning(
        event,
        reason="db_error",
        error=str(exc.orig),
        label_id=label_id,
        start=start.isoformat(),
        end=end.isoformat(),
    )
    return HTTPException(
        status_code=503,
        detail="The label change could not relabel samples in time; retry shortly.",
    )


def _label_busy(event: str, label_id: int, exc: DBAPIError) -> HTTPException:
    log.warning(event, reason="db_error", error=str(exc.orig), label_id=label_id)
    return HTTPException(
        status_code=503,
        detail="Another label change is still running; retry shortly.",
    )


async def _get_label_for_update(session: AsyncSession, label_id: int) -> Label:
    # The advisory lock already makes a concurrent PATCH or DELETE wait. The
    # row lock also holds off writers that don't take it.
    result = await session.execute(select(Label).where(Label.id == label_id).with_for_update())
    label = result.scalar_one_or_none()
    if label is None:
        raise HTTPException(status_code=404, detail="Label not found")
    return label


# ── Endpoints ─────────────────────────────────────────────────────────────────


@router.get("", response_model=list[LabelOut])
async def list_labels(session: SessionDep, minutes: Minutes = 120):
    """List labels that end within the last ``minutes`` minutes."""
    cutoff = datetime.now(tz=UTC) - timedelta(minutes=minutes)
    result = await session.execute(
        select(Label).where(Label.time_end >= cutoff).order_by(Label.time_start.desc())
    )
    return result.scalars().all()


@router.post("", response_model=LabelOut, status_code=201)
async def create_label(body: LabelCreate, background_tasks: BackgroundTasks, session: SessionDep):
    """Store a label and relabel its window in the background."""
    label = Label(
        time_start=body.time_start,
        time_end=body.time_end,
        room=body.room,
        occupants=body.occupants,
        notes=body.notes,
    )
    session.add(label)
    try:
        await session.flush()  # get label.id before backfill
    except IntegrityError:
        await session.rollback()
        raise _unknown_room(body.room) from None

    await session.commit()
    await session.refresh(label)
    response = LabelOut.model_validate(label)
    background_tasks.add_task(_backfill_label_best_effort, label.id, body.time_start, body.time_end)
    return response


@router.patch("/{label_id}", response_model=LabelOut)
async def update_label(label_id: RowId, body: LabelUpdate, session: SessionDep):
    """Change a label's room, occupants, or notes.

    A room change relabels the window's raw samples in the same bounded
    transaction, like a delete, then relabels training samples in place.
    No sample row is deleted.
    """
    try:
        await lock_label_changes(session)
        label = await _get_label_for_update(session, label_id)
    except DBAPIError as exc:
        await session.rollback()
        raise _label_busy("label.update_skipped", label_id, exc) from None
    changes = body.model_dump(exclude_unset=True)
    room_changed = "room" in changes and changes["room"] != label.room
    for field, value in changes.items():
        setattr(label, field, value)
    window_start, window_end = label.time_start, label.time_end

    try:
        await session.flush()
        if room_changed:
            await _relabel_csi_samples(session, window_start, window_end)
        await session.commit()
    except IntegrityError:
        await session.rollback()
        raise _unknown_room(changes["room"]) from None
    except DBAPIError as exc:
        await session.rollback()
        raise _relabel_timed_out(
            "label.update_skipped", label_id, window_start, window_end, exc
        ) from None

    await session.refresh(label)
    response = LabelOut.model_validate(label)
    if room_changed:
        await _resync_training_samples_best_effort(session, window_start, window_end)
    return response


@router.delete("/{label_id}", status_code=204)
async def delete_label(label_id: RowId, session: SessionDep):
    """Delete a label and relabel its window from the labels that remain."""
    try:
        await lock_label_changes(session)
        label = await _get_label_for_update(session, label_id)
    except DBAPIError as exc:
        await session.rollback()
        raise _label_busy("label.delete_skipped", label_id, exc) from None
    window_start, window_end = label.time_start, label.time_end

    # The label delete and its csi_samples relabel commit together, so a
    # deleted label never leaves its room on raw samples. The relabel can
    # block on a compressed chunk (#49), so it runs under bounded timeouts: a
    # write that can't finish is cancelled and the delete rolls back with a
    # retryable 503 instead of hanging the request.
    try:
        await session.delete(label)
        await session.flush()
        await _relabel_csi_samples(session, window_start, window_end)
        await session.commit()
    except DBAPIError as exc:
        await session.rollback()
        raise _relabel_timed_out(
            "label.delete_skipped", label_id, window_start, window_end, exc
        ) from None

    await _resync_training_samples_best_effort(session, window_start, window_end)
