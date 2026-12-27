# Is an active lease hiding a quiet worker?

Run from a trusted Factory checkout with Python 3.9+ and the standard
library. This offline command reads one authorized attempt on standard
input and prints advice. It never opens a workspace, reads task text,
contacts CI, signals a process or changes a claim.

For an active attempt without a prepared evidence projection, use the
[local worktree adapter](observe.md). It collects Git and artifact metadata
under explicit authorization and passes the result to the same classifier.
Before considering more starts, use the [batch command](batch.md) to
inspect an authorized roster and identify shared CI waits.

## Replay

From the repository root run

```sh
(
  set -eu
  export HOME="$(mktemp -d)"
  trap 'rmdir "$HOME"' EXIT
  python3 -m unittest discover -s examples/replay
  python3 -m unittest discover -s operations/worker_progress
  python3 -B -m operations.worker_progress --minute 20 < operations/worker_progress/snapshot.json
  python3 -B -m operations.worker_progress --minute 24 < operations/worker_progress/snapshot.json
)
```

At minute 20 the [fictional attempt](snapshot.json) has a current heartbeat
and a lease through minute 24. Three distinct ownership replies followed
the artifact at minute 3. The command reports `repeated_ownership` and 17
quiet minutes. Reading the same snapshot at 24 yields `unknown_snapshot`.
The tests also replay six accepted renewals through [Leases](../../workers/),
a reused PID, an active check, a new artifact and a confirmed exit.

## Use alongside the dispatcher

When the [observer](../dispatch_observer/) shows a held issue, ask the
existing dispatcher for a private projection of **one** outstanding
attempt. Keep its hold in place. A held issue ID alone cannot identify an
attempt. Run once per attempt, including on retries. Supply the current
minute independently of the projection. For example, pipe the authorized
producer's output into `python3 -B -m operations.worker_progress --minute 20`
at simulation minute 20.

The trusted producer must enforce access, bind all sources to the same
repository, attempt and current stage execution, and bind CI to the current
revision and check run. Never combine different readers' permissions. Use
an owner-only pipe or private files outside the checkout and protect stdout
equally. Project only the fields below. Omit task content, paths, process
arguments and logs. The command returns no process or attempt identifiers.
Keep the association with the request on the caller's side.

This envelope is local to this directory. All keys in the example are
required. Use nonnegative whole minutes on the same clock, preserving
source times on every replay. Events cannot postdate `observed`. Use
`null` for unavailable sources as described below.

- `attempt_id` is the opaque assignment ID. `observed` dates the coherent
  snapshot, including the lease lookup and stage evidence coverage. Keep
  the oldest contributing inventory time when combining cached sources.
  Refresh the inventory if it predates a supplied event. Never advance
  `observed` just because the reader polled.
- Project `lease.state` and `lease.expires` from the matching attempts row,
  or use `lease: null` when unavailable. States are `active`, `expired`,
  `cancelled` and `completed`. An active deadline expires at equality.
- Record `launch` at dispatch. Pair a positive integer `pid` with an
  independent, unique process `instance` label that changes on PID reuse
  or restart. IDs and labels use 1–64 ASCII letters, digits, underscores
  or hyphens. Supply the latest worker `heartbeat` and independently
  confirmed process `exit` with their own observed identity and minute.
  Use null for each unavailable record, including launch. The lease
  database does not supply process identity or a pulse history. Capture
  the original worker signal alongside renewal. Never infer a pulse or
  exit from a deadline, a worktree reply, a PID alone or silence.
- `stage` and `started` identify the current stage and its original entry
  minute. For `implement`, supply the latest new `artifact` time under
  `evidence`. For `check`, include `artifact` and/or `check_result`.
  For `review`, use `review_result`. A newly completed failing check
  counts as evidence too. Include only events from this stage execution,
  dated at creation, never rediscovery. Omit event kinds with verified
  absence. Use `{}` for verified no events and `null` for incomplete
  coverage. A new stage starts its own interval.
- For `check`, supply `ci` with the time of the latest independent status
  observation and a boolean `running`. False means verified inactive.
  Use null for unknown CI and for other stages. A status poll cannot
  supply a new artifact or result time.
- `ownership_replies` lists source minutes of unchanged active-owner
  replies for this attempt. Use `[]` for none and null for unavailable.
  A changed owner needs a separate snapshot. The report counts distinct
  reply minutes strictly after the last stage event or verified empty
  stage start. Same-minute replies collapse.

## Interpret the report

Inspect `status`, `missing` (one next observation) and `advice`. The other
fields keep independent observations visible even when several signals
are missing. A future snapshot or one older than the [refill](../../scheduling/refill/)
three-minute window suppresses all conclusions. The same freshness window
applies to heartbeats and CI. Only a current snapshot can confirm exit.
Within it the exit may be older than three minutes if it matches the
exact launch. A heartbeat at or after exit conflicts, including a tie.

| Status | Owner's next step |
| --- | --- |
| `unknown_snapshot` | Obtain a current projection. |
| `confirmed_exit` | Reconcile ownership and publication through the existing owner. During restart use [restart reconciliation](../restart_reconciliation/). |
| `unverified_worker` | Verify the launch binding or resolve conflicting worker observations. |
| `unknown_lease`, `inactive_lease` | Verify the lease or current owner. Expiry alone says nothing about exit. |
| `lost_telemetry` | Check the heartbeat channel even if CI is running. |
| `active_check` | Wait for the fresh running check. Its status leaves the progress clock untouched. |
| `unknown_progress`, `awaiting_evidence` | Obtain stage coverage or wait for the first event. |
| `recent_progress` | Continue observing. |
| `unknown_check` | Refresh missing or stale CI before attributing a quiet check to the worker. |
| `unknown_replies` | Obtain ownership reply times for the quiet interval. The lack of stage progress remains visible. |
| `quiet_stage`, `repeated_ownership` | Request a new stage result or blocker update. The latter has at least two distinct reply minutes. |

`last_progress` is the latest stage event. `quiet_minutes` measures time
since that event, or since stage entry for verified empty evidence.
Missing coverage leaves both null. Ten quiet minutes triggers investigation
in this example. This illustrative threshold cannot prove a stall. Running
CI can itself be stuck. No result authorizes termination, release or retry.
Reports exit 0, including unknowns. Malformed, duplicate-key, unexpected
or oversized input (over 64 KiB) exits 2 with no report. The reader cannot
authenticate the producer, detect rollback between calls, resolve clock
skew or see changes after collection. It stores no history and computes
no fleet metrics (#122).
