# API Reference

Freki is the public HTTP API for Grimnir. It also serves Hlidskjalf, the
single-file dashboard, when `FRONTEND_DIR` points at the dashboard directory in
the container.

At runtime, FastAPI exposes generated OpenAPI and browser docs:

| Path | Purpose |
|------|---------|
| `/openapi.json` | Generated OpenAPI schema from FastAPI. |
| `/docs` | Swagger UI generated from the current app. |
| `/redoc` | ReDoc generated from the current app. |

These generated pages are useful for exact request and response schemas. This
document records the stable product surface and integration behavior.

## Dashboard and Generated Documentation

When `FRONTEND_DIR` exists, Freki mounts it at `/` with FastAPI `StaticFiles` and
HTML index fallback enabled.

Freki sends no CORS headers, so a browser page served from another origin
can't read its responses. The dashboard is served by Freki itself and isn't
affected. Server-side clients such as Völva, Nornir, and Home Assistant don't
use CORS.

| Method | Path | Auth | Description |
|--------|------|------|-------------|
| GET | `/` | None | Hlidskjalf dashboard shell from `hlidskjalf/index.html`. |
| GET | `/label-preview.html` | None | Static label-preview helper page when present in the frontend directory. |
| GET | `/openapi.json` | None | Generated Freki OpenAPI schema. |
| GET | `/docs` | None | Generated Swagger UI. |
| GET | `/redoc` | None | Generated ReDoc UI. |

## Client Header

Every request under `/api/` other than `GET`, `HEAD`, or `OPTIONS` must carry
an `X-Grimnir-Client` header naming the client. Freki answers `403` without it.
The dashboard sends `hlidskjalf`, Nornir sends `nornir`, and Völva sends
`volva`. Reads don't need it.

A script that changes Grimnir sends the header too:

```bash
curl -fsS -X POST http://freki.example.com/api/rooms \
  -H 'X-Grimnir-Client: my-script' \
  -H 'Content-Type: application/json' \
  -d '{"name": "office", "floor": 1}'
```

In the Swagger UI at `/docs`, use **Authorize** and enter any client name
before trying a write; the page keeps it across reloads. The generated
OpenAPI schema declares the header as the `GrimnirClient` scheme on every
operation that needs it.

The header isn't authentication. It makes a browser ask before sending a
cross-origin request, and Freki never says yes, so web pages can't change
Grimnir. See [Require a client header](adrs/2026-12-12-require-client-header.md).

## Host Check

Freki refuses any request, on any path, unless its `Host` header is an IP
address, `localhost`, or a name in `ALLOWED_HOSTS`. An HTTP request gets `400`
with the plain-text body `Host not allowed; see ALLOWED_HOSTS`, and a
WebSocket is closed with code `1008`. That stops a page using DNS rebinding to
pass as Freki's own origin. The `curl`
example above needs `freki.example.com` in `ALLOWED_HOSTS`, or Freki's IP
address in the URL. See
[Answer only to known host names](adrs/2026-12-15-check-host-header.md).

## Errors

Every error response from an `/api/` endpoint is a JSON object with two keys:

```json
{"detail": "Room 'attic' does not exist — add it via manage rooms first", "code": "unknown_room"}
```

`detail` is for people, and its wording can change. `code` is for programs, and
keeps its meaning.

| Status | `code` | Meaning |
|--------|--------|---------|
| 400 | `bad_request` | The body can't be read: it isn't valid UTF-8, it's nested too deeply, or it isn't a valid form. |
| 401 | `unauthorized` | A shared secret is missing or wrong. |
| 403 | `client_header_required` | The [client header](#client-header) is missing. |
| 404 | `not_found` | No such path or object. |
| 405 | `method_not_allowed` | The path doesn't take this method. |
| 409 | `conflict` | The request doesn't fit the current state, such as claiming a job that's already running or doesn't exist. |
| 411 | `length_required` | A model upload has no `Content-Length`. |
| 413 | `too_large` | The body is over 64 KiB, or over the limit for a [model](#models). |
| 415 | `unsupported_media_type` | A model upload isn't `multipart/form-data`. |
| 422 | `validation_failed` | The JSON has a syntax error, a field is missing, or a value or combination of values isn't allowed. `detail` is usually a list of up to 20 objects with `type`, `loc`, and `msg`, and sometimes a string. |
| 422 | `unknown_room` | A label or training job names a room that doesn't exist. |
| 422 | `invalid_cursor` | A training-data cursor didn't come from Freki. |
| 422 | `invalid_value` | PostgreSQL can't store a value. |
| 500 | `internal_error` | A bug in Freki, or the database can't be reached. |
| 503 | `busy` | Something else is using what the request needs, or the work didn't finish in time. Try again. |
| 503 | `too_many_streams` | The endpoint already has 32 open streams. Try again after `Retry-After` seconds. |

The [host check](#host-check) answers in plain text. Once `/api/stream` is open,
it reports a failure as an `error` event that holds the same two keys.

These rules apply to what a client sends:

- A time needs a time zone and a year from 1970 to 2999.
- An ID is from 1 to 2147483647.
- Text can't contain a null character or invalid Unicode, except a failed job's
  `error`, which Freki cleans instead.

See [Refuse bad input with stable error codes](adrs/2026-12-31-refuse-bad-input-with-stable-error-codes.md).

## Service Endpoints

| Method | Path | Auth | Description |
|--------|------|------|-------------|
| GET | `/health` | None | Freki liveness check. Returns `{"status": "ok"}`. |
| GET | `/metrics` | None | Prometheus metrics generated by `prometheus-fastapi-instrumentator`. Excluded from the OpenAPI schema. |

## Receiver Status and CSI Streams

| Method | Path | Query or body | Description |
|--------|------|---------------|-------------|
| GET | `/api/stream` | None | Server-Sent Events snapshot of active receivers and recent RSSI stats once per second. |
| GET | `/api/csi-stream` | None | Server-Sent Events tail of raw CSI rows, oldest first. Starts at the current tail and emits new rows. Each poll sends at most `CSI_STREAM_MAX_BATCH` rows, the newest; when more arrived since the last poll, the older ones are skipped, and Freki logs `csi_stream.rows_skipped` at most once a minute. Used by Völva. |
| GET | `/api/history/receivers` | None | Lists receivers with heartbeat data. |
| GET | `/api/history/variance` | `receiver_id` required, `minutes` optional, 1 to 1440, default 60 | Returns per-minute RSSI variance. Falls back to raw samples if the continuous aggregate is still sparse. |
| GET | `/api/history/snapshot` | `receiver_id` required, `limit` optional, 1 to 50, default 1 | Returns recent raw CSI samples for heatmap rendering. |

Each Freki process allows 32 open streams on each SSE endpoint, and answers
`503` to any more. The endpoints use `text/event-stream`, disable proxy buffering with
`X-Accel-Buffering: no`, and send keepalive comments when idle where implemented.

## Rooms and Labels

| Method | Path | Query or body | Description |
|--------|------|---------------|-------------|
| GET | `/api/rooms` | None | Lists rooms ordered by floor and name. |
| POST | `/api/rooms` | JSON `{"name": string, "floor": integer}`, with `floor` from -32768 to 32767, default 0 | Creates a room. The name is 1 to 64 characters after trimming, because predictions and training jobs accept no longer room name. Returns `409` when the room already exists. |
| PATCH | `/api/rooms/{room_name}` | JSON with optional `name` and `floor`, within the limits for `POST` | Updates room metadata. A new name has the same 1 to 64 character limit as on create. A name change atomically cascades to labels and rewrites the stored label on `csi_samples` and `training_samples`, so historical and training data follow the room. The rename takes the label-change lock first, and the label rewrite runs under bounded lock and statement timeouts; if another label or room change holds the lock, or the rewrite can't finish, the rename rolls back and returns `503` so it can be retried. |
| DELETE | `/api/rooms/{room_name}` | None | Deletes a room. Returns `409` when labels still reference it. |
| GET | `/api/labels` | `minutes` optional, 1 to 5270400 (ten years), default 120 | Lists labels whose end time is within the requested window. |
| POST | `/api/labels` | JSON `time_start` and `time_end` with a time zone, `time_end` after `time_start` and at most 24 hours later, `room`, `occupants` an integer from 0 to 100 (default 1), optional `notes` up to 1000 characters | Creates a label and relabels its range in CSI samples and training samples in the background, best effort. Returns `422` for an unknown room. |
| PATCH | `/api/labels/{label_id}` | JSON with any of `room`, `occupants`, and `notes`; `notes` may be `null`, `room` and `occupants` may not, and the POST bounds apply | Changes a label without deleting any sample row. A room change relabels the range's CSI samples in the same transaction, then relabels its training samples in place, best effort. The time range can't change, and an unknown field returns `422`. Returns `404` for an unknown label, `422` for an unknown room, and `503` if another label change holds the label lock or the relabel can't finish in time. |
| DELETE | `/api/labels/{label_id}` | None | Deletes a label and relabels its range's CSI samples from the labels that remain, in one bounded transaction. Training samples are then relabeled in place, best effort, and only rows no label covers are deleted. Returns `404` for an unknown label, and `503`, which can be retried, if another label change holds the label lock or the CSI relabel can't finish in time. |

## Training Data, Daemons, and Jobs

Nornir uses these endpoints to register itself, claim jobs, fetch data, and
report status.

When `ML_CONTROL_SHARED_SECRET` is configured, machine-control writes require
the `X-Grimnir-ML-Control-Secret` header. This applies to daemon heartbeat,
training job claim, heartbeat, complete, and fail calls, and a model upload
for a training job.

| Method | Path | Query or body | Description |
|--------|------|---------------|-------------|
| GET | `/api/training-data` | `time_start` and `time_end` with a time zone, `rooms`, optional `cursor`, optional `page_size` 1 to 5000 | Cursor-paginated labeled CSI export. `rooms` is a comma-separated list with 1 to 32 entries. |
| GET | `/api/training-daemons` | None | Lists registered training daemons. |
| POST | `/api/training-daemons/heartbeat` | JSON `name` and `host` of 1 to 255 characters, optional `ip_address` (one IPv4 or IPv6 address, not a network), optional `capabilities` object of at most 8192 characters of JSON, nested at most 32 levels | Upserts a daemon row and updates `last_seen`. Requires ML control secret when configured. |
| GET | `/api/training-jobs` | Optional `status`, optional `limit`, default 50, max 500 | Lists training jobs. |
| POST | `/api/training-jobs` | JSON object with a `spec` object, described below | Enqueues a job. Returns `422` for an invalid spec or an unknown room. |
| POST | `/api/training-jobs/{job_id}/claim` | JSON `{"daemon_id": integer}` | Claims a queued job with a race-free conditional update. Requires ML control secret when configured. |
| POST | `/api/training-jobs/{job_id}/heartbeat` | JSON `daemon_id`, `claim_token` (16 to 255 characters) | Updates heartbeat for the owning daemon and claim token. |
| POST | `/api/training-jobs/{job_id}/complete` | JSON `daemon_id`, `claim_token` | Marks the owned running job complete and clears the claim token, without a model. Nornir completes a job by uploading its model instead. |
| POST | `/api/training-jobs/{job_id}/fail` | JSON `daemon_id`, `claim_token`, `error` | Marks the owned running job failed and clears the claim token. Null characters are removed from `error`, and one over 4000 characters is cut. |
| POST | `/api/training-jobs/{job_id}/cancel` | None | Cancels a queued or running job. |

Training jobs use these statuses: `queued`, `running`, `failed`, `complete`,
and `cancelled`. Every job object also has `attempt`, which is 1 for a job
someone queued and one more for each copy the reaper queues, and `retry_of`,
the id of the job a copy retries, or `null`.

A job `spec` takes these fields. Any other key, at any level, gets `422`, so a
misspelled setting fails when the job is created rather than being ignored.

| Field | Default | Meaning |
|-------|---------|---------|
| `time_start`, `time_end` | Required | The labeled time range to train on, with a time zone, such as `2026-06-01T00:00:00Z`. `time_end` must be later. |
| `rooms` | Required | 2 to 32 room names of 1 to 64 characters, no repeats. Each needs at least `min_windows_per_room` windows of data, or the job fails before fitting. |
| `min_windows_per_room` | `10` | Fewest windows a room may have, 2 to 100000. |
| `model_type` | `random_forest` | The only model type. |
| `hyperparams.window_size` | `50` | Rows per window, 2 to 1000. |
| `hyperparams.n_estimators` | `100` | Trees in the forest, 1 to 500. |
| `hyperparams.max_depth` | `12` | Deepest a tree may grow, 1 to 30. |
| `hyperparams.min_samples_leaf` | `1` | Fewest windows in a leaf, 1 to 1000. |
| `hyperparams.class_weight` | `balanced` | `balanced`, `balanced_subsample`, or `null` to weight every window equally. |
| `hyperparams.random_state` | `42` | Seed for the forest and the held-out session choice, 0 to 4294967295. |
| `feature_config.version` | `1` | Must equal the `FEATURE_VERSION` that Nornir and Völva run. |
| `feature_config.stats` | `["mean", "var"]` | Statistics to take of each value across a window, in this order. At least one, no repeats. |
| `feature_config.include_amplitude` | `true` | Use amplitude. |
| `feature_config.include_phase` | `false` | Use phase. At least one of the two must be `true`. |

The bounds keep one job from tying up Nornir for hours or exhausting its
memory. Nornir also fails a job:

- While reading the data, once it has more than 1,000,000 windows, more than
  512 MiB of features and buffered rows, or more than 100,000 rows waiting in
  partial windows across receivers.
- Before fitting, when more than a quarter of the windows aren't in the most
  common row layout, or when the forest's worst-case size is over 512 MiB.
- After fitting, when the serialized model is over 128 MiB.

Each error names what to change.

The spec model is `JobSpec` in `mimir/src/csi_models/training_spec.py`.

## Models

A model's `metrics`, as Nornir writes them:

| Key | Meaning |
|-----|---------|
| `accuracy`, `f1_macro` | From the held-out sessions, or `null` when the evaluation was skipped. |
| `evaluation.skipped` | Present instead of the fields below when a room has only one session, with the reason. |
| `evaluation.split` | `held_out_sessions`. |
| `evaluation.train_windows`, `evaluation.test_windows`, `evaluation.test_sessions` | How the evaluation split the data. |
| `evaluation.per_room` | Room name to `precision`, `recall`, `f1`, and `support`, the number of held-out windows. |
| `evaluation.per_receiver_accuracy` | Receiver id, as a string, to accuracy on that receiver's held-out windows, for the 64 receivers with the most of them. |
| `evaluation.confusion_matrix` | `labels`, the room order, and `rows`: `rows[i][j]` counts windows of room `i` predicted as room `j`. |
| `dataset` | `time_start`, `time_end`, `rooms`, `rows_fetched`, `rows_used`, `rows_dropped` by reason, `windows`, `windows_per_room`, `sessions_per_room`, `receivers`, `windows_per_receiver`, and `layout`. `receivers` counts the receivers with at least one window used; `windows_per_receiver` lists the 64 with the most windows. `rows_used` plus every `rows_dropped` count equals `rows_fetched`. The [ML pipeline page](architecture/ml-pipeline.md#training) lists the reasons. |
| `dataset.layout` | `bandwidth`, `amplitude_values`, and `phase_values` of the rows the model was trained on. A channel the `feature_config` doesn't use counts as 0. Völva drops rows of any other layout. |
| `fit_duration_s`, `evaluation_duration_s` | Seconds spent fitting the uploaded model, and seconds spent on the evaluation. |
| `classes`, `feature_dim`, `model_type`, `window_size`, `feature_version` | What was fitted, and how. |

The uploaded model is fitted on every window, so the evaluation scores a
sibling fitted without the held-out sessions, not the uploaded model itself.

When `MODEL_UPLOAD_SHARED_SECRET` is configured, `POST /api/models` requires
the `X-Grimnir-Model-Upload-Secret` header. Nornir sends it automatically when
the same environment variable is configured for the daemon.

| Method | Path | Query or body | Description |
|--------|------|---------------|-------------|
| GET | `/api/models` | Optional `limit`, default 50, max 500 | Lists model metadata without loading model bytes. |
| GET | `/api/models/active` | None | Returns active model metadata or `404` when no model is active. |
| GET | `/api/models/{model_id}/data` | None | Downloads the raw serialized model bytes as `application/octet-stream`. |
| POST | `/api/models` | `multipart/form-data`: `name` of 1 to 255 characters, `metrics` JSON string, `feature_config` JSON string of at most 4096 characters, optional `training_job_id` with its `daemon_id` and `claim_token` (16 to 255 characters), `model_data` file | Uploads a trained model. Validates the JSON, and stores `feature_config` as parsed, with defaults filled in. With `training_job_id`, it also completes the job in the same transaction, and needs the ML control secret when configured. Returns `409` and stores nothing when the job isn't running under that daemon and claim token, and `422` when `daemon_id` or `claim_token` is missing, or sent without `training_job_id`. Returns `413` when `model_data` is over 128 MiB, `411` when the request has no `Content-Length`, `415` when it isn't `multipart/form-data`, and `400` when it has more than eight fields besides `model_data`. Freki stores one upload at a time. Another waits up to 15 seconds for its turn, then gets `503`. |
| POST | `/api/models/{model_id}/activate` | None | Atomically marks one model active and clears the previous active model. Returns `503` if another activation holds the lock for more than a few seconds. |

## Predictions

Völva writes the current prediction to Freki. Home Assistant and dashboards
read it or subscribe to it.

When `ML_CONTROL_SHARED_SECRET` is configured, the `PUT` requires the matching
`X-Grimnir-ML-Control-Secret` header. Völva sends it when it has the same
value.

| Method | Path | Query or body | Description |
|--------|------|---------------|-------------|
| PUT | `/api/predictions/current` | The envelope below, without `updated_at` and `stale` | Stores the latest envelope in Postgres. Requires ML control secret when configured. Returns `204`, `401` without the matching secret, `403` without the client header, or `422` when the fields disagree. |
| GET | `/api/predictions/current` | None | Returns the current envelope, or `404` if none has been published. |
| GET | `/api/predictions/stream` | None | SSE stream that emits the envelope each time Völva publishes it, at least every `PUBLISH_INTERVAL_S` seconds, and once more when it goes stale. |

A reader gets:

```json
{
  "timestamp": "2026-12-16T12:00:00Z",
  "model_id": 3,
  "state": "occupied",
  "rooms": {
    "kitchen": {"human_count": 1},
    "office": {"human_count": 0}
  },
  "ttl_seconds": 60,
  "updated_at": "2026-12-16T12:00:00.412Z",
  "stale": false
}
```

| Field | Type | Meaning |
|-------|------|---------|
| `timestamp` | ISO 8601 | When Völva built the envelope, by Völva's clock. |
| `model_id` | integer or `null` | The model that made the prediction. `null` only when the state is `unknown` because no model is active. |
| `state` | `occupied`, `empty`, or `unknown` | See below. |
| `rooms` | object | Room name, 1 to 64 characters, to `{"human_count": n}` with `n` from 0 to 100. At most 256 rooms. |
| `ttl_seconds` | integer, 1 to 3600 | How long the envelope stays current after Freki stores it. |
| `updated_at` | ISO 8601 | When Freki stored it, by the database clock. Not sent by Völva. |
| `stale` | boolean | True once `updated_at` is more than `ttl_seconds` old, by the database clock. Not sent by Völva. |

The three states:

- `occupied`: at least one room has `human_count` above 0.
- `empty`: nobody is home. Every room listed has `human_count` 0. The seeded
  `empty` room is a training label for this state, and Freki refuses it as a
  key in `rooms`.
- `unknown`: Völva can't say, and `rooms` is empty. It has no active model, no
  receiver has voted in the last `VOTE_MAX_AGE_S` seconds, as when the CSI
  stream is down, or no receiver chose a room and at least one wasn't sure
  enough to choose anything. The
  [ML pipeline page](architecture/ml-pipeline.md#inference) has the voting
  rules.

Check `stale` before trusting the rest. A stale envelope is the last thing
Völva said before it stopped publishing, and says nothing about now. Völva
republishes every `PUBLISH_INTERVAL_S` seconds, so a running Völva never lets
it go stale.

A row stored before `state` and `ttl_seconds` existed is read with a
60-second TTL and a state from its counts: `occupied` when a room other than
`empty` has someone in it, `empty` when only the `empty` room does, and
`unknown` otherwise. The `empty` key is dropped from `rooms`.

## Volva Service Endpoints

Volva has no public prediction API. It dials Freki, consumes `/api/csi-stream`,
and writes `/api/predictions/current`. Because Volva is also a FastAPI service,
it exposes generated framework docs at `/openapi.json`, `/docs`, and `/redoc`;
those generated routes describe the service-local health endpoint, not the
Grimnir prediction product API.

| Method | Path | Description |
|--------|------|-------------|
| GET | `/health` | Returns service status, active model id, and model age. Responds `200` with `status: ok` normally, or `503` with `status: degraded` if a background loop (model refresh or inference) has stopped. |
| GET | `/metrics` | Prometheus metrics for active model state and HTTP instrumentation. |

## Runtime Configuration

These variables are part of the HTTP-facing behavior and are useful when
debugging API or stream behavior:

| Service | Variable | Default | Behavior |
|---------|----------|---------|----------|
| Freki | `FRONTEND_DIR` | `/app/frontend` | Directory mounted at `/` when it exists. |
| Freki | `FRAME_ANCESTORS` | empty | Space-separated sites allowed to show Freki in a frame, such as `https://ha.example.com`. Empty means none: responses carry `X-Frame-Options: DENY` and `Content-Security-Policy: frame-ancestors 'none'`. With a list, only the CSP header is sent. Exact origins only: wildcards and bare schemes are refused, and an invalid value stops Freki at startup. |
| Freki | `ALLOWED_HOSTS` | empty | Comma-separated host names Freki answers to, besides IP addresses and `localhost`, which always work. `*.example.com` allows every name under `example.com`, and `*` turns the check off. Any other `Host` gets `400`. Names only: an entry with a port, a scheme, or a wildcard anywhere but the front stops Freki at startup. Compose always adds `freki`; Helm adds the Service's in-cluster names and the ingress hosts. |
| Freki | `ORPHAN_CHECK_INTERVAL_S` | `60` | Poll interval for the training-job orphan reaper. |
| Freki | `ORPHAN_TIMEOUT_S` | `300` | Running-job heartbeat age before the reaper marks it failed. |
| Freki | `MAX_JOB_ATTEMPTS` | `3` | Runs a training job gets before the reaper stops queuing copies of it. Values outside 1 to 100 are clamped, and a value that isn't an integer stops Freki at startup. |
| Freki | `CSI_STREAM_INTERVAL_MS` | `200` | Poll interval for `/api/csi-stream`; values below 50 ms are clamped to 50 ms. |
| Freki | `CSI_STREAM_MAX_BATCH` | `200` | Most CSI rows a stream poll sends; values below 1 are raised to 1. When more arrived since the last poll, the oldest are skipped, so a stream never reads more than one batch behind the database. The default with a 200 ms interval passes 1000 rows a second. |
| Geri | `ACK_INTERVAL_S` | `5` | Minimum seconds between UDP ACKs sent to the same Muninn sender address. |
| Volva | `WINDOW_SIZE` | `50` | CSI rows per receiver window used for live inference. |
| Volva | `MODEL_REFRESH_S` | `30` | Active-model refresh interval. |
| Volva | `PUBLISH_INTERVAL_S` | `15` | Seconds between publishes of an unchanged prediction. A change is published at once. |
| Volva | `PREDICTION_TTL_S` | `60` | The `ttl_seconds` Völva sends. Must be at least twice `PUBLISH_INTERVAL_S` and at most 3600, or Völva won't start. |
| Volva | `VOTE_MAX_AGE_S` | `30` | Seconds a receiver's vote counts. With no fresh vote from any receiver, the state is `unknown`. Keep it well above the time a window takes to fill, `WINDOW_SIZE` rows at the beacon rate: 5 s at 10 Hz. |
| Volva | `MIN_CONFIDENCE` | `0` | Class probability below which a window names no room, from 0 to 1. `0` turns the check off. Ignored, with a warning in the log, for a model that can't report probabilities. |

## Source of Truth

- Freki app and router mounting: `freki/src/freki/main.py`
- Freki routers: `freki/src/freki/routers/`
- Volva app: `volva/src/volva/main.py`
- Nornir client behavior: `nornir/src/nornir/freki_client.py`
- Router tests: `freki/tests/`
