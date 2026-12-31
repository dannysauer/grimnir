# ADR: Give each prediction an explicit state and an expiry

## Record

| Field | Value |
| --- | --- |
| Date | 2026-12-16 |
| Status | Accepted |
| Owner | Danny Sauer |
| Author | Danny Sauer |
| Scope | The prediction envelope Völva publishes and Freki serves, and when Völva publishes it. Excludes how the classifier is trained. |
| Related | [Store the current prediction in PostgreSQL](2026-04-18-current-prediction-in-postgres.md), [#110](https://github.com/dannysauer/grimnir/issues/110), [#87](https://github.com/dannysauer/grimnir/issues/87), [#135](https://github.com/dannysauer/grimnir/issues/135) |
| Implementation | `volva/src/volva/predict.py`, `freki/src/freki/routers/predictions.py` |

## Business driver

Home Assistant automations act on Grimnir's prediction, and the envelope
couldn't carry three things they need:

- **Nobody's home.** `empty` was a seeded room. When the classifier picked
  it, Völva published `empty: 1`, which reads as a person in a room named
  empty.
- **Grimnir doesn't know.** With no model, the envelope stayed whatever it
  last was. Every room at zero, the only other answer, reads as an empty
  house.
- **The answer is old.** Völva published only when the result changed, so a
  prediction from three days ago looked the same as one from a second ago.

## Constraints

- One envelope in one row, readable by any Freki replica (the PostgreSQL
  record).
- Freki and Völva may run on hosts whose clocks disagree.
- A reader shouldn't need to know Völva's settings to tell whether a
  prediction is current.

## Decision

**Y statement:** We will add a `state` of `occupied`, `empty`, or `unknown`
and a `ttl_seconds` to the envelope, have Völva republish on a timer, and have
Freki add `updated_at` and `stale` when it serves the envelope. A reader can
then tell nobody-home from don't-know, and a live prediction from a dead one,
from the envelope alone.

- Freki MUST reject an envelope whose rooms disagree with its state:
  `occupied` with nobody in any room, `empty` with somebody in one, or
  `unknown` with any rooms listed.
- `empty` MUST be a state, not a room. Völva treats the seeded `empty` room
  as the training label for that state and leaves it out of `rooms`, and
  Freki refuses it as a room.
- Völva MUST report `empty` only when every receiver with fresh votes answers
  `empty`. A receiver too unsure to answer blocks it, because a false
  nobody-home is the costly mistake: lights off, alarm armed.
- Völva MUST publish `unknown` when it has no model, no receiver has a vote
  younger than `VOTE_MAX_AGE_S`, or no receiver chose a room and one was
  unsure. A model swap drops every vote.
- Völva MUST republish an unchanged prediction more often than its TTL, and
  refuses to start unless `PREDICTION_TTL_S` is at least twice
  `PUBLISH_INTERVAL_S`. Freki MUST refuse a TTL over an hour, so a forged
  envelope can't pass as current for long after Völva stops overwriting it.
- Freki MUST judge staleness by the database clock, comparing `updated_at`
  with `now()`, not by Völva's `timestamp`.

## Consequences

- A reader checks `stale` first, then `state`. A reader that only looks at
  `rooms` gets the same counts as before for `occupied`, every room at zero
  for `empty`, and no rooms at all for `unknown`.
- Völva writes to the database every `PUBLISH_INTERVAL_S` seconds, default 15,
  instead of only on change. That's four small upserts a minute.
- The prediction stream emits a second time when an envelope goes stale, so a
  dashboard sees Völva stop without polling.
- A Völva that's older than Freki gets `422` on every publish until it's
  upgraded, because `state` and `ttl_seconds` are required. Both ship in the
  same chart. A row stored by an older Völva is read with a 60-second TTL, so
  it shows as stale rather than current.
- Votes now expire after `VOTE_MAX_AGE_S`, which covers the stale-vote part
  of [#87](https://github.com/dannysauer/grimnir/issues/87). A dropped CSI
  stream turns into `unknown` only once the votes age out, 30 seconds by
  default, so a brief reconnect doesn't flap the state.
- The rooms are still the union of per-receiver votes, so a second occupied
  room usually means two receivers disagreed.
  [#135](https://github.com/dannysauer/grimnir/issues/135) tracks one model
  across every receiver.

## Alternatives considered

### Keep publishing on change, and let readers compare `timestamp` with their clock

No change to Völva. But `timestamp` only moves when the result changes, so a
person sitting still for an hour looks the same as a dead Völva, and the
reader's clock may not match Völva's.

### Let Freki expire the row itself

Freki would mark the prediction `unknown` after a fixed age. That needs a
timer in every replica, or a reader-side rule that's the same thing. A TTL in
the envelope keeps the rule with the publisher, which knows how often it
publishes.

### Publish `unknown` the moment the CSI stream drops

Faster to admit a dead stream, but a two-second reconnect, as on a Freki
restart, would flip the state to `unknown` and back with the same votes.
Automations would see two changes that meant nothing.

### Report every room at zero for `unknown`

Readers that look only at `rooms` would keep working. They would also read
"Völva can't tell" as "nobody's home", which is what this change exists to
stop.
