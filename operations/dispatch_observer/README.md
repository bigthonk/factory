# Observe dispatch from a separate process

Run once per observation, outside the dispatcher, with Python 3.9+ on a
local POSIX filesystem supporting directory locks. This offline example
uses two processes and the unchanged [queue export](../../integrations/queue_export/).
Run from the repository root.

```sh
(
  set -eu
  export HOME="$(mktemp -d)"
  mkdir -m 700 "$HOME/state"
  python3 -m unittest discover -s examples/replay
  python3 -m unittest discover -s integrations/queue_export
  python3 -m unittest discover -s scheduling/refill
  python3 -m unittest discover -s operations/dispatch_observer
  python3 -m integrations.queue_export.example > "$HOME/bundle.json"
  python3 -m integrations.queue_export "$HOME/bundle.json" --minute 60 --audit "$HOME/audit.json" > "$HOME/queue.json"
  python3 -m operations.dispatch_observer "$HOME/queue.json" --state-dir "$HOME/state" --minute 60 --heartbeat operations/dispatch_observer/heartbeat.json
  python3 -m operations.dispatch_observer "$HOME/queue.json" --state-dir "$HOME/state" --minute 61
  rm "$HOME/bundle.json" "$HOME/queue.json" "$HOME/audit.json" "$HOME/state/claims.json"
  rmdir "$HOME/state" "$HOME"
)
```

At minute 60 the reconciled [refill](../../scheduling/refill/) counts
are 15 ready in Apple and 30 in Berry. One missed heartbeat at 61 gives
`missing_telemetry`. Apple keeps all 12 holds, including ten assignments
without observed PRs. Its range is 0–16 because the queue alone cannot
establish the additional path conflict. The process tests also refresh
the queue while dispatch is silent, replay old evidence, restart with
partial coverage and reconcile in a later process.

## Before interpreting a quiet launch log

1. Use one trusted producer and a fixed access boundary per private
   state directory. Keep the directory, exports, audit, heartbeat and
   reports outside the checkout. Only combine projects the reader may
   inspect together. Use opaque IDs and omit people, task text and
   unrelated fields. The observer needs no credentials or host access.
2. Supply authorized local `integrations.queue_export` stdout, as for
   [stall diagnosis](../../scheduling/idle/). Use a common minute clock
   and supply the current minute independently. Preserve the original
   source times. During an outage, export any fresh queue as usual with
   unavailable sources set to null. A missing dispatcher can hide positive
   evidence too. A queue disposition alone never proves ownership.
3. Pass a matching [heartbeat](heartbeat.json) file or omit `--heartbeat`
   (also accepts JSON null) when unavailable. This local sidecar covers
   exactly the supplied export. `producer` is a stable opaque label
   (1–64 letters, digits, hyphens or underscores). Increase the nonnegative
   integer `generation` on every restart. `observed` is the producer's
   original minute. `status` is explicitly `active`, `paused` or `idle`.
   These describe the producer independently of worker occupancy.
4. Set `reconciled` true only with independent authority that the paired
   inventory accounts for **all prior generations and outstanding claims**
   for each supplied project. Otherwise use false, including during startup.
   A partial export with known claims can add holds. Use null data for
   unavailable collections. Never manufacture empty collections, infer
   release from expiry or treat the arrival of a heartbeat as reconciliation.
   Launch receipts and attempt reconciliation (#196) stay upstream.
5. Reuse the same `--state-dir` across invocations. Create it once with
   mode 0700, as above. The reader locks the directory and atomically
   replaces only its own private `claims.json` (0600). This retains
   producer and time watermarks, project names and exact held issue IDs,
   including claims outside the queue. By default it saves no scopes, task details,
   history or worker records. Omitted projects remain cached and are
   omitted from output. A missing state file starts without history.
   Protect it from deletion and rollback.

## Read the report

- `observed_heartbeat` and project `observed` show the supplied times.
  `heartbeat_watermarks` tracks the first accepted producer and the
  highest generation and minute seen for it independently. A new generation
  with an old time fences earlier generations but cannot establish activity.
  A missed or rejected sample yields `missing_telemetry` until the last
  accepted time is over three minutes old (`stale_producer`). With no
  prior pulse, silence remains unknown. See `heartbeat_problem`. None of
  these diagnoses proves the host is down.
- Each project's `held` lists IDs excluded even from the upper estimate.
  To replace the set, the pulse must advance, match the pinned producer,
  cover the dispatcher minute and attest reconciliation. The export must
  pass refill's freshness and coverage checks, with a non-regressing
  queue and a strictly advancing dispatcher time (oldest contributing
  minute). Same-minute replays cannot clear holds. `dispatcher_watermark`
  also advances to the observation minute for undated or future claims.
  `last_reconciled` gives the last authoritative dispatcher minute.
- With `ownership: reconciled` both bounds give individual refill readiness.
  Otherwise inspect `gaps`. The lower bound is zero and the upper counts
  distinct explicitly approved queue entries outside the held set, ignoring
  other constraints. It bounds potential work **under these holds**.
  It grants no eligibility to any specific issue. A missing, stale, future
  or regressing queue has a null upper bound. A verified empty queue has
  an upper bound of zero even when ownership is unknown.

Reports exit 0, including unknown results. Invalid input, unreadable files
or unsafe state permissions exit 2. Inputs and their pairing, timestamps,
producer identity, completeness and local directory are trusted. The
observer cannot detect false attestations, aliases, hidden assignments
or changes after collection. It never contacts hosts, installs services,
releases leases, starts workers or changes shared state.

## Tell an unreachable dispatcher from an empty claim list

During an outage the queue stays readable and shows no new claims, exactly
like a dispatcher that confirmed nothing is claimed. Add `--freshness` to
the observation above to keep the two apart, with the same export,
heartbeat, minute and state directory. It adds one `freshness` section
to the report, with or without a roster, and saves nothing. Individual
assignment diagnosis (#122) stays elsewhere. Run from the repository root.

```sh
(
  set -eu
  export HOME="$(mktemp -d)"
  mkdir -m 700 "$HOME/state"
  python3 -m unittest discover -s examples/replay
  python3 -m unittest discover -s operations/dispatch_observer
  python3 -m operations.dispatch_observer.freshness_example
  python3 -m integrations.queue_export.example > "$HOME/bundle.json"
  python3 -m integrations.queue_export "$HOME/bundle.json" --minute 60 --audit "$HOME/audit.json" > "$HOME/queue.json"
  python3 -m operations.dispatch_observer "$HOME/queue.json" --state-dir "$HOME/state" --minute 60 --heartbeat operations/dispatch_observer/heartbeat.json --freshness
  python3 -m operations.dispatch_observer "$HOME/queue.json" --state-dir "$HOME/state" --minute 61 --probe operations/dispatch_observer/probe.json
  rm "$HOME/bundle.json" "$HOME/queue.json" "$HOME/audit.json" "$HOME/state/claims.json"
  rmdir "$HOME/state" "$HOME"
)
```

At minute 60 Apple is `healthy_claimed` with 12 claims and exactly 18 of
30 open issues unclaimed. Berry is `healthy_empty` with all 30 unclaimed.
At minute 61 the recorded [probe](probe.json) says unreachable. Both become
`lost_connectivity` with unclaimed work between 0 and 30. Apple still
shows its 12 last known claims from minute 58. Berry shows 0 last known
claims and is no longer a confirmed empty list.

The [replay](freshness_example.py) starts healthy, exports a changing
queue for 60 minutes with no dispatcher data, then reconnects at minute
61 with three claims made in between. Each line gives the minutes, the
project, the condition, the probe, the bounds, the count of open issues
without a PR and the fictional truth. Over the silent hour the no-PR
count totals 622 issue-minutes against 420 actually unclaimed. The
report confirms none of them as unclaimed until the reconnect.

### Record a probe outcome

The observer never probes. Check reachability yourself, by a means your
deployment already authorizes, and record only the result in a local
file like the [example](probe.json). `producer` is the heartbeat's
opaque label, `observed` the minute of the check on the common clock and
`outcome` one of `reachable`, `unreachable` or `inconclusive`. Leave out
host names, addresses, commands and error text. Any other field exits 2.
`--probe` implies `--freshness`. Omit it, or supply JSON null, when
nobody checked.

`probe.problem` is null for a usable outcome. Otherwise the outcome is
ignored. `missing` means no check was supplied. `stale` is over three
minutes old and `future` is ahead of the clock. `different_producer`
does not match the pinned heartbeat producer. `superseded` is older than
the last accepted heartbeat, which says more about the producer.
`inconclusive` is a check that ran and could not tell. An ignored probe
is missing data. It never counts as reachable or unreachable.

### Read the freshness section

Each project gets one `condition`. The first matching row wins.

| `condition` | When | Ownership |
| --- | --- | --- |
| `lost_connectivity` | A usable probe says unreachable. A reconciled inventory from the same or an earlier minute cannot vouch for now. | unknown |
| `healthy_claimed` | The observer reconciled this observation and holds at least one claim. | reconciled |
| `healthy_empty` | The observer reconciled this observation and holds no claim. Only this row is a confirmed empty claim list. | reconciled |
| `unreconciled_evidence` | Claim evidence carries a new time that is not over three minutes old, and it could not be reconciled. It was partial, withheld, contradictory, rejected, dated in the future or lacked a usable heartbeat or queue. See `gaps`. | unknown |
| `delayed_publication` | Claim evidence has no time, is over three minutes old or is replayed, while this observation's heartbeat was accepted or a usable probe says reachable. | unknown |
| `stale_cache` | Claim evidence has no time, is old or is replayed and nothing usable says why. The holds come from an earlier reconciled snapshot of any age. | unknown |
| `never_reconciled` | The same, with no reconciled snapshot for this project at all. | unknown |

- `queue.open` counts the open issues in a usable queue export. It is
  null when the queue is missing, stale, in the future or out of order,
  with the reason in `queue.problem`. Zero means a verified empty queue.
- `last_known.claims` counts the holds the observer retains. These are
  the last reconciled claims plus any claim seen since. `reconciled`
  and `age` date that last successful inventory and are null if there
  was none. `in_queue` is how many of the holds are still open issues.
  With no inventory and no claim ever seen, both counts are null.
- `current.claims` is the claim count for this observation. It is null
  whenever `current.ownership` is `unknown`, even if `last_known.claims`
  is zero. Read the two separately.
- `unclaimed.lower` and `upper` bound the open issues without a claim,
  lease or open PR. When ownership is unknown the lower bound is 0 and
  the upper bound is every open issue, because an unseen dispatcher may
  have claimed all of them or released every last known claim. Subtract
  `last_known.in_queue` for the count with no known claim. The observer's
  own `ready.upper` applies that exclusion to approved issues. An
  unusable queue gives a null upper bound.
- `unclaimed.confirmed` lists the unclaimed issue IDs as of
  `last_known.reconciled`. It is null when ownership is unknown and `[]`
  only after a reconciled check found none. No issue with a stale claim
  or an unseen owner appears there.
- `last_heartbeat` is the last accepted pulse and its age. `probe` echoes
  the recorded outcome.

Null always means missing data. A `current.claims` of 0 and a `confirmed`
of `[]` are negative results and need reconciled ownership. A
`last_known.claims` of 0 only says the last inventory held nothing then.
A lower bound of 0 under unknown ownership is a bound and finds nothing.

### Limits

Unclaimed is not ready. The count includes blocked, umbrella and
incompatible issues, and no figure here grants eligibility or authority
to dispatch. A reconciled inventory can be up to three minutes old, so
claims made since are invisible. The queue export folds dispatcher,
lease and PR sources into one claim time. A late PR page therefore reads
as `delayed_publication` or `stale_cache`. Check the exporter's audit
`problems` to tell them apart. A source stamped with a current time and
a null or partial payload reads as `unreconciled_evidence`, so leave the
time null when nothing was collected. The probe is one trusted statement from
one vantage point. `lost_connectivity` does not prove the dispatcher
stopped, and `reachable` does not prove it is publishing. The report
covers only projects in the supplied export, within the same access
boundary as the observation. It prints counts and the opaque issue IDs
already in that export. It cannot detect a false probe, a wrong clock or
a mispaired file. The freshness section never contacts a host, reclaims
or releases a claim, restarts anything or dispatches work.

## Preserve attempts for restart reconciliation

Opt in with `--roster-source` during normal observation, **before** a
restart. Use the same trusted access boundary and private directory as
above. This offline example runs export and recovery in separate processes
from the repository root.

```sh
(
  set -eu
  umask 077
  export HOME="$(mktemp -d)"
  mkdir -m 700 "$HOME/state"
  python3 -m unittest discover -s examples/replay
  python3 -m unittest discover -s operations/dispatch_observer
  python3 -m unittest discover -s operations/restart_reconciliation
  for sample in queue source restart; do
    python3 -m operations.dispatch_observer.roster_example "$sample" > "$HOME/$sample"
  done
  python3 -m operations.dispatch_observer "$HOME/queue" --state-dir "$HOME/state" --minute 60 --heartbeat operations/dispatch_observer/heartbeat.json --roster-source "$HOME/source"
  python3 -m operations.dispatch_observer.recover "$HOME/state/claims.json" "$HOME/restart" --minute 66
  rm "$HOME/queue" "$HOME/source" "$HOME/restart" "$HOME/state/claims.json"
  rmdir "$HOME/state" "$HOME"
)
```

Widgets 8 has a late PR and stays held. Widgets 9 resumes attempt b.
Widgets 10 gets `release_review` for attempt c, while Parts 10 stays
held because its east shard is missing after restart. The tests replace
attempt c on the same issue, interrupt a refresh before rename and replay
a legacy file. Each uncertain match yields `hold`.

### Capture one coherent inventory

Have the authorized producer project all outstanding attempts, including
retries, from the same snapshot as the heartbeat and queue export. The
[example](roster_example.py) builds the queue with the existing exporter.
The queue alone loses attempt identity. Supply a private source like

```json
{"projects":{"example/widgets":{
  "expected":["east","west"],
  "shards":{
    "east":{"producer":"stream-a","generation":1,"observed":60,"complete":true,
            "data":[{"issue":"9","attempt_id":"b"}]},
    "west":{"producer":"stream-a","generation":1,"observed":60,"complete":true,"data":[]}
  }
}}}
```

Get the nonempty `expected` list independently of shard responses. Each
shard must match the exact heartbeat stamp. Use `complete: false` or
null data for gaps and `[]` only for verified absence. Project only
`issue` and `attempt_id` per active row. Never infer exit from expiry.
Include each attempt once per repository. Use opaque issue, attempt
and shard IDs of 1–64 ASCII letters, digits, underscores or hyphens.
Exclude worker text, paths and secrets at collection time. Keep the
source, saved snapshot, new evidence and reports private. The first
three must be caller-owned regular files without group or other access.

Opting in wraps the unchanged version 1 state under `claims` in a local
version 2 `claims.json`. A single locked atomic replacement pairs it with
`roster_status` and `last_complete`. An interruption before replacement
leaves the prior file intact. The roster saves only the previous producer
stamp and per-repository `expected` and issue-to-attempt lists (`attempts`).
The directory stays in this mode on subsequent observations.

| `roster_status` | Meaning |
| --- | --- |
| `complete` | All cached and supplied projects reconcile, every expected shard is complete, and the bound issues exactly match the holds. |
| `confirmed_empty` | The same checks passed with no holds and no attempts anywhere. |
| `missing` | Legacy snapshot, omitted source after opt-in or JSON null. |
| `incomplete_generation` | Coverage, epoch, ownership or binding checks failed. |

Missing or incomplete observations can add holds but cannot clear them.
They keep the prior roster for inspection only. A missing project or a
PR-only hold without a binding blocks the entire refresh. Malformed
inputs or inaccessible files can exit 2. After any failed or interrupted
write, verify that the surviving snapshot is still authoritative before use.

### Import before advancing the heartbeat

Preserve a private copy of the pre-restart snapshot before observing
the new generation. Run `.recover` as above with the new
[restart evidence](../restart_reconciliation/#prepare-the-two-files).
Supply only `generation` and `projects`, with `shards` and `github` per
project. The adapter supplies `previous`, `expected` and `attempts`
automatically and rejects overrides. It prints the roster status to
standard error and the existing reconciler's report to standard output.
Use this adapter for version 2. The original two-file command still
accepts version 1 with independently supplied bindings.

Missing or incomplete rosters leave every known claim held, even with
exit evidence. A confirmed empty roster describes only the saved minute.
No proposal releases a lease or authorizes dispatch. The reader cannot
detect rollback, omissions from an attested inventory, mispaired inputs,
disguised secrets in IDs or changes after collection. Recheck with the
owner before acting.
