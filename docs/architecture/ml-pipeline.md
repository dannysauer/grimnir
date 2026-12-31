# Grimnir ML pipeline

> **Summary:** A person labels time ranges with a room, Nornir fits a random
> forest on per-window statistics of the labeled CSI, and Völva applies the
> active model to the live stream and publishes which rooms look occupied.
> The pipeline works end to end, but it's a baseline: it names one room per
> receiver and has no way to say "nobody home".

## Flow

```mermaid
flowchart LR
    label["Label saved in dashboard"]
    ts[("training_samples")]
    job["Training job queued"]
    nornir["Nornir fits model"]
    model[("trained_models")]
    volva["Völva loads active model"]
    stream["/api/csi-stream"]
    pred[("current_predictions")]
    ha["Consumers"]

    label --> ts
    job --> nornir
    ts -->|"/api/training-data"| nornir
    nornir -->|"POST /api/models"| model
    model -->|"activate"| volva
    stream --> volva
    volva -->|"PUT /api/predictions/current"| pred
    pred --> ha
```

A label copies CSI rows into the training set. A queued job tells Nornir
which time range and rooms to train on. The uploaded model does nothing until
someone activates it in the dashboard, and then Völva picks it up and starts
publishing predictions.

## Labels

A label is a time range, a room, and an occupant count. Training uses only
the room name. The occupant count includes pets and never reaches the trainer
([#14](https://github.com/dannysauer/grimnir/issues/14)). To the label code,
`empty` is an ordinary room name. Völva treats a prediction of it as the
nobody-home state.

## Features

Both services call `csi_models.features.extract_features`, so training and
inference compute the same thing. The
[feature extraction record](../adrs/2026-04-18-shared-versioned-feature-extraction.md)
covers why.

A window is a run of consecutive rows from one receiver. The extractor takes
the mean and variance of each subcarrier's amplitude across the window and
returns them as one vector. Phase is off by default, because raw phase carries
hardware offsets that nothing removes yet
([#7](https://github.com/dannysauer/grimnir/issues/7)).

`feature_config` travels with each model and records the extractor version,
the statistics, and whether amplitude and phase were used. It doesn't record
the window size. Nornir takes that from the job's hyperparameters, default 50
rows, and Völva takes it from `WINDOW_SIZE`, also default 50
([#61](https://github.com/dannysauer/grimnir/issues/61)).

## Training

Nornir is a claim loop. It registers with Freki by heartbeat, claims the
oldest queued job it can see, and pages the labeled rows for the job's time
range and rooms.

It splits the rows into sessions. A new session starts when the label changes
or the rows stop for more than a minute, and no window spans two sessions.
Within a session each receiver fills one window at a time. A window ends
without being used when that receiver's rows stop for more than a minute, or
when its row layout changes. The layout is the bandwidth and the number of
amplitude and phase values in a row, counting only the channels the
`feature_config` uses. A row that's missing a channel the config uses, or
whose amplitude and phase lengths disagree when both are used, is dropped.
One model takes one vector width, so when windows of more than one layout
form, Nornir keeps the layout with the most windows. If the others hold more
than a quarter of all windows, the job fails instead, with a message naming
the most common layouts and the receivers that sent most of the rest.

Every row Nornir fetches is either in a kept window or counted under one
reason in `rows_dropped`:

| Reason | Rows |
| --- | --- |
| `bad_row` | Missing a channel the config uses, or amplitude and phase lengths disagree |
| `incomplete_window` | In a window that a session change, a receiver's own gap, or the end of the data cut short |
| `layout_change` | In a window that a change in its receiver's row layout cut short |
| `other_layout` | In full windows of a layout other than the one kept |

Before fitting, every room in the job needs at least `min_windows_per_room`
windows, default 10. A job that falls short fails with a message naming each
short room and its count, the layout kept, and the dropped counts. Nornir
also estimates the forest's worst-case size from the window count, the
classes, and the hyperparameters, and refuses a job over 512 MiB, so that
Völva can load the model within its 2 GiB memory limit. While reading the
data, Nornir stops a job that passes 1,000,000 windows, that holds more than
512 MiB of features and buffered rows, or that has more than 100,000 rows
waiting in partial windows across receivers, as a flood of spoofed receivers
would. Those caps, and fitting with at most eight threads, keep a job inside
Nornir's 4 GiB memory limit.

Nornir then scores the model on sessions it didn't train on. For each room it
holds out whole sessions, about a fifth of that room's windows. It tries the
room's sessions in a random order seeded from `random_state` and the room's
name, and takes each one that keeps the room's held-out total at or under 1.5
times that fifth, stopping once it reaches the fifth. If none fits, it takes
the smallest. At least one session always stays in training. Because each
room is seeded by its own name, adding a room to a job doesn't reshuffle
another room's sessions. It fits a scikit-learn `RandomForestClassifier` on
the rest, by default with classes weighted by how rare they are, and records
accuracy, macro F1, precision and recall per room, accuracy
per receiver, and a confusion matrix. If any room has only one session,
there's nothing honest to hold out, so the evaluation is skipped and says why.
Finally it fits the model it uploads on every window.

The model's `metrics` hold that evaluation and a `dataset` summary: the time
range and rooms, rows fetched and dropped, windows and sessions per room,
windows for each of the 64 busiest receivers, and the row layout used. The
[API reference](../api-reference.md#models) lists the fields.

The model is serialized with joblib and uploaded with its metrics and
`feature_config`. Nornir fails the job if the serialized model is over 128 MiB,
and Freki refuses one over that size. While a job runs, Nornir heartbeats it.
Freki fails a running job whose heartbeat goes stale and queues a copy, which
records its attempt number and the job it retries. A job on its
`MAX_JOB_ATTEMPTS`-th attempt, three by default, is failed without a copy, so
a spec that crashes Nornir every time stops after `MAX_JOB_ATTEMPTS` runs
instead of cycling forever.

The upload carries the job's claim, and it's also how the job completes:
Freki stores the model and marks the job complete in one transaction, and
only while the job is still running under that claim. A cancelled job, or
the original run of a job the reaper failed and queued again, gets `409`
and leaves no model.

When a job heartbeat gets `409`, the job is no longer Nornir's. Nornir stops
heartbeating it and stops training. It also sends one more heartbeat just
before uploading, so it can skip the upload when a cancel arrives near the end
of the fit.

Each job fetches its data and trains in a process of its own, which Nornir
kills to stop it. Nornir also stops and fails a job that has run for
`TRAINING_TIMEOUT_S`, two hours by default
([record](../adrs/2026-12-31-train-each-job-in-its-own-process.md)).

If the process dies by itself, Nornir fails the job and says why, as far as it
can tell. That covers a job the kernel kills for memory on Docker. Kubernetes
usually kills the whole container instead, and the reaper queues the job again
([memory limits](../deployment.md#memory-limits)).

Nornir keeps running when Freki is down or restarting. Reads and heartbeats
are retried three times over about four seconds when the connection fails or
Freki answers 502, 503, or 504, but not after a timeout. Listing, claiming,
and heartbeats that still fail are tried again on the next loop. A failed
upload fails the job, unless Freki answered `409`. When the failure report
can't reach Freki, the job stays running until the reaper fails it and queues
a copy. When the upload got no response and the failure report then gets
`409`, Nornir can't tell whether Freki stored the model before the response
was lost. It logs `job.upload_unconfirmed` and counts no failure.

## Inference

Völva polls Freki for the active model, and downloads and swaps it in when the
id changes. It refuses a model whose `feature_config.version` differs from its
own `FEATURE_VERSION`, or whose stored size is over 128 MiB, and keeps serving
the previous model when a refresh fails.

It follows `/api/csi-stream` and keeps a window per receiver. It judges each
row's layout the way Nornir does and drops a row it can't use. When the model
recorded the layout it was trained on, Völva also drops rows of any other
layout, since they'd give a vector of the wrong width. A change in a
receiver's layout, or a gap of more than a minute in its rows, ends its
partial window, so Völva never votes on a window of a kind Nornir wouldn't
train on. `volva_csi_rows_dropped_total` counts each dropped row by reason.

When CSI arrives faster than the stream sends it, Freki skips the older rows
and Völva isn't told, so a window can span a shorter gap. The features are
means and variances, so the window still works; it just covers more time.

Each full window gives that receiver one vote: a room, `empty`, or nothing
when the classifier's top class is below `MIN_CONFIDENCE`. Völva keeps each
receiver's last five votes and drops any older than `VOTE_MAX_AGE_S`. Each
receiver's most common remaining vote is its answer, with a tie going to the
newest vote. Then:

- If any receiver's answer is a room, the state is `occupied`. Every room a
  receiver chose gets `human_count: 1`, and the rest get 0.
- If every receiver with fresh votes answers `empty`, the state is `empty`
  and every room gets 0. One unsure receiver is enough to stop it, because a
  false empty house is the expensive mistake for an automation. `empty` is a
  training label for this state, not a room in the output.
- Otherwise the state is `unknown`, with no rooms. That's also the state with
  no active model, and once the CSI stream has been down longer than
  `VOTE_MAX_AGE_S`. A model swap drops every vote.

Völva checks once a second, publishes to `PUT /api/predictions/current` when
the state changes, and republishes every `PUBLISH_INTERVAL_S` seconds while it
doesn't. Each
envelope carries `ttl_seconds`, and Freki marks it stale once it's older than
that, so a reader can tell a current prediction from the last one Völva sent
before it stopped. The [API reference](../api-reference.md#predictions) has
the envelope.

`/health` returns `503` when the model-refresh, inference, or publishing loop
has stopped.

## What the pipeline can't do yet

- It reports an empty house only if it was trained on `empty` labels.
  Without them, the classifier always picks a room.
- It can't place two people. Each receiver votes for one room, and the votes
  are merged, so a second "occupied" room usually means two receivers
  disagreed. [#135](https://github.com/dannysauer/grimnir/issues/135) tracks
  one model across all receivers.
- It can't tell a pet from a person, or one person from another.
- It can't measure anything periodic, such as breathing. Window statistics
  throw away the time series, and the samples have no capture timestamps.

The [sensing roadmap](../design/2026-11-15-sensing-roadmap.md) design doc
covers what would have to change for each of these.
