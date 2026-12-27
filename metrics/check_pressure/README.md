# Which check is holding up a head?

Run this read-only report from the repository root with Python 3.9 or later.
The example uses fictional Actions jobs and the standard library.

```sh
python3 -m metrics.check_pressure.pressure metrics/check_pressure/jobs.json metrics/check_pressure/checks.json
python3 -m unittest discover -s metrics/check_pressure
```

## Read the example

Start with `heads` for the last required checks and `scenarios` for potential
savings. The JSON uses seconds. These **synthetic** results use minutes.

| PR | Required checks finish at minute | Queue on last check | Of that, overlapping useful work | Gain with no queues | Gain with one more native slot | Gain deferring a duplicate |
| --- | --- | ---: | ---: | ---: | ---: | ---: |
| 1 | lint 6, native 8 | 4 | 4 | 2 | 2 | 0 |
| 2 | test 7, lint 9, native 18 | 10 | 7 | 9 | 8 | 4 |

The single native slot runs an obsolete job from minute 0 to 4, PR 1 from 4
to 8, a confirmed duplicate from 8 to 12, then PR 2 from 12 to 18.
The required `native` group waited 4 + 7 + 10 = 21 job-minutes and consumed
4 + 4 + 6 = 14 runner-minutes. The obsolete job consumed another 4.
These totals answer different questions from elapsed time to the last check.

For PR 2, the wait spans minutes 2–12. Lint and test cover 2–9 together.
Removing all queue delay moves native completion to 2 + 6 = 8. Lint then
gates at 9, so the critical delay is 18 − 9 = 9 minutes. Subtracting
overlap from wait would miss the time native still needs to execute.
Optional docs finish at 19 and never gate. A second native slot lets PR 1
start at 0 and both the duplicate and PR 2 start at 4. PR 2 finishes at 10.
Deferring only the duplicate on the original slot starts PR 2 at 8 and
finishes it at 14, moving four runner-minutes out of the sample.
Another general slot saves zero for both heads.

PR 3 has two cancelled matrix entries (one confirmed before start), one
skipped and one missing. PR 4 has a completion but no start. Its last check
is identifiable, while queue delay and the special pool estimate are unknown.

## Use with an existing export

1. After local checks, take an already authorized, frozen [CI usage
   export](../ci_usage/README.md#local-export-format) and retain Actions job
   `labels` and `status` where available. [jobs.json](jobs.json) shows the shape.
   Use all attempt-specific pages for runs requested in `[start, end)`, including
   competing work, older revisions and retries. Include full durations. Set
   `complete` only with coverage of the inventory and all relevant attempts.
   Repeated job IDs within a repository deduplicate. Conflicts reject the input.
2. Supply a separate snapshot like [checks.json](checks.json). For each
   `heads` entry use a known repository, PR number and current head SHA from
   the same snapshot as the [GitHub reader](../../integrations/github/README.md).
   Obtain `required` separately from trusted policy, matching workflow and
   exact job name including matrix suffix. A missing or null list means
   unknown policy. An empty list means explicitly no requirements.
3. Optionally specify `pools` with positive slot counts for disjoint sets of
   runners. Each sorted, unique label combination identifies one pool across
   the export. Supply `duplicates` only with independent evidence that the
   retained job satisfies the same check and the second submission could be
   deferred. Each pair gives repository and job IDs to `keep` and `defer`.
   Only successful first submissions in different runs with matching PR,
   current SHA, check and known runner labels qualify. The copy cannot be created earlier.
   Conflicts, chains and retries of the paired check are rejected. Use
   `[]` for no known candidates and omit the list for unknown coverage.
4. Substitute the two local paths in the report command. Keep both inputs and
   output private since the report includes input labels and identifiers.
   This local convention changes no shared interface. It reads no account
   configuration, makes no network requests and cannot alter workflows,
   cancel jobs, establish merge permission or infer inaccessible policy.

## Interpreting evidence

- `groups` sums measured job seconds by exact label set and role. All attempts
  count, including copies. Older SHAs are obsolete. Unmapped work has unknown
  role. Empty labels mean unknown pool. Unknown counts accompany partial sums,
  and no observations produce null. Creation to start approximates queue
  time, which may include dependency waits. Start to completion measures
  execution, independent of billing. Only explicit `never_started` evidence
  on a cancellation gives zero execution and wait until cancellation.
  Skipped checks have no runner measurement.
- `heads` matches each required check to its latest available attempt within
  a run, preserving siblings on partial retries. Multiple matches after
  removing confirmed copies remain ambiguous. Missing means absent from this
  export. Unresolved gates list all outstanding checks. As in the GitHub
  reader, success, neutral and skipped resolve a check. With complete finish
  times, every tie for last completion is shown. `critical_queue_s` compares
  that maximum to the maximum after removing each measured wait, holding
  creation times and skipped completions fixed. Incomplete inventory or page
  warnings suppress gate and scenario conclusions across the export.
- For each current job, `useful_overlap_s` intersects its wait with the union
  of other selected successful required executions on the same head. This
  narrow definition excludes other PRs and unobserved local work. Missing
  checks, pending or unknown outcomes on other required checks, or missing
  intervals for those executions leave overlap unknown.
- Each pool replays first come, first served from job creation, breaking ties
  by observed start then repository and ID. Slots begin idle. Skipped and
  confirmed never-started jobs stay out. All other jobs keep fixed durations,
  including cancellations. Missing capacity or timing, unknown runner
  assignment, or failure to reproduce every observed start suppresses the
  affected estimate. With a matching baseline, compare one extra slot for
  the whole window against deferring all confirmed copies in that pool.
  Each scenario recomputes the last required finish for each resolved head
  using that pool, holding other pools fixed. An empty savings list means
  no eligible head. Null means unavailable. Do not add savings across heads
  or pools. Deferred execution may still cost time later. Priorities, shared
  runners, upstream dependencies and changing capacity can invalidate the
  simulation even when the baseline fits.

## Would cancelling superseded main builds help PRs?

Run this separate historical replay from the repository root. It reads two
local files and has no network client or cancellation action.

```sh
python3 -m metrics.check_pressure.superseded metrics/check_pressure/pushes.json metrics/check_pressure/push_checks.json
python3 -m unittest discover -s metrics/check_pressure
```

In [this synthetic timeline](pushes.json), two native slots run the old main
build at minutes 0–10, an already-cancelled attempt at 1–8, the new build at
8–12 and PR 1's build at 10–14. The second main push arrives at minute 4.
Stopping the old build then would free **6 runner-minutes**. Across both pools,
observed occupancy sums to 34 runner-minutes and replay occupancy to 28.
All seven minutes of the already-cancelled attempt stay in both totals.

| PR | Required job | Observed → replay queue (minutes) | Last required finish (minute) | Estimated wait saved |
| --- | --- | --- | --- | --- |
| 1 | native build | 8 → 6 | 14 → 12 | 120 seconds |
| 2 | general test | 1 → 1 | 11 → 11 | 0 seconds |

The replacement main build is ready at minute 4. It takes the released slot
from 4 to 8. PR 1 waits for lint until minute 6, then for a native slot until
minute 8. Its build runs from 8 to 12. PR 2 waits on a different pool.
Even on the same pool, moving a build earlier saves no PR time if another
required job still finishes last. The tests cover both zero-benefit cases.

### Prepare the inputs

Use the authorized, frozen export and [mapping](push_checks.json) described
above. Include all competing work, attempt pages and known disjoint pools,
with stable workflow IDs. Choose a window covering the full competition
period, including any work already running when a PR arrived. The existing
request-time window and full job durations apply. Keep inputs and results
private. Do not seek broader access to fill gaps. These annotations are local
to this replay and leave the shared format unchanged.

* For non-PR attempts supply the actual `event`, full Git `ref` for pushes,
  and attempt `conclusion`. Set boolean `cancellable` from trusted policy.
  True means **all** work in that run may stop on supersession, including
  queued jobs, with no protected work or retained consumers depending on it.
  Use false for protected runs. Leave unknown policy absent.
* For **all queued jobs**, including competitors and replacement builds, give
  `needs`, a complete list of direct prerequisite job IDs within that attempt.
  Use `[]` only for known independent
  jobs. Omit it for unknown dependencies or unsupported external constraints.
  Keep `created_at` and all measured timestamps unchanged.

### Read the bounds

Only first-attempt, non-PR `push` runs on `refs/heads/main` can supersede
one another. The earliest strictly later request with a different SHA in the
same repository and workflow sets the cutoff. Only explicitly cancellable
completed successes or failures qualify for removal. Runs with retries in the
window or any cancellation are excluded from removal. `reductions` counts
only actual execution after the cutoff, assuming immediate cancellation.

All queued work outside the cut runs competes for released slots, including
replacement builds and optional jobs. Cancelled jobs and explicitly cancelled
attempts keep their measured intervals. Readiness is the later of job creation
and the last **replayed** prerequisite finish. A prerequisite that advances
can put its successor ahead of other waiting jobs. In readiness order (ties by
observed start, repository and job ID), the replay advances each eligible job
at most once, preserving duration. See `advances` for both intervals.
Only continuously available time released in that exact pool can cover an
earlier start. Moving a job returns
its old reservation, so concurrent use never exceeds observation at any
instant. This scenario ignores already idle slots and never moves a job before
creation. It does not guarantee a minimum benefit. Changing priorities, shared
runners, cancellation latency and unobserved work can invalidate the estimate.

`observed_known_runner_minutes` sums measured occupancy, possibly partial.
Incomplete inventory, unknown runner intervals, missing pool or supersession
evidence, and capacity contradictions suppress scenario totals and wait
estimates. Inspect `warnings` and `unmodelled` for reasons and job IDs.
Missing dependencies for a competing job freeze the affected pool and any
dependent replay pools, leaving wait savings null for heads queued there.
Missing policy or unresolved checks also leave PR savings unknown. A numeric
zero is a modelled result. `wait_saved_s` compares the last required finishes
for one head. Per-check queue seconds include dependency waits. Do not sum
these measures or treat runner time as billed savings.
