# ADR: Refuse bad input as bad input, with an error code that doesn't change

## Record

| Field | Value |
| --- | --- |
| Date | 2026-12-31 |
| Status | Accepted |
| Owner | Danny Sauer |
| Author | Danny Sauer |
| Scope | What Freki does with a request it can't store or can't afford, and the body of every error it returns. Excludes model uploads, which have their own limits, and who may send a request at all. |
| Related | [#108](https://github.com/dannysauer/grimnir/issues/108), [Bound a model's size at every step](2026-12-30-bound-model-size-end-to-end.md), [Defer authentication](2026-11-27-defer-authentication.md) |
| Implementation | `mimir/src/csi_models/fields.py`, `mimir/src/csi_models/sql/010_labels_occupants_check.sql`, `freki/src/freki/errors.py`, `freki/src/freki/body_limit.py`, `freki/src/freki/sse.py` |

## Business driver

A client's mistake often came back as `500 Internal Server Error`. That tells
the client to retry, and tells whoever reads the logs that Freki is broken.
Agents and scripts are going to call this API as well as the dashboard, and
they need to tell "fix your request" from "try again" without reading prose.

Freki also read a JSON body of any size into memory, and let any number of
clients hold a stream open, each polling the database. Clients that left a
stream leaked database connections.

## Constraints

- PostgreSQL refuses values that Python and JSON allow: text with a null
  character, a number too large for its column, `NaN` in `JSONB`.
- The dashboard shows `detail` to people, so its shape has to stay.
- FastAPI reads a whole JSON body before it checks any field.

## Decision

**Y statement:** We will check every value against what the database can store
before using it, and give every error a stable code, because a client can only
react correctly to an error it can recognize.

- Request models MUST take IDs, times, and free text as the types in
  `csi_models.fields`, which accept only what PostgreSQL can store.
- When PostgreSQL still refuses a value and the endpoint has no more specific
  answer, Freki MUST answer `422`, or `409` for
  a broken constraint, and log `request.refused_by_database`. Any other
  database error stays a `500`.
- Every JSON error body MUST have `detail`, for people, and `code`, for
  programs. A code keeps its meaning once released. A validation error MUST NOT
  repeat the input.
- Freki MUST refuse a request body over 64 KiB, other than a model upload, and
  stop reading it once it passes that.
- A stream's database query MUST run to its end when the client leaves, and the
  stream MUST count as open until then.
- One Freki process MUST refuse a stream on an endpoint that already has 32
  open.
- A job's failure report is the exception: Freki cuts or cleans the text
  instead of refusing it, because the report matters more than its wording.

## Evidence

A script sent 64 requests, most of them malformed, to a running Freki with a
real database. Before the change, 32 got a `500`. After it, none did. Most of
them are now tests in `freki/tests/integration/test_bad_input_db.py`.

A 1 MiB body with 131,000 unknown fields held up every other request for about
0.6 seconds while Freki listed them. The largest body a Grimnir client sends
besides a model is a few KiB, so 64 KiB leaves room and cuts that cost about 16
times.

Opening and closing 25 streams four times on each endpoint left more than 60
database connections open, from a pool meant to stop at 15. A client that left
cancelled its query and the cleanup after it. With queries left to finish, 5
stayed open.

The 32 streams are a choice, not a measurement. A house needs one stream for
each open dashboard and one for Völva.

## Consequences

- Free-form JSON, such as a model's metrics, can be nested at most 32 levels.
  PostgreSQL stores deeper nesting than Freki can write back out, so one such
  row used to break the list it was in until someone deleted it.
- A client can branch on `code`, and `detail` can be reworded freely.
- An ID that's zero, negative, or too large for its column gets `422`. Zero used
  to get `404`, and one too large got a `500` or a misleading `503`.
- `GET /api/training-data` and `PUT /api/predictions/current` now refuse a time
  without a zone. They used to guess, and Grimnir's own clients always send
  one.
- A daemon's `ip_address` has to be one address. A network such as
  `10.0.0.0/8` used to be stored.
- The cap counts each Freki process alone, so two replicas allow twice as many.
- A client that opens 32 streams on one endpoint can keep others off it. The
  cap is for each endpoint, so open dashboards can't block Völva, but a hostile
  client still can until Freki has authentication.
- A database refusal caused by a bug in Freki also looks like the client's
  fault. The log line is there to catch that.
- Migration `010` sets any negative occupant count already stored to 0. What
  the person meant can't be recovered, and training doesn't use the count.

## Alternatives considered

- **Only turn database errors into `422`.** It's far less code, but the message
  can't name the field, and a query that a value breaks before it reaches
  PostgreSQL still fails.
- **RFC 9457 problem details.** It's a standard, but it renames `detail`'s
  neighbors and replaces FastAPI's validation format, which every client here
  already reads. One added key gets the same result.
- **A cap on streams for each client address.** Behind an ingress, every client
  has the same address.

## Rollback

Revert the change, but keep `010_labels_occupants_check.sql`. Migrated databases
have recorded its number and checksum, so another file numbered `010` would stop
Freki and Geri from starting. The constraint does no harm. To remove it, add a
migration that drops `labels_occupants_not_negative`.
