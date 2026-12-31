# ADR: Bound a model's size at every step, and give each ML service a memory limit

## Record

| Field | Value |
| --- | --- |
| Date | 2026-12-30 |
| Status | Accepted |
| Owner | Danny Sauer |
| Author | Danny Sauer |
| Scope | How much memory training, storing, and loading one model may take, and what happens to a job whose rows come in more than one layout. Excludes stopping a fit that's already running, and how long a fit may take. |
| Related | [#136](https://github.com/dannysauer/grimnir/issues/136), [Score models on held-out sessions](2026-12-16-score-models-on-held-out-sessions.md), [Defer authentication](2026-11-27-defer-authentication.md) |
| Implementation | `mimir/src/csi_models/model_limits.py`, `nornir/src/nornir/train.py`, `freki/src/freki/routers/models.py`, `volva/src/volva/model_loader.py`, `bifrost/compose.yaml`, `bifrost/helm/grimnir/values.yaml` |

## Business driver

One training job could take down services that have nothing to do with
training. Nornir capped the forest it builds, the window count, and the rows
it buffers, but nothing past that:

- No container had a memory limit, so a large job could use up a shared
  host's memory and take Freki or TimescaleDB with it.
- The window cap ignored how wide a row is. A job inside every cap could still
  hold several GiB of features.
- Freki read an upload of any size into memory.
- Völva loaded whatever model was active. One too big to load would crash it
  on every restart until someone activated another.
- Geri accepts packets from anyone on the network. Enough packets in an
  unusual row layout made that layout the most common, so Nornir dropped the
  real data and trained on the rest.

## Constraints

- Everything may run on one small host.
- A limit has to leave room for the largest job the other checks accept.
  Otherwise the kernel kills a job that did nothing wrong, and nobody gets an
  error message.
- Freki reads a whole upload, to a temporary file, before any route code runs.

## Decision

**Y statement:** We will cap a serialized model at 128 MiB in Nornir, Freki,
and Völva, cap the training data Nornir holds at 512 MiB, and give all three
services memory limits sized from those caps, because a limit is only safe
when the work under it is bounded too.

- Nornir MUST NOT upload, Freki MUST NOT store, and Völva MUST NOT download a
  serialized model over 128 MiB. All three read the number from
  `csi_models.model_limits`.
- Freki MUST refuse, before reading it, an upload that lacks the upload secret
  when one is set, isn't `multipart/form-data`, doesn't declare its length, or
  declares a body over 136 MiB: the model limit plus 8 MiB for up to eight
  other form fields. It checks the model's exact size after reading the body
  and before storing it.
- One Freki process MUST store one upload at a time, and MUST turn an upload
  away after it has waited 15 seconds for its turn.
- Nornir MUST stop reading a job's data once its features and buffered rows
  hold more than 512 MiB, and MUST fit and score with at most eight threads.
- Nornir MUST fail a job when more than a quarter of its windows come in
  layouts other than the most common one, and the message MUST name the
  most common layouts and the receivers that sent most of the rest. At or
  under a quarter, the most common layout still wins. This narrows the layout
  rule in [Score models on held-out sessions](2026-12-16-score-models-on-held-out-sessions.md).
- Compose and Helm MUST limit Freki to 1 GiB, Nornir to 4 GiB, and Völva to
  2 GiB.

## Evidence

Measured on 2026-12-30 with Python 3.12, as each process's peak resident
memory:

| Step | Peak |
| --- | --- |
| Freki stores one 128 MiB upload | 483 MiB |
| Freki stores three 128 MiB uploads at once, without taking turns | 1,125 MiB |
| The same, taking turns | 488 MiB |
| Völva's loading step, one 115 MiB model | 1,062 MiB |
| The same, with another 115 MiB model already loaded | 1,485 MiB |
| Nornir builds and fits on 468 MiB of features, small forest, 4 threads | 1,476 MiB |
| Nornir fits on 1,000,000 windows and 511 MiB of features, small forest, 8 threads | 1,466 MiB |
| The same, 64 threads | 4,507 MiB |

A forest serializes to between a quarter and a third of its size in memory.
Measured forests came to at most 43% of their own worst-case estimate. At that
ratio, a job at Nornir's 512 MiB forest cap makes one of about 220 MiB, which
serializes to 55 to 73 MiB, so 128 MiB leaves room to spare. A forest that did
reach its worst case could serialize to more than 128 MiB, and that job would
fail after fitting.

Each training thread keeps its own arrays, about 60 MiB for a million windows,
so without a thread cap a valid job could pass 4 GiB on a machine with many
cores.

Nornir's 4 GiB is an estimate. A 512 MiB forest and about 500 MiB of
bookkeeping for a million windows on top of the 8-thread figure come to about
2.5 GiB, and the rest is margin. No job at every cap at once has been run, and
no container has been driven to its limit.

## Consequences

- A job that needs too much memory fails with a message that says what to
  change. The container limit is the backstop for anything the checks miss.
- A job fails once receivers on other bandwidths produce more than a quarter
  of its windows. Before, Nornir dropped the minority and only counted it in
  the metrics. A period labeled with that much of a mix can't be used, because
  a job can't leave a receiver out.
- The layout check catches a wrong setting or a clumsy flood, but it also
  gives a flood a cheaper way to block training. One that sends more than a
  third as many windows as the real receivers, in another layout, makes the
  job fail. One that sends at least three times as many still wins. Spoofed
  packets in the real layout pass at any volume, and so do scattered odd
  packets under a real receiver's name, which break up its windows instead of
  forming their own. Only authenticating receivers fixes any of this.
- A model over 128 MiB that's already stored no longer loads. Völva keeps the
  model it has, or none after a restart, and logs why.
- An upload sent with chunked encoding gets `411`.
- An upload that can't get its turn in time gets `503`. Nornir doesn't retry
  it, so that job fails.
- Freki's limit covers one upload and an ordinary download or two. Many
  downloads of a large model at once can still exceed it, and so can one very
  large JSON body on another endpoint
  ([#108](https://github.com/dannysauer/grimnir/issues/108)). Freki restarts.
- Uploads waiting for a turn sit in temporary files. When no upload secret is
  set, anyone on the network can fill that space with uploads of a legal size.
  The Helm chart caps it at 1 GiB, and going over evicts the pod. Compose has
  no cap.
- The size cap fits models that Nornir makes. A crafted file can be small and
  still load as something huge, and a model is a pickle, so whoever can upload
  and activate one can already run code in Völva. The upload secret is the
  guard there ([record](2026-04-18-shared-secrets-for-ml-writes.md)).
- With the Vertical Pod Autoscaler on, it now sets memory and CPU requests but
  not limits. It judges by recent use, which says nothing about the next
  training job.
- Neither time nor a cancelled job is dealt with. A fit still runs to its end.
  [#136](https://github.com/dannysauer/grimnir/issues/136) stays open for
  both.

## Alternatives considered

### Set container limits only

The least work, and it does protect the host. But a job over the limit would
be killed with no message, and Freki would queue it again to be killed again.

### Make the caps environment variables

A bigger host could raise them. Then three services and three container limits
would have to be changed together, and getting one wrong brings back the
failures above. Nothing measured so far comes near the caps, so one shared
constant is simpler.

### Stream models through Freki in pieces

Freki would hold only a small piece at a time. PostgreSQL large objects would
allow it, at the cost of a migration and separate cleanup of deleted models.
Worth it if models ever outgrow 128 MiB.

## Corrections

- 2026-12-31: a cancelled job now stops, and a job has a time limit. Training
  also runs in a separate process, so on Docker a job over the memory limit
  fails with a message instead of taking Nornir down. See
  [Train each job in its own process](2026-12-31-train-each-job-in-its-own-process.md).
  The decision is unchanged.
