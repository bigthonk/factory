# Which issues had a chance to start?

Run the synthetic example from the repository root with Python 3.9 or newer.
The original [wait simulation](README.md#fairness-across-passes) is unchanged.

```sh
(
  set -eu
  export HOME="$(mktemp -d)" PYTHONNOUSERSITE=1 PYTHONDONTWRITEBYTECODE=1
  trap 'rmdir "$HOME"' EXIT
  python3 -m unittest discover -s examples/replay
  python3 -m unittest discover -s dispatcher -p test_fairness.py -v
  python3 -m dispatcher.fairness --history
)
```

The oldest confirmed miss for `demo/berry` issue `work-01` was minute **62**.
There were **two** confirmed misses and incomplete coverage.

| Minute | Evidence | Outcome |
| --- | --- | --- |
| 60 | Confirmed account hold | No opportunity |
| 61 | Eligible, but the only compatible slot went to the Apple resume `work-00` | Deferred |
| 62 | Eligible, slot stayed idle, snapshot delivered twice | One unexplained bypass |
| 63 | Stale copy from minute 62 | Gap |
| 64 | No poll | Gap |
| 65 | Eligible, slot stayed idle | Second unexplained bypass |

## Use with a local refill run

Call [history](fairness.py) on an authorized sequence in memory. Use a single
feed and access boundary. Keep private inputs, errors and reports outside
the checkout. Reports identify projects and issues including competitors.
Only combine projects, capacity and accounts the reader may inspect together.

```python
from dispatcher.fairness import BuildSlot, Poll, history
from scheduling.refill.quota_replay import fixture
from scheduling.resume_gate.gate import Reading

snapshot = fixture(60)
readings = {c.scope: Reading(c.scope, 60, "available", True)
            for c in snapshot.resumes + snapshot.backlog}
slot = BuildSlot("codex", ("demo/apple", "demo/berry"), "attempt-0")
report = history([Poll(60, snapshot, readings, (slot,))])
assert all(item["polls"][0]["outcome"] == "deferred" for item in report["issues"])
```

1. At each poll save the original [refill Snapshot](../scheduling/refill/README.md#from-an-authorized-queue-export)
   **before** selection, including the queue export bundle, current controls,
   leases and complete ordered candidates. Use an independent minute clock.
   Keep the snapshot and its nested collections unchanged. Refill's supplied
   order determines precedence, resumes before backlog. Supply only idle
   leases for resume. Retain existing claims in the bundle.
2. Supply a fixed local map from [Scope to Reading](../scheduling/resume_gate/)
   for that minute. Each proposal uses its pinned route. Missing, stale or
   non-authoritative quota evidence leaves eligibility unknown. A fresh gate
   per poll does not reconstruct prior cached holds or recovery notices.
3. Pair every free **build** slot with its verified result. `BuildSlot` records
   its provider, tuple of permitted projects and exact started attempt ID.
   Use `started=None` only after verifying the slot stayed idle. Supply
   `slots=None` for a missing or partial roster or uncertain outcomes and
   `()` for verified zero vacancies. A preview alone cannot establish starts.
   Slots must already account for pressure, reviewer reserves, spending
   limits and other commitments. Within a listed project, the slot must
   support every otherwise eligible build pinned to its provider. If these
   conditions cannot be verified, mark the roster missing. Review slots
   never count. These local records add no fields to the planner or queue.

## Interpret the report

- The unit is one **project, issue and poll**, across changes of attempt.
  `max_priority=1` includes declared P0 and P1 backlog proposals at each
  poll. Change it to widen the report. Earlier starts outside that filter
  still consume capacity. Missing task declarations have null priority.
  Coverage is limited to the supplied backlog. Absent proposals, including
  work never presented for intake, have no inferred outcomes.
- Each proposal is checked alone against refill's readiness, project limits,
  ownership, admission and quota rules. `no_opportunity` includes a hold or
  zero compatible slots. `started` requires an observed matching start.
  `higher` identifies earlier starts on compatible slots. If those occupy
  every option, the result is `deferred`. A spare slot can still leave a
  project short of budget, paths or dispatcher capacity. For this
  `project_limit` deferral, `higher` gives the earlier project batch.
- `bypassed` means the proposal could have started alongside higher-ranked
  actual starts and did not. This includes a later candidate taking the
  slot. Independent opportunities may share a slot. Do not add the counts
  to estimate lost throughput or infer intent. Issues rank by confirmed
  misses, then earliest missed minute. `oldest_missed` is null when none
  is confirmed.
- Use one poll per integer minute. Exact redeliveries collapse. Conflicting
  copies or invalid start identities raise `ValueError`. Missing minutes
  **between** observations, unavailable snapshots, stale controls, refill
  gaps, incomplete rosters and unverifiable starts appear in `gaps`. Nested
  exports retain refill's three-minute freshness limit. `unknown` counts
  uncertain proposal decisions on otherwise usable polls. Either kind of
  uncertainty, or no polls, makes `complete` false. Only a complete report
  supports a negative result within this window. No minutes are interpolated.

The diagnostic makes no model calls, creates no assignments and updates no
wait counters. It cannot validate the producer's permissions, hidden limits,
silent omissions or changes between observation and dispatch.
