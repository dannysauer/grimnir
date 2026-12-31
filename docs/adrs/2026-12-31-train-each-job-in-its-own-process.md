# ADR: Train each job in its own process, with a time limit

## Record

| Field | Value |
| --- | --- |
| Date | 2026-12-31 |
| Status | Accepted |
| Owner | Danny Sauer |
| Author | Danny Sauer |
| Scope | Where Nornir runs a training job, what stops one early, and how long one may take. Excludes what happens to the job when Nornir itself is told to stop. |
| Related | [#136](https://github.com/dannysauer/grimnir/issues/136), [Bound a model's size at every step](2026-12-30-bound-model-size-end-to-end.md), [Complete a training job with its model upload](2026-12-18-complete-jobs-with-the-model-upload.md) |
| Implementation | `nornir/src/nornir/worker.py`, `nornir/src/nornir/main.py` |

## Business driver

Cancelling a job didn't stop it. Nornir ran the fit in a thread, and nothing
can interrupt a scikit-learn fit from inside its own process. Nornir knew
from the next heartbeat that the job wasn't its own any more, but it had to
wait for the fit to end before it could claim another. A job inside every
size cap can fit for hours.

A job that used too much memory also took the daemon down with it. Nobody was
left to say why, so Freki waited for the heartbeats to go stale and queued the
job again.

## Constraints

- A stop has to work in the middle of a fit. One call to `fit` doesn't return
  to Nornir's code until every tree is built.
- Prometheus scrapes the daemon, so a job's measurements have to get there.
- The training data can take 512 MiB, so two copies of it are expensive.

## Decision

**Y statement:** We will run each training job in a new process and kill that
process when the job shouldn't go on, because killing a process is the only
stop that works at any point in a fit, and it returns all the memory at once.

- The job's process MUST fetch the data, fit, and serialize the model. Nornir
  itself never holds the training data.
- Nornir MUST kill the process as soon as a job heartbeat gets `409`, and MUST
  NOT report that job as failed.
- Nornir MUST kill a job that has run for `TRAINING_TIMEOUT_S`, 7,200 seconds
  by default, and fail it with a message that says so. The time includes
  fetching the data.
- When the process dies by itself, Nornir MUST fail the job, and when the
  signal was `SIGKILL`, the message MUST say that memory is the likely cause.

## Evidence

Checked on 2026-12-31 with Python 3.12 on Linux:

- A process in a tight loop that ignores `SIGTERM` is gone within two seconds
  of Nornir learning that the job is lost.
- Starting the process takes one to two seconds and about 160 MiB. Handing
  back a 128 MiB model adds about 400 MiB for a moment, across both processes.
- The largest job timed so far, 400 trees on 60,000 windows, took about two
  minutes to fit.
- In a Docker container limited to 700 MiB, a job that kept allocating memory
  was killed, and the daemon went on to report the reason.

## Consequences

- A cancelled job stops within one `JOB_HEARTBEAT_S`, 15 seconds by default, as
  long as Freki answers promptly, and Nornir can claim the next one.
- Each job takes a second or two longer, to start Python and import
  scikit-learn, and more memory while it runs. The memory fits within
  Nornir's 4 GiB limit, because the training data is freed before the model is
  handed back.
- A job killed for memory now fails with a message on Docker, and isn't queued
  again. Kubernetes 1.28 and later usually kills the whole container instead,
  so there the job is still queued again, up to `MAX_JOB_ATTEMPTS` runs.
- A killed job leaves no row count or fit time in Nornir's metrics.
- Two hours is a guess at a generous limit. A job that needs longer has to
  wait for someone to raise it.

## Alternatives considered

### Check a flag between trees

Fitting a few trees at a time, with `warm_start`, would let a thread stop
between batches. It needs no second process. But one deep tree on a million
windows can take minutes, evaluation and serialization would need checks of
their own, and running out of memory would still kill the daemon.

### Fit in a second process, but fetch the data in Nornir

Nornir would have to send the data across, so both processes would hold it for
a while. Nothing is gained in return.

### Run each job as a Kubernetes Job

The cluster would then handle limits and stopping. Compose has no equivalent,
and Nornir would need permission to create Jobs.
