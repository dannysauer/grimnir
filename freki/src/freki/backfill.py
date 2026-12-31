"""
backfill.py

Shared guard rails for bulk writes that touch the csi_samples hypertable.

Bulk UPDATEs over csi_samples can block behind TimescaleDB compression
locks (#49), so every such write runs with SET LOCAL timeouts. A write that
can't finish inside the budget is cancelled by Postgres and surfaces as a
DBAPIError, which the caller maps to a retryable error rather than hanging
the request.

TimescaleDB also refuses a write that would decompress more than
``timescaledb.max_tuples_decompressed_per_dml_transaction`` rows, 100,000 by
default, which a relabel of a long label in a compressed chunk passes. The
statement timeout already bounds these writes, so that limit is lifted for
the transaction.
"""

from __future__ import annotations

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

BACKFILL_LOCK_TIMEOUT = "2s"
BACKFILL_STATEMENT_TIMEOUT = "15s"

# How long an interactive label or room change waits for the label-change
# lock, and how long a background relabel, which nobody is waiting on, does.
LABEL_LOCK_WAIT = BACKFILL_LOCK_TIMEOUT
BACKGROUND_LABEL_LOCK_WAIT = "60s"

# Label changes, room renames, and the relabels that follow them take this
# transaction-scoped lock, so no two of them compute a window's labels from
# different views of the labels table. The key is arbitrary but fixed.
_LABEL_CHANGE_LOCK = text("SELECT pg_advisory_xact_lock(4105101)")

# 0 means no limit. The setting is looked up first, so a TimescaleDB without
# it is left alone.
_LIFT_DECOMPRESSION_LIMIT = text("""
    SELECT set_config(name, '0', true) FROM pg_settings
    WHERE name = 'timescaledb.max_tuples_decompressed_per_dml_transaction'
""")


async def lock_label_changes(session: AsyncSession, wait: str = LABEL_LOCK_WAIT) -> None:
    """Take the label-change lock, waiting up to ``wait``, then set the timeouts.

    The lock is held until the transaction ends. Take it before changing a
    label or room row, so every holder takes the locks in the same order.
    """
    await session.execute(text("SELECT set_config('lock_timeout', :wait, true)"), {"wait": wait})
    await session.execute(_LABEL_CHANGE_LOCK)
    await set_backfill_timeouts(session)


async def set_backfill_timeouts(session: AsyncSession) -> None:
    """Bound lock and statement waits, and lift the decompression row limit."""
    await session.execute(text(f"SET LOCAL lock_timeout = '{BACKFILL_LOCK_TIMEOUT}'"))
    await session.execute(text(f"SET LOCAL statement_timeout = '{BACKFILL_STATEMENT_TIMEOUT}'"))
    await session.execute(_LIFT_DECOMPRESSION_LIMIT)
