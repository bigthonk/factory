# When should the planner refill the queue?

Run from the repository root with Python 3.9+ and the standard library.
The default replay is synthetic and offline. The command only reads local
data and prints a report. It never creates issues, claims work or starts workers.

```sh
python3 -m scheduling.refill
python3 -m scheduling.refill --json
python3 -m scheduling.refill --minute 64
python3 -m unittest discover -s examples/replay
python3 -m unittest discover -s scheduling/refill
```

At minute 60, Apple has **35 open, 12 ready, 12 independent**. Plan 18
more independent issues to reach 30. The exclusions are seven blocked,
one claimed, five ambiguous and ten decision-only. Berry has **30 of 30**
and would fall below target in about 15 minutes at the observed pace.
At minute 64 both projects need fresh observations. Use `--json` for
version 1 results with signed ages in minutes, individual exclusions
and forecast inputs.

## Use a saved export

Before a planning pass, collect authorized, complete observations on a
common minute clock. Use one canonical lowercase owner/repository per
independent tree. Keep inputs and results inside the same access boundary.
Results include issue IDs. Combine projects only if authorized to see all
of them. Use opaque worker labels and keep private exports outside this
repository. To inspect and replay the [synthetic input](example.py), run

```sh
sample=$(mktemp)
python3 -m scheduling.refill.example > "$sample"
python3 -m scheduling.refill "$sample" --minute 60 --json
rm "$sample"
```

Replace the example file with your local export and pass the **current**
minute, independently of the file. Saved files require this argument.
The local envelope adds planning context without changing the dispatcher.

- `projects` maps each project to its positive integer `target`, a `queue`,
  a `dispatcher` and their collection minutes in `observed.queue` and
  `observed.dispatcher`. Use the oldest observation behind each export.
- Project the open queue to a map from exact dispatcher issue IDs to
  trusted dispositions. Only `approved` work can qualify. Use `blocked`,
  `approval_required`, `ambiguous`, `decision_only` or `umbrella` for
  holds. Use `null` for an unknown disposition. Never infer approval from
  issue text. Include open issues without dispatcher tasks too.
- Embed the unchanged [dispatcher input](../../dispatcher/queue.json)
  under `dispatcher`. Include active ownership outside the queue. Fold
  open changes into claims by issue, protecting the union of their scopes.
  Only verified completions satisfy dependencies. Supply project-specific
  budgets if funds are shared. See the [dispatcher rules](../../dispatcher/README.md)
  for relative paths, estimates and ranking.
- Optional `history` has `start`, `observed` and `events` for all projects
  over the same inclusive minute buckets. Add `project` and optionally
  `worker` to each [starter event](../../examples/replay/events.jsonl).
  Use globally unique event IDs, stable on redelivery. A shared worker
  contributes each start only to the project it served. Duplicate events,
  retries of the same project and issue within the window, reviews, checks
  and landings add no starts. Conflicting event IDs are errors.

For example, with the dispatcher sample and all twelve queued tasks
synthetically approved, the [fixture test](test_refill.py) finds five
individually ready and four independent. The active claim protects
`payments`, and `web-theme` overlaps `icons`. The stock plan assigns
three because it also limits starts by available slots.

## Interpreting the warning

1. Claimed issues take precedence over queue dispositions. Missing task
   declarations and empty scopes are ambiguous. An unknown estimate under
   a budget is ambiguous unless a known blocker also applies. Both reasons
   appear for a claim conflict with an unknown estimate. A zero-slot dispatcher
   probe measures individual readiness against prerequisites, claims and
   the full remaining budget, ignoring artificial slot and wait holds.
2. A second preview lets every candidate have a slot. The dispatcher
   greedily reserves paths and budget in priority order, including holds
   for long waits. Shared reads are safe. `incompatible` counts ready
   alternatives left out of this subset. The deficit is
   `max(0, target - independent)`. Recheck after any change. This estimate
   can undercount the largest compatible set and says nothing about
   available workers, provider quotas or permission to dispatch.
3. A deficit calls for refill now. Otherwise the first start below target
   takes an estimated `(independent - target + 1) × window minutes / starts`
   minutes from observation. Subtract the older inventory age and floor
   at zero. The range reruns this with one more and one fewer start.
   The range shows sensitivity to sample size. It has no confidence level.
   It assumes unchanged project mix, one independent issue consumed per
   start and no arrivals or unlocks. A burst or a shift in shared workers
   can invalidate it.

Use `null` for denied, partial or unavailable exports or observation times.
An explicit `null` in `claims`, `tasks` or `completed` also marks the inventory
unknown. Keep all required keys. Reserve `{}` and `[]` for verified empty
collections. Missing, future or
more than three minutes old inventory, a claim with empty scopes, or an
open queue entry marked complete in the dispatcher yields `unknown` with
null counts and deficit for that project. Missing or out-of-date history
suppresses a rate projection, as do zero starts and samples below three
distinct starts. Current inventory can still establish a deficit.
Silent omissions, stale timestamps presented as current and inconsistent
aliases cannot be detected. Malformed input such as misspelled, omitted
or repeated required keys exits 2 even for stale observations. A report,
including an unknown result, exits 0.

## Refill idle slots during a quota hold

Run this separate, opt-in simulation from the repository root. The inventory
command above is unchanged. All checks use fictional data and the standard
library.

```sh
(
  set -eu
  export HOME="$(mktemp -d)"
  trap 'rmdir "$HOME"' EXIT
  export PYTHONNOUSERSITE=1
  python3 -m unittest discover -s examples/replay
  python3 -m unittest discover -s scheduling/resume_gate
  python3 -m unittest discover -s integrations/queue_export
  python3 -m unittest discover -s scheduling/refill
  python3 -m scheduling.refill.quota_replay
)
```

The [replay](quota_replay.py) starts with eleven Apple build resumes on
an exhausted account, one Apple review on the same account and two Berry
build proposals. The first proposal shares the exhausted scope. The second
uses a healthy account. Each pass previews one free build slot and one
free review slot against a fresh snapshot. No proposal starts or settles.

| Minute | Cold checks | Gated checks | Skipped | Build selected | Review selected | Eligible backlog missed |
| --- | ---: | ---: | ---: | --- | --- | ---: |
| 60 | 14 | 3 | 11 | Berry work-01 | Apple work-11 | 0 |
| 61, after process restart | 14 | 2 | 12 | Berry work-01 | Apple work-11 | 0 |
| 62, recovery before reset at 65 | 2 | 2 | 0 | Apple work-00 | Apple work-11 | 0 |

All ordered decisions match. The gate skips **23 of 30 local lookups**.
The cold path gives each candidate a fresh gate with identical controls.
Only reuse of a confirmed hold counts toward `skipped_checks`. Both paths
make zero model calls. These counts cannot establish time, spend or provider
calls saved.

### From an authorized queue export

1. Build an [intake.Snapshot](intake.py) as in `fixture`. Supply the original
   [queue export bundle](../../integrations/queue_export/), before conversion
   to planner JSON. The pass runs export and inventory preview in memory.
   It needs the audit's exact lease IDs, which the planner JSON omits.
   Use only repositories, routes and observations already authorized together.
   Keep inputs, reports and gate state inside that access boundary outside
   the checkout. Use stable opaque labels. The report includes issue and
   attempt IDs.
2. Supply ordered tuples of [Claims](../resume_gate/) in `resumes` and
   `backlog`. Use one candidate per repository and issue, distinct attempt
   IDs across the export and the original pinned route. Resumes are idle
   unfinished builds or reviews. Each needs exactly one active assignment
   for that issue matching its attempt. Other leases, PRs and dispatcher
   claims still protect their issues and paths. Never remove a held claim
   to create capacity. Renew and reconcile ownership separately.
3. Backlog contains only proposed new builds with fresh proposal IDs. Use
   the same Claim shape for gate checks. Here `active` attests that the
   proposal is current. It creates no lease. Supply trusted `authorized`
   decisions for the exact assignment, account, provider, role and window,
   including subscription and disabled overages. Reviews also require
   independently verified `independent`. No alternate route is tried.
4. Set `observed` to the current minute of those controls and slot counts.
   Supply `build_slots` and `review_slots` as disjoint available capacity
   after occupancy, reservations and external constraints. Unused review
   slots cannot fund builds. Existing assignments already count against
   dispatcher capacity. New builds must be individually ready and pass
   the dispatcher together with earlier selections for that repository,
   including its claims, capacity, paths and budget.
5. Call `refill(snapshot, minute, check, gate=gate, recoveries=notices)`
   with an independent current minute. Use one serialized Gate per access
   boundary. Follow the [gate contract](../resume_gate/) for scope keys,
   recovery evidence, same-minute local readings and private snapshot
   handoff. After stopping the old process, restore only its gate JSON
   and reload current observations. Replay missed notices before scanning.
   Missing recovery notices can delay eligibility until revalidation.

For a side-by-side audit, pass a fixed map of scope to local Reading
to `compare`. This example deliberately stops one row early.

```python
from scheduling.refill.quota_replay import compare, fixture
from scheduling.resume_gate.gate import Gate, Reading

snapshot = fixture(60)
readings = {c.scope: Reading(c.scope, 60, "available", True)
            for c in snapshot.resumes + snapshot.backlog}
scope = snapshot.resumes[0].scope
readings[scope] = Reading(scope, 60, "quota_exhausted", True, reset=65)
row = compare(snapshot, 60, readings, Gate(), limit=13)
assert row["confirmed_missed"] == ["proposal-b"]
```

The scan tries resumes first, then backlog, until both roles fill, the
candidate list ends or `limit` rows have been inspected, including holds
and full roles. The bound applies to candidate decisions. Validation and
inventory preview still cover the whole export. Only `eligible` consumes a
simulated slot. `eligible_backlog_missed` counts backlog proposals selected
by an unrestricted cold pass but absent from gated selections. A short
scan may miss one even when both bounded runs agree. Extra reference
lookups appear only in `audit_checks`. This measures lost selections within
the supplied list, excluding alternatives after capacity fills.

Use `None` for missing candidate lists, slot data, observations, controls
or readings, and empty collections or zero only for verified absence.
An unknown project inventory, missing list or missing or out-of-date
capacity snapshot stops the pass with `gaps` and null capacity results.
An individual unknown decision pauses that candidate and leaves the
miss count null if encountered in the reference or gated pass. Confirmed
misses remain listed. Invalid structures or duplicate identities raise
errors. The caller must verify completeness, bindings and authorization.
This greedy preview cannot verify hidden commitments, allocate a numeric
quota balance, enforce concurrency or authorize dispatch. It changes no
shared schema or production state.
