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
   including claims outside the queue. It saves no scopes, task details,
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
