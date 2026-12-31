# Grimnir quality attributes

> **Summary:** The requirements Grimnir has to keep, each with a stable ID
> that tests and checks cite. Most are still unverified. The packet parser,
> the migration runner, the model registry, the training-job queue, training,
> the feature extractor, and the current prediction have tests, some of them
> against a real TimescaleDB; nothing yet tests firmware.

Requirements use the keywords in [BCP 14](https://www.rfc-editor.org/info/bcp14):
MUST, MUST NOT, SHOULD, SHOULD NOT, and MAY, which carry that meaning only in
capitals. IDs never change and are never reused; a retired requirement keeps
its ID with a note saying why it was retired.

A test that verifies a requirement names its ID in a comment. `unverified`
means no test or check names the ID yet. It doesn't mean the behavior is
broken.

Tests under `freki/tests/integration/` and `mimir/tests/` run against a real
TimescaleDB when `GRIMNIR_TEST_DATABASE_URL` is set, as it is in CI. Freki's
other tests replay canned database results and never execute SQL, so a row
they touch, such as room renames, stays unverified until a database test
covers it ([#117](https://github.com/dannysauer/grimnir/issues/117)).

No requirement states an accuracy or latency target yet. Those belong here
once the [sensing roadmap](../design/2026-11-15-sensing-roadmap.md) settles
what to measure.

## Ingestion

| ID | Requirement | Verified by |
| --- | --- | --- |
| GRM-001 | Geri MUST accept Muninn packet versions 1 and 2. | `geri/tests/test_parser.py` |
| GRM-002 | Geri MUST reject a datagram with a wrong magic number, an unknown version, a short header, or a short payload. | `geri/tests/test_parser.py` |
| GRM-003 | Geri MUST register a receiver on its first valid packet, with no manual setup. | unverified |
| GRM-004 | Geri MUST NOT send ACKs to one sender address more often than `ACK_INTERVAL_S`. | `geri/tests/test_main.py` |
| GRM-005 | Muninn MUST discard CSI from any transmitter other than the configured `HUGINN_MAC`. | unverified |
| GRM-006 | Muninn MUST start recovery without a person when CSI is flowing and no ACK has arrived within `RECEIVER_WATCHDOG_ACK_TIMEOUT_S`. | unverified |

## Data integrity

| ID | Requirement | Verified by |
| --- | --- | --- |
| GRM-052 | Freki MUST answer a request that holds a value it can't store with a `4xx`, in a JSON body with a `code`. | `freki/tests/integration/test_bad_input_db.py` |
| GRM-010 | Applying migrations to a database that's already current MUST change nothing. | `mimir/tests/test_migrate.py` |
| GRM-011 | A service MUST refuse to start when an applied migration's recorded checksum differs from the bundled file. | `mimir/tests/test_migrate.py` |
| GRM-012 | Labeled CSI in `training_samples` MUST NOT be removed by a retention policy. | unverified |
| GRM-013 | A room rename MUST update `labels`, `csi_samples`, and `training_samples` in one transaction, or change none of them. | unverified |
| GRM-046 | Creating, deleting, or changing the room of a label MUST NOT delete a `training_samples` row that a label still covers. When the relabel completes, every sample in the label's range MUST carry the room of the covering label with the latest `time_start`, then the latest `created_at`, then the highest `id`. | `freki/tests/integration/test_labels_db.py` |
| GRM-014 | Freki MUST allow at most one active model. | `freki/tests/integration/test_models_db.py` |

## Training and inference

| ID | Requirement | Verified by |
| --- | --- | --- |
| GRM-020 | Freki MUST hand a queued training job to at most one daemon. | `freki/tests/integration/test_training_jobs_db.py` |
| GRM-021 | Freki MUST fail a running job whose heartbeat is older than `ORPHAN_TIMEOUT_S`. | `freki/tests/integration/test_orphan_reaper_db.py` |
| GRM-045 | Nornir MUST keep running while Freki is unreachable, and MUST NOT upload a model for a job whose heartbeat got `409`. | `nornir/tests/test_daemon.py`, `nornir/tests/test_freki_client.py` |
| GRM-048 | Freki MUST NOT queue a retry of a stalled training job whose `attempt` is `MAX_JOB_ATTEMPTS` or higher. | `freki/tests/integration/test_orphan_reaper_db.py` |
| GRM-022 | Nornir and Völva MUST compute features with `csi_models.features.extract_features`. | unverified |
| GRM-023 | Völva MUST refuse a model whose `feature_config.version` differs from its own `FEATURE_VERSION`. | unverified |
| GRM-024 | Völva MUST keep serving the loaded model when a model refresh fails. | `volva/tests/test_model_loader.py` |
| GRM-025 | Every Freki replica MUST return the same current prediction. | unverified |
| GRM-026 | A current prediction MUST read as stale once it is older than its `ttl_seconds`, and Völva MUST republish an unchanged prediction before then. | `freki/tests/test_predictions.py`, `freki/tests/integration/test_predictions_db.py`, `volva/tests/test_predict.py`, `volva/tests/test_main_config.py` |
| GRM-027 | Völva MUST report an empty house as state `empty` with every room at zero, only when every receiver with fresh votes agrees, and MUST NOT report `empty` as a room. | `volva/tests/test_predict.py` |
| GRM-028 | Völva MUST publish state `unknown`, with no rooms, when it has no active model or no receiver has voted within `VOTE_MAX_AGE_S`. | `volva/tests/test_predict.py` |
| GRM-029 | `extract_features` MUST return, for each configured statistic in order, that statistic of each value across the window, amplitude before phase. | `mimir/tests/test_features.py` |
| GRM-043 | Nornir MUST count every row it fetches for a job as used in a window or dropped under a reason, and MUST NOT let a window span a session change, its receiver's own gap of more than 60 seconds, or a change in row layout. | `nornir/tests/test_train.py` |
| GRM-044 | Nornir MUST score a model only on whole sessions it didn't train on, keeping at least one session of each room in training, and MUST skip the score when a room has only one session. | `nornir/tests/test_train.py` |
| GRM-049 | Nornir MUST NOT upload, Freki MUST NOT store, and Völva MUST NOT download a serialized model over 128 MiB. | `nornir/tests/test_train.py`, `freki/tests/test_model_upload_route.py`, `freki/tests/integration/test_models_db.py`, `volva/tests/test_model_loader.py` |
| GRM-050 | Nornir MUST fail a job when more than a quarter of its windows aren't in the most common row layout. | `nornir/tests/test_train.py` |

## Security

| ID | Requirement | Verified by |
| --- | --- | --- |
| GRM-030 | When `MODEL_UPLOAD_SHARED_SECRET` is set, Freki MUST reject a model upload that lacks the matching `X-Grimnir-Model-Upload-Secret` header. | `freki/tests/test_ml_auth.py`, `freki/tests/test_model_upload_route.py` |
| GRM-031 | When `ML_CONTROL_SHARED_SECRET` is set, Freki MUST reject any of these calls that lacks the matching `X-Grimnir-ML-Control-Secret` header: a daemon heartbeat; a job claim, heartbeat, complete, or fail; a model upload for a training job; or a prediction publish. | `freki/tests/test_ml_auth.py` checks the header comparison; `freki/tests/integration/test_predictions_db.py` checks the prediction publish; `freki/tests/integration/test_model_upload_db.py` checks a training job's model upload; no test checks the daemon heartbeat or training-job routes |
| GRM-032 | Freki MUST reject a job heartbeat, complete, or fail call that doesn't carry the claiming daemon's id and claim token. | `freki/tests/integration/test_training_jobs_db.py` |
| GRM-047 | Freki MUST store a model for a training job only while that job is running under the uploading daemon's id and claim token, and MUST mark the job complete in the same transaction. | `freki/tests/integration/test_model_upload_db.py` |
| GRM-033 | Nornir and Völva MUST NOT connect to PostgreSQL. | unverified |
| GRM-034 | The repository MUST NOT contain Wi-Fi credentials, database passwords, or shared secrets. | `detect-secrets` hook in `.pre-commit-config.yaml` |
| GRM-035 | Freki MUST reject an `/api/` request other than GET, HEAD, or OPTIONS that has no `X-Grimnir-Client` header, or a blank one. | `freki/tests/test_client_guard.py` |
| GRM-036 | Unless `FRAME_ANCESTORS` names sites allowed to frame it, every Freki response other than an unhandled-exception 500 MUST tell browsers not to show it in a frame. | `freki/tests/test_frame_guard.py`, `freki/tests/test_app_guard.py` |
| GRM-037 | Unless `ALLOWED_HOSTS` contains `*`, Freki MUST answer with 400 a request whose `Host` is not an IP address, `localhost`, or a name `ALLOWED_HOSTS` allows. | `freki/tests/test_host_guard.py` |
| GRM-053 | Freki MUST refuse a request body over 64 KiB, other than a model upload, without reading the rest of it, and one Freki process MUST refuse a stream on an endpoint that already has 32 open. | `freki/tests/test_errors.py` |
| GRM-054 | A client that leaves a Freki event stream MUST NOT leave a database connection open outside the pool. | `freki/tests/integration/test_stream_disconnect_db.py` |

## Operability

| ID | Requirement | Verified by |
| --- | --- | --- |
| GRM-040 | Every Python service MUST write its logs as one JSON object per line. | unverified |
| GRM-041 | Every Python service MUST expose Prometheus metrics. | unverified |
| GRM-042 | Völva's `/health` MUST return `503` when its model-refresh loop or inference loop has stopped. | unverified |
