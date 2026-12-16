# ADR: Score models on held-out sessions, and upload one fitted on everything

## Record

| Field | Value |
| --- | --- |
| Date | 2026-12-16 |
| Status | Accepted |
| Owner | Danny Sauer |
| Author | Danny Sauer |
| Scope | How Nornir checks a job's data, scores a model, and chooses what to upload. Excludes the feature extractor and the label model. |
| Related | [#111](https://github.com/dannysauer/grimnir/issues/111), [#61](https://github.com/dannysauer/grimnir/issues/61), [sensing roadmap](../design/2026-11-15-sensing-roadmap.md) step 3 |
| Implementation | `nornir/src/nornir/train.py`, `mimir/src/csi_models/training_spec.py`, `mimir/src/csi_models/features.py` (`row_layout`), `volva/src/volva/predict.py` |

## Business driver

Picking a model to activate means comparing two models' metrics, and the
metrics couldn't support that. Nornir held out a random 20% of windows.
Adjacent windows from the same few minutes are nearly identical, so a
held-out window almost always had a twin in training, and accuracy came out
near perfect whatever the model would do tomorrow. Only accuracy and macro F1
were stored, with nothing per room, and the uploaded model was the one that
had never seen the held-out 20%.

Bad data failed late or not at all. One row of a different width failed the
whole job, a room with no data was silently dropped, and a misspelled setting
in the job spec was ignored. The spec had no limits either, so one request
could ask for a forest that took hours to fit and more memory than the host
had.

## Constraints

- Labels are time ranges with a room name. Nothing records a labeling
  session, so sessions have to be found in the rows.
- Most rooms will have few sessions while the proof of concept collects data.
- Nornir streams rows and never holds the whole dataset as rows.

## Decision

**Y statement:** We will hold out whole sessions per room to score a model,
store per-room and per-receiver results and a confusion matrix with it, and
upload a model fitted on every window, because only data the model hasn't
seen in any form says how it will do on a new day.

- A session MUST end where the label changes or the rows stop for more than
  60 seconds, and no window MAY span two sessions. A window also MUST NOT
  span a gap of more than 60 seconds in its own receiver's rows.
- Nornir MUST hold out whole sessions, never single windows, and MUST keep at
  least one session of each room in training. It aims for a fifth of each
  room's windows and MUST NOT hold out a session that would take the room far
  past that while a smaller one would do, so one long session can't leave
  the model little to learn the room from. When any room has only one
  session, it MUST skip the evaluation and record why, rather than report a
  number from leaked data.
- Every room in the job MUST have at least `min_windows_per_room` windows, or
  the job fails before fitting with the room names and counts.
- A row that can't join a window MUST be dropped, not fail the job, and every
  row fetched MUST be either used or counted under a reason. When windows
  come in more than one layout, the most common one wins.
- Völva MUST judge rows by the same layout rule, drop and count the ones it
  can't use, and drop rows of a layout other than the one the model recorded.
- Freki MUST reject a job spec with an unknown key, at any level, or a
  setting outside its bounds, when the job is created. Nornir MUST refuse,
  before fitting, a forest whose worst-case size is over 4 GiB.

## Consequences

- Accuracy drops, probably by a lot. The new number is the one to believe.
- A model trained on one session per room uploads with `accuracy: null` and
  the reason. Labeling each room twice, on different occasions, is the fix.
- Training fits two forests, the evaluation model and the uploaded one, so a
  job takes about twice as long.
- The reported metrics describe a sibling model, fitted on less data than
  the uploaded one. That's the usual trade, and the uploaded model should do
  no worse.
- A job created before this change, with a spec key that's no longer
  allowed, a single room, a setting now out of bounds such as
  `max_depth: null`, or a time without a zone, fails when Nornir claims it.
  The error names the field.
- A model uploaded by hand before this change, with an unknown
  `feature_config` key, no longer loads in Völva, which then runs with no
  model. Freki now stores the parsed config, so a new upload can't do this.
  Models Nornir uploaded are unaffected.
- A model trained before this change records no layout, so Völva can't drop
  rows of the wrong layout for it. Those rows fail at prediction, as before,
  and count as extract errors.
- Session detection is a heuristic. Two labels for the same room back to back
  with no gap count as one session. So do two stretches of a room with a
  short stretch of a room outside the job between them, because Freki sends
  only the job's rooms, and a window can span that stretch.
- One receiver that changes layout often, or sends rows of many shapes, loses
  its partial windows each time. Nornir buffers at most one window per
  receiver, so it can't be made to hold more.
- The 4 GiB check bounds the fitted forest, not everything. Nornir has no
  memory limit in Compose or Helm, and a cancelled job's fit still runs to
  the end.

## Alternatives considered

### Hold out whole days

Closer to "how will this do tomorrow", and simple. With a handful of labeling
days, though, a day-level split leaves most rooms with nothing to hold out,
so the evaluation would almost always be skipped.

### Cross-validate over sessions

Steadier numbers from the same data. It costs one fit per fold, and with two
or three sessions per room the folds are no steadier than one split. Worth
revisiting once rooms have more sessions.

### Upload the model fitted on the training split

Its metrics would describe exactly the uploaded model, but it would never
learn from the held-out sessions, which with this little data is a real loss.
