# Monorepo Guide

Grimnir is a heterogeneous monorepo. It contains firmware, Python packages,
database migrations, a static dashboard, container definitions, and deployment
assets. Work from the repository root unless a command explicitly says to
change directories.

For what the system does and why it's built this way, start with the
[architecture overview](architecture/overview.md). This page covers the
repository itself: where things live and how to build and test them.

## Runtime Flow

The following diagram shows how the main components exchange CSI samples,
training jobs, model artifacts, and current predictions:

```mermaid
flowchart LR
    huginn["Huginn transmitter firmware"]
    muninn["Muninn receiver firmware"]
    geri["Geri UDP aggregator"]
    db["PostgreSQL + TimescaleDB"]
    freki["Freki API and dashboard server"]
    dashboard["Hlidskjalf dashboard"]
    nornir["Nornir training daemon"]
    volva["Volva inference service"]
    consumers["Consumers such as Home Assistant"]

    huginn -->|"802.11 beacon frames"| muninn
    muninn -->|"CSI UDP packets"| geri
    geri -->|"CSI rows and receiver heartbeats"| db
    db --> freki
    freki --> dashboard
    freki -->|"training jobs and labeled CSI"| nornir
    nornir -->|"model artifact and job status"| freki
    freki -->|"live CSI stream and active model"| volva
    volva -->|"current prediction"| freki
    freki --> consumers
```

In text form, Huginn creates radio frames, Muninn converts received CSI into UDP
packets, Geri writes samples to TimescaleDB, Freki exposes the dashboard/API and
coordinates model training, Nornir trains models, and Volva publishes live room
predictions back through Freki.

## Component Map

| Component | Path | Runtime role | Build or test entry point |
|-----------|------|--------------|---------------------------|
| Huginn | `firmware/huginn/` | ESP32-S3 transmitter firmware. Sends frames for CSI capture. | `idf.py build` or `pio run` from `firmware/huginn/`. |
| Muninn | `firmware/muninn/` | ESP32-S3 receiver firmware. Sends CSI UDP packets to Geri. | `idf.py build` or `pio run` from `firmware/muninn/`. |
| Geri | `geri/` | UDP receiver and TimescaleDB writer. | `pytest geri/tests` from the repo root. |
| Freki | `freki/` | FastAPI backend, dashboard server, REST API, SSE streams, and metrics. | `pytest freki/tests` from the repo root. |
| Nornir | `nornir/` | Training daemon for queued model jobs. | Package entry point: `nornir`. |
| Volva | `volva/` | Live inference service. | Package entry point: `volva`. |
| Hlidskjalf | `hlidskjalf/` | Static dashboard served by Freki. | Open through Freki; no separate build step. |
| Mimir | `mimir/` | Shared database and feature package named `csi-models`. | Installed by service Dockerfiles before the service package. |
| Bifrost | `bifrost/` | Compose, Helm, and Ansible deployment assets. | `docker compose`, `helm lint`, `helm template`, or `ansible-playbook`. |

## Shared Package Boundaries

`mimir/` builds the `csi-models` Python package. The service packages import it
for shared database models and first-boot migrations. Nornir, Volva, and Freki
also use the `[features]` extra for ML feature extraction.

The service Dockerfiles copy and install `mimir/` before installing their own
package:

```dockerfile
COPY mimir/ /mimir
RUN pip install --no-cache-dir /mimir
```

For Nornir and Volva, the install includes the feature extra:

```dockerfile
RUN pip install --no-cache-dir "/mimir[features]"
```

Because of this dependency, Docker build context must be the repository root,
not the individual service directory.

## Command Matrix

| Task | Working directory | Command | Expected result |
|------|-------------------|---------|-----------------|
| Install pinned tools | Repository root | `asdf install` | Python, Node.js, Helm, and pre-commit versions from `.tool-versions` are installed. |
| Run all configured pre-commit hooks | Repository root | `pre-commit run --all-files` | Ruff, formatting, shell, GitHub Actions, YAML/JSON, and hygiene checks pass. |
| Run Geri tests | Repository root | `pytest geri/tests` | Parser and aggregator tests pass. |
| Run Freki tests | Repository root | `pytest freki/tests` | API router and auth tests pass; database tests skip. |
| Start a test database | Any | `docker run -d --name grimnir-tsdb -e POSTGRES_PASSWORD=test -p 55432:5432 timescale/timescaledb:2.32.1-pg17` | TimescaleDB listens on port 55432. |
| Run the database tests | Repository root | `PGPASSWORD=test GRIMNIR_TEST_DATABASE_URL=postgresql+asyncpg://postgres@127.0.0.1:55432/postgres pytest mimir/tests freki/tests` | Migration, model registry, and job-queue tests run against TimescaleDB instead of skipping. Each test database is created and dropped automatically. |
| Run Nornir tests | Repository root | `pytest nornir/tests` | Trainer tests pass. |
| Run Völva tests | Repository root | `pytest volva/tests` | Inference tests pass. |
| Run the repository script tests | Repository root | `pytest scripts/tests` | Tests for `scripts/check_action_pins.py`, the action pin check, pass. |
| Validate Compose configuration | Repository root | `DATABASE_URL='postgresql+asyncpg://csi_user@db.example.com:5432/csi' docker compose -f bifrost/compose.yaml config` | Compose renders the full four-service stack. |
| Lint Helm chart | Repository root | `helm lint bifrost/helm/grimnir --set database.url='postgresql+asyncpg://csi_user@db.example.com:5432/csi'` | Chart lint passes. |
| Render Helm chart | Repository root | `helm template grimnir bifrost/helm/grimnir --set database.url='postgresql+asyncpg://csi_user@db.example.com:5432/csi'` | Kubernetes manifests render. |
| Validate Helm values schema | Repository root | `helm lint bifrost/helm/grimnir --set database.url='postgresql+asyncpg://csi_user@db.example.com:5432/csi'` | `values.schema.json` accepts the supplied values and rejects invalid shapes. |
| Build Huginn firmware | `firmware/huginn/` | `idf.py set-target esp32s3 && idf.py build` | ESP-IDF produces firmware build output. |
| Build Muninn firmware | `firmware/muninn/` | `idf.py set-target esp32s3 && idf.py build` | ESP-IDF produces firmware build output. |
| Build firmware with PlatformIO | `firmware/huginn/` or `firmware/muninn/` | `pio run` | PlatformIO builds using `framework = espidf`. |

## Technology Stack

| Layer | Technology | Notes |
|-------|-----------|-------|
| Firmware | C, ESP-IDF v5.1+ | ESP32-S3 target, built locally. |
| Transport | Binary UDP packets | See the [UDP wire protocol](udp-wire-protocol.md). |
| Services | Python 3.12, asyncio | SQLAlchemy 2.0 async with asyncpg. |
| API | FastAPI, uvicorn | REST and server-sent events. |
| Database | PostgreSQL 13+ with TimescaleDB 2.11+ | External to every shipped deployment. CI tests PostgreSQL 17 with TimescaleDB 2.32.1; older versions might work, but aren't tested. |
| Schema | Numbered SQL migrations in `csi-models` | Applied at service startup. |
| ML | scikit-learn, numpy, joblib | Versions are pinned in `nornir/pyproject.toml` and `volva/pyproject.toml`. |
| Frontend | Vanilla JavaScript, Chart.js 4 | Two static HTML files, no build step. Chart.js and its date adapter are vendored in `hlidskjalf/vendor/`. |
| Observability | structlog, prometheus-client | See the [metrics reference](metrics-reference.md). |
| Deployment | Docker Compose, Helm, Ansible | Under `bifrost/`. |

## Development Notes

- The root `pyproject.toml` configures Ruff and pytest for the whole repo. It
  is not an installable package.
- Each Python service has its own `pyproject.toml` and console entry point.
- `docs/style-guides/google/` is vendored external content. Do not edit it as
  project documentation unless updating the subtree intentionally.
- The migrations that ship are the SQL files under `mimir/src/csi_models/sql/`.
  The `.sql` files directly under `mimir/` are an older reference copy and are
  missing two migrations.

## Documentation Ownership

When changing a component, update the docs that describe its public behavior:

| Change type | Docs to check |
|-------------|---------------|
| Freki route, request body, response body, auth, or SSE behavior | `docs/api-reference.md` and tests. |
| Muninn packet layout or parser behavior | `docs/udp-wire-protocol.md`, `docs/firmware-build-and-flash.md`, `geri/src/geri/parser.py`, and parser tests. |
| Compose, Helm, Ansible, environment variables, ports, or image names | `docs/deployment.md`, `README.md`, `.env.example`, `bifrost/helm/grimnir/README.md`, `bifrost/helm/grimnir/values.yaml`, and `bifrost/helm/grimnir/values.schema.json`. |
| Firmware setup or flash workflow | `docs/firmware-build-and-flash.md`, `firmware/config.h`, and `firmware/config.local.h.example`. |
| Component names, paths, or package boundaries | `README.md`, `GRIMNIR.md`, `docs/monorepo.md`, and `docs/architecture/overview.md`. |
| Tables, migrations, retention, or label handling | `docs/architecture/data-model.md`. |
| Features, training, or inference behavior | `docs/architecture/ml-pipeline.md`. |
| Metric names or labels | `docs/metrics-reference.md`. |
| A requirement, or a test that verifies one | `docs/architecture/quality-attributes.md`. |
| A durable decision | A new record in `docs/adrs/`, listed in `docs/adrs/README.md`. |
