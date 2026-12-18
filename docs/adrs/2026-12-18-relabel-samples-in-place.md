# ADR: Relabel samples in place, and let the latest-starting label win

## Record

| Field | Value |
| --- | --- |
| Date | 2026-12-18 |
| Status | Accepted |
| Owner | Danny Sauer |
| Author | Danny Sauer |
| Scope | How Freki updates `csi_samples.label` and `training_samples` when a label is created, edited, or deleted, and how label changes and room renames are serialized. |
| Related | [Separate training retention](2026-04-13-separate-training-samples-retention.md), [#105](https://github.com/dannysauer/grimnir/issues/105), [#101](https://github.com/dannysauer/grimnir/issues/101), [#64](https://github.com/dannysauer/grimnir/issues/64), [#107](https://github.com/dannysauer/grimnir/issues/107) |
| Implementation | `freki/src/freki/routers/labels.py`, `freki/src/freki/backfill.py`, `freki/src/freki/routers/rooms.py` |
| Revisit when | [#107](https://github.com/dannysauer/grimnir/issues/107) changes how training rows are keyed. |

## Business driver

Training data is only worth keeping if a person can fix a mistake in it.
Raw CSI expires after 14 days, and labeled rows live on in `training_samples`
([retention record](2026-04-13-separate-training-samples-retention.md)). But
deleting a label used to clear its range in `training_samples` and rebuild it
from `csi_samples`. For a label older than 14 days there was nothing to
rebuild from, so a correction erased the data it meant to fix. There was no
edit endpoint, so every correction was a delete
([#105](https://github.com/dannysauer/grimnir/issues/105)).

The delete also restored overlapping labels one `UPDATE` per label, each with
its own 15-second statement timeout. A range under many labels could hold a
worker for minutes ([#101](https://github.com/dannysauer/grimnir/issues/101)).

## Constraints

- A training row can't be copied again once its raw row has expired.
- A label change must finish in a fixed number of statement budgets, whatever
  the overlap count.
- Some installs can't write `training_samples` from Freki's role, so that step
  has to stay best effort ([#64](https://github.com/dannysauer/grimnir/issues/64)).
- No schema change. Changing how training rows are keyed is an open design
  choice in [#107](https://github.com/dannysauer/grimnir/issues/107).

## Decision

**Y statement:** We will relabel every affected sample in place from the
`labels` table, using one rule for overlaps, because that never needs raw rows
that may be gone and it runs in one statement per table.

- Where labels overlap, the label with the latest `time_start` wins, then the
  latest `created_at`, then the highest `id`. A short label inside a long one
  keeps its room.
- Create, a room change, and delete all end with the same relabel of the changed
  label's range. The rule doesn't depend on which change came last.
- Freki MUST NOT delete a `training_samples` row that a label still covers. It
  deletes only rows no label covers.
- `PATCH /api/labels/{id}` changes room, occupants, and notes. The time range
  stays fixed, because moving it would need raw rows that may have expired.
- The `csi_samples` relabel for a delete or a room change commits with the
  label change and returns `503` on a timeout. The `training_samples` step follows
  as best effort.
- Deletes, room changes, room renames, and every relabel take one
  transaction-scoped advisory lock before they touch a label or room row, so
  two relabels never work from different views of `labels`. A create's insert
  doesn't take it; its background relabel does.
- A label is at most 24 hours long, and its times need a time zone.

## Consequences

- Correcting or deleting an old label no longer loses training data that
  another label still covers.
- A delete or room change costs one `csi_samples` statement and three
  `training_samples` statements, each under the backfill timeouts. An edit to
  occupants or notes costs none.
- Each relabel and delete statement first reads the labels that overlap the
  range, then looks up
  each row among those. With 2,001 labels, relabeling six hours of
  one-per-second training rows took 0.29 seconds, against 5.98 seconds for a
  lookup into the whole `labels` table.
- A relabel of a long label in a compressed chunk can decompress more rows
  than TimescaleDB allows one transaction by default, so Freki lifts that
  limit inside these writes, room renames included. The statement timeout
  still bounds them.
- Label changes run one at a time. A PATCH, DELETE, or room rename that waits
  more than 2 seconds for the lock gets `503`. A background relabel waits up
  to 60 seconds, because nothing else would retry it.
- Labels longer than 24 hours made before the cap can still be edited and
  deleted, but their relabel may not finish inside the statement timeout.
- A label whose time range is wrong still has to be replaced. Create the
  corrected label first, then delete the old one: the training rows the new
  label covers survive the delete. Deleting first loses every training row
  only the old label covered once its raw rows have expired.

## Alternatives considered

### Keep "last writer wins"

The old create wrote its own room over its range, and the old delete replayed
the remaining labels oldest first. The result depended on the order of
changes, so the same set of labels could leave different data behind. We
rejected it.

### Let the label created last win

Simple, and it matches "the latest correction wins". But a person marking a
short visit to the hallway inside a long kitchen label, then fixing a typo in
the kitchen label, would lose the hallway. We chose the latest start instead,
because a label that starts later inside another is almost always the more
specific one.

### Key training rows by label id

[#107](https://github.com/dannysauer/grimnir/issues/107) would make a relabel
a metadata change that never touches sample rows. It needs a migration and a
training-data API change, so it's left for its own issue. This record doesn't
rule it out.
