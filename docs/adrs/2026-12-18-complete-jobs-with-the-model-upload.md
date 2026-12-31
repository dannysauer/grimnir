# ADR: Complete a training job with its model upload

## Record

| Field | Value |
| --- | --- |
| Date | 2026-12-18 |
| Status | Accepted |
| Owner | Danny Sauer |
| Author | Danny Sauer |
| Scope | How Nornir hands a trained model to Freki and marks its job complete. Excludes models uploaded without a training job. |
| Related | [#106](https://github.com/dannysauer/grimnir/issues/106), [#85](https://github.com/dannysauer/grimnir/issues/85); extends [Gate machine-only ML writes with optional shared secrets](2026-04-18-shared-secrets-for-ml-writes.md) |
| Implementation | `freki/src/freki/routers/models.py`, `nornir/src/nornir/main.py`, `nornir/src/nornir/freki_client.py` |
| Revisit when | Freki gets general authentication ([#5](https://github.com/dannysauer/grimnir/issues/5)), or a model upload has to outlive the job that trained it. |

## Business driver

Nornir uploaded a model and then called `complete` as a second request. The
upload didn't check the job, so a job that had been cancelled, or failed by
the reaper and queued again, still got a model. Whoever activated the newest
model could pick one from a run nobody wanted, and a job queued again could
end up with two models
([#106](https://github.com/dannysauer/grimnir/issues/106)).

## Constraints

- A fit can't be interrupted, so a cancel can land at any point before the
  upload.
- Nornir learns of a cancel only from a heartbeat. Even a heartbeat sent
  just before the upload leaves the upload itself unguarded.
- Nornir and Freki ship together from one repository and one release.

## Decision

**Y statement:** We will make the model upload complete its training job in
the same transaction, only while the job is running under the uploading
daemon's id and claim token, because a model and a job state that are written
separately can disagree, and checking first always leaves a gap.

- A model upload that names a training job MUST carry the daemon id and claim
  token. Freki MUST store the model only while the job is running under that
  claim, and MUST mark the job complete in the same transaction.
- Completing a job this way is a control call. When `ML_CONTROL_SHARED_SECRET`
  is set, the upload MUST carry `X-Grimnir-ML-Control-Secret` as well as the
  model-upload secret.
- Nornir doesn't call `complete` after an upload. The `complete` endpoint
  stays, under the same claim check.

## Consequences

- A cancelled or reaped job gets `409`, and Freki keeps no model from it.
- An upload whose response is lost may still have completed the job. Nornir
  then finds the job gone when it reports the failure, and logs that it can't
  tell whether its model was stored.
- A Nornir from before this change uploads with no claim and gets `422`, so
  its jobs fail. A newer Nornir against an older Freki stores its model but
  never completes the job; the reaper fails it and queues a copy, which does
  the same, so models pile up until Freki is upgraded. Upgrade both together.
- An upload for a training job needs both secrets when both are set.

## Alternatives considered

### Check the job, then upload

Nornir already heartbeats the job just before uploading. That narrows the gap
to the upload's own duration, but a cancel during the upload still leaves a
model for a cancelled job.

### Upload, then delete the model if completing fails

That needs a second request that can fail too, and the model is visible to
anyone listing models between the two.

## Corrections

- 2026-12-31: Nornir can now stop a fit, by killing the process it runs in. See
  [Train each job in its own process](2026-12-31-train-each-job-in-its-own-process.md).
  A cancel can still land after the last heartbeat, so the decision is
  unchanged.
