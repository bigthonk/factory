# Count attempts across active slots and pending resumes

Before sizing the backlog, reconcile one authorized worker pool at a time.
The command reads a single JSON snapshot on stdin and writes an advisory
report to stdout. It never reads a worktree or database, contacts a service,
signals a worker or changes a lease. Keep all holds in place.

## Offline replay

From a trusted Factory root on local POSIX with Python 3.9+ run

```sh
(
  set -eu
  export HOME="$(mktemp -d)" PYTHONNOUSERSITE=1 PYTHONDONTWRITEBYTECODE=1
  trap 'rmdir "$HOME"' EXIT
  python3 -m unittest discover -s examples/replay
  python3 -m unittest discover -s operations/slot_reconciliation -v
  for minute in 20 21; do
    python3 -m operations.slot_reconciliation.example "$minute" |
      python3 -m operations.slot_reconciliation --minute "$minute"
  done
)
```

The [example](example.py) runs the existing [batch observer](../worker_progress/batch.md)
against disposable synthetic Git metadata and owner exports. The tests also
read a temporary [Leases](../../workers/) attempt.

| Minute | Worker lines | Resume rows | Running | Queued only | Active with pending resume | Ambiguous | Unique attempts |
| --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| 20 | 2 | 4 | 1 | 2 | 1 | 0 | 4 |
| 21 | 4 | 4 | 2 | 1 | 1 | 1 | 5 |

Widgets and Parts both use issue 7 and attempt a. Only Widgets has a worker.
Widgets 8 appears twice in the queue and once in the roster. At minute 21,
Widgets 9 has a worker under generation 2 while its resume still names
generation 1. Its old wait cannot transfer. Widgets 10 has just started.
The oldest supported waits for queued-only and overlapping work respectively
are 16 and 8 minutes, then 17 and 9. Replace the previous result on every read.

## Prepare one private snapshot

Use a single trusted producer and one reader authorized for the entire
pool. Keep exports, line mappings and reports in private storage outside
the checkout. Use an owner-only pipe or files with mode 0600 under trusted
parents. Never gather more permissions to fill a gap. Omit paths, process
details, task text and logs. No shared format changes are needed.

Run the [batch command](../worker_progress/batch.md) with the authorized
roster and an independent current whole Unix minute. Have the producer
assemble the following local envelope. Inspect a complete sample with
`python3 -B -m operations.slot_reconciliation.example 20`.

- All three sources have `observed`, `complete` and `rows`. Use one clock.
  Set `complete` true only if the producer verified a coherent inventory
  covering the whole pool, including any changes during collection. Preserve
  source times. Use false for partial rows, null for an unavailable source
  or time, and a complete empty list only for verified absence.
- Every row has the same four identity fields, for example
  `{"repository":"example/widgets","issue":"7","attempt_id":"a","generation":1}`.
  Use canonical repository and issue strings, an opaque attempt ID as in
  [worker progress](../worker_progress/README.md) and the nonnegative
  [owner generation](../worker_progress/observe.md) from the relevant
  handoff. Use null for an unknown generation. Never backfill an old resume
  from the current lease. If the other identifiers are unavailable, report
  partial coverage and omit the unidentifiable row.
- `progress.rows` binds each authorized roster line to that identity in the
  **original** order. Include every running worker and every unresolved
  worker observation. Attest absence only after independently accounting
  for workers outside the roster. Put unmodified batch stdout (a JSON
  object) in `progress.batch`, with the batch evaluation minute in
  `observed`. Use null for the batch on a verified empty roster or if batch
  output is missing. Missing reports for listed workers create a gap.
- `leases.rows` covers outstanding holds, including those waiting to resume.
  Add `state` and `expires` from the matching attempt export, as in
  [restart reconciliation](../restart_reconciliation/). The lease table
  lacks repository and generation. Bind them independently. Include
  unresolved inactive records, exclude unrelated history.
- `resumes.rows` covers the dispatcher's pending resume requests before
  [quota checks](../../scheduling/resume_gate/). Add the original queue
  entry minute in `queued_at`, or null if unknown. Preserve repeated rows.

Pipe the resulting object to
`python3 -B -m operations.slot_reconciliation --minute "$NOW"`
with the same independent current minute. Reports exit 0 even with gaps.
Invalid structure, duplicate JSON keys, repeated or out-of-range batch
line numbers and input over 64 KiB exit 2 without a report.

## Interpret the counts

The four groups partition `observed_attempts` by repository, issue and
attempt. A restart changes the generation guard. A retry with a fresh
attempt ID counts separately. Check each member using its one-based row
numbers in the three private inputs. No identifiers are printed.

- `running` has a current live worker, an active unexpired matching lease
  and no pending resume. `active_with_pending_resume` has both signals.
  Add those two counts for confirmed active attempts.
- `queued_only` has a matching active hold and a pending request with
  verified absence from the worker roster. Only this group represents
  confirmed additional waiting attempts.
- `ambiguous` keeps conflicting or missing ownership visible. Check
  `gaps` for uncertain generations, competing owners, leases expiring
  at or before the current minute, missing telemetry or unmatched holds.
  A quiet stage or missing artifact history can coexist with a live worker.
  Neither silence nor expiry proves exit or available capacity.

`oldest_wait_minutes` uses the earliest valid pending request in that group.
It is null without a defensible queue time. Worker quiet time never supplies
a wait. Future or missing entry times, a queue from a different minute and
uncertain generations do not contribute. `unknown_waits` counts attempts
with at least one unsupported wait, even when another row gives a known
lower bound. A wait in the ambiguous group describes only queue evidence.

Read `sources` and `mixed_minutes` first. Missing, partial, future or stale
sources (over three minutes old), differing minutes or an earlier batch
make `inventory_complete` false. A cached batch cannot recheck heartbeat
freshness. All observed attempts then remain ambiguous and `unique_attempts`
is null even when no entries were observed. A complete empty inventory
reports zero unique attempts. Complete counts can include ambiguous owners.

The command trusts producer authorization, canonical identities, line
bindings, original timestamps and coverage. The batch itself is sampled
per worker. Matching minutes cannot detect a same-minute transfer.
Refresh all sources after changes and recheck with the existing owner.
The command cannot detect rollback, omitted workers or changes after a read.
