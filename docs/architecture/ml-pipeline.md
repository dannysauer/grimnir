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

One part of this flow doesn't work as drawn: a job that was cancelled, or
failed by the orphan reaper, keeps training and still uploads its model
([#106](https://github.com/dannysauer/grimnir/issues/106)).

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
oldest queued job it can see, and pages the labeled rows for the job's time range and
rooms. It builds windows per receiver, pools the windows from all receivers
into one dataset, and fits a scikit-learn `RandomForestClassifier` whose
classes are room names.

It holds out a random 20% of the windows and reports accuracy and macro F1 on
them. Adjacent windows are nearly identical, so those numbers run high
([#61](https://github.com/dannysauer/grimnir/issues/61)).

The model is serialized with joblib and uploaded with its metrics and
`feature_config`. While a job runs, Nornir heartbeats it. Freki fails a
running job whose heartbeat goes stale and queues a copy, which records its
attempt number and the job it retries. A job on its `MAX_JOB_ATTEMPTS`-th
attempt, three by default, is failed without a copy, so a spec that crashes
Nornir every time stops after `MAX_JOB_ATTEMPTS` runs instead of cycling
forever.

## Inference

Völva polls Freki for the active model and swaps it in when the id changes.
It refuses a model whose `feature_config.version` differs from its own
`FEATURE_VERSION`, and keeps serving the previous model when a refresh fails.

It follows `/api/csi-stream` and keeps a window per receiver. When CSI arrives
faster than the stream sends it, Freki skips the older rows and Völva isn't
told, so a window can span a gap. The features are means and variances, so
the window still works; it just covers more time.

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
