# Factory events v1

This local proposal lets independent readers reconstruct one synthetic run.
The [starter replay](../../examples/replay/events.jsonl) keeps its original format.

## Run offline

From the repository root with Python 3.9+ and the standard library, run

```sh
python3 -m unittest discover -s examples/replay
python3 -m unittest discover -s contracts/events
python3 contracts/events/events.py contracts/events/fixtures/valid/redelivery.jsonl
python3 contracts/events/events.py --migrate examples/replay/events.jsonl
```

The validator buffers the input. Success exits 0 and writes a deduplicated v1
JSONL stream in source order to stdout. Invalid input exits 1 with a diagnostic
on stderr and empty stdout. Diagnostics use original input line numbers.

## Record format

Send one UTF-8 JSON object per line. Reject empty streams, blank lines, repeated
keys and nulls. All fields below are required unless marked otherwise. Integers
are JSON integer literals in the range 0 through 9007199254740991 inclusive.
Booleans, fractions and exponent notation do not qualify.

| Field | Meaning |
| --- | --- |
| `version` | Integer `1` on every event. |
| `id` | ID of one observation. Preserve on redelivery. Each new observation gets a fresh ID even when the same check or review runs again. |
| `seq` | Positive integer assigned by the producer before delivery. Unique across events in the run. Gaps are allowed. |
| `issue` | ID of one unit of delivery. Keep across retries, revisions and replacement pull requests. |
| `attempt` | ID of one execution for one issue. A retry gets a fresh ID. |
| `revision` | ID of an immutable snapshot within an attempt. Omit for `started`, require for every other kind. |
| `kind` | One of `started`, `passed`, `review`, `landed`. |
| `event_ms` | Integer milliseconds from run start to occurrence. Use for elapsed time. Nondecreasing per issue in source order. |
| `ingest_ms` | Optional integer milliseconds from the same origin to first capture, at least `event_ms`. Preserve on redelivery. Omit if unknown. |

IDs are opaque case-sensitive strings matching `[A-Za-z0-9._:-]+` in full.
Each ID category has its own namespace spanning one run. Keep runs separate.
Allocate a new revision ID when the snapshot changes or work moves to a new
attempt, even if the underlying code is identical. Reuse it for every
observation about that snapshot in the same attempt.

Optional extension names match `x_[A-Za-z0-9_]+` and carry Unicode strings,
for example `"x_source":"simulation"`. Preserve them for forwarding and
comparison. Readers can ignore them for state changes. Reject unrecognized
fields outside this namespace, unknown kinds and unsupported versions.
Changing required fields, units, kinds or semantics requires a new version.

## Reconstruct a history

1. Validate each record. Collapse deliveries with the same `id` only when
   every decoded field agrees, including optional data. Key order and JSON
   whitespace are immaterial. Any conflicting ID or reused `seq` invalidates
   the stream.
2. Sort the unique events by increasing `seq` before checking history.
   This resolves ties in event time. Neither arrival order nor first capture
   time determines which attempt was active.
3. A `started` opens an attempt. Another `started` on the same issue
   supersedes it immediately. Keep prior evidence on the old attempt.
   All other events must reference the issue's then-active attempt.
4. A `passed` records passing check evidence. A `review` counts one review
   round on the named revision. Neither implies approval. Only `landed`
   records an observed landing and ends the issue. No later event is valid
   for that issue in v1. A stream can end with work still open.

The contract records observations. It sets no review threshold or permission
to merge. An explicit landing can be observed even if check evidence is absent.

## Fixture expectations

| Stream under `fixtures/` | Result |
| --- | --- |
| [valid/retry](fixtures/valid/retry.jsonl) | One issue, two attempts. The first has a review and the second lands. |
| [valid/redelivery](fixtures/valid/redelivery.jsonl) | Same five events after sorting and dropping two repeat deliveries. |
| [invalid/duplicate](fixtures/invalid/duplicate.jsonl) | Same event ID claims a different revision. |
| [invalid/retry](fixtures/invalid/retry.jsonl) | A second start reuses an attempt ID. |
| [invalid/reordered](fixtures/invalid/reordered.jsonl) | In source order the landing belongs to a superseded attempt. |
| [invalid/revision](fixtures/invalid/revision.jsonl) | Two attempts claim the same revision ID. |
| [invalid/sequence](fixtures/invalid/sequence.jsonl) | Two distinct observations claim the same position. |

## Migrate the starter

Use `--migrate` on the complete ordered starter file. The adapter accepts
the four original fields with v1-compatible IDs and kinds. It drops identical
redeliveries, rejects conflicting IDs and requires nondecreasing nonnegative
integer minutes for first occurrences. Conversion must fit the v1 integer range.

Keep `id`, `issue` and `kind`. Number unique events from 1 in file order,
preserving ties. Multiply `minute` by 60000. The starter has one attempt
per issue and no revision or ingestion observations. Assign synthetic
`<issue>:1` and `<issue>:r1` IDs and omit `ingest_ms`.

For example, the third starter record

```json
{"id":"c","minute":3,"issue":"A","kind":"passed"}
```

becomes

```json
{"version":1,"id":"c","issue":"A","attempt":"A:1","kind":"passed","seq":3,"event_ms":180000,"revision":"A:r1"}
```

The compatibility test projects all ten records back to the starter fields
and checks both review limits. A lands after six minutes. B's five reviews
leave it awaiting adjudication at limit 5 and in review at limit 6.
