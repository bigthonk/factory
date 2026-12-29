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

## Which jobs blocked a repair before its head changed?

After [failure triage](../../integrations/github/failure_ownership/README.md),
replay the repair's history alongside the current-head report. From the
repository root, run the synthetic example in an empty home.

```sh
(set -eu
export HOME="$(mktemp -d)" PYTHONNOUSERSITE=1
trap 'rmdir "$HOME"' EXIT
python3 -m unittest discover -s examples/replay
python3 -m unittest discover -s metrics/check_pressure
python3 -m metrics.check_pressure.revisions metrics/check_pressure/revision_jobs.json metrics/check_pressure/revisions.json
)
```

The [jobs](revision_jobs.json) and [revision history](revisions.json) give
these independent measurements in minutes. JSON reports seconds.

| Work | Intervals waiting for required jobs | Elapsed | Runner | Runner after supersession |
| --- | --- | ---: | ---: | ---: |
| First head | 1–6 | 5 | 2 + 11 + 3 | 8 + 2 |
| Replacement | 7–11 and 13–17 | 8 | 4 + 2 + 3 | 0 |
| Main | outside the PR | — | 20 | — |

Browser job 2 failed at minute 14, eight minutes after its head changed.
Cancelled preview 3 also ran past the change. Neither delayed the replacement
in this accounting. Browser 5 failed at minute 10 while lint was running.
The exact rerun (same run, checkout and check, next attempt) passed at 17.
Both outcomes survive. Main's failure at 21 stays separate. The repair spent
**780 seconds** waiting. All jobs consumed **2,700 runner-seconds**, including
**600** on superseded work.

### Prepare a private replay

1. Use the frozen [CI usage export](../ci_usage/README.md#local-export-format)
   for one repository and PR, including comparable main pushes. Cover every
   request and attempt-specific page for the repair, including retries,
   cancellations and full job durations. The request window remains
   `[start, end)`. Supply attempt `event`, `conclusion`, `ref` for pushes
   and the actual `tested_revision` from saved checkout evidence. Leave it
   absent if jobs used different or unknown checkouts. Keep `head_sha` as
   the checked PR head. A push to `refs/heads/main` stays separate even if
   linked to the PR. Only `pull_request` attempts with that PR number qualify.
2. In the local history file use the same `repository` and `pr`. Copy the
   [failure origin](../../integrations/github/failure_origin/README.md)
   `parents` entries for the actual tested merges. Use full lowercase
   40-digit hexadecimal commit IDs. A direct head checkout matches by
   equality. A merge needs exactly two distinct ordered parents
   `[base, head]` with the checked head second. Never substitute today's
   merge ref or infer parentage from finish order.
3. List distinct heads in order. From the repair timeline supply each
   `submitted_at` and the actual transition away from it (`superseded_at`).
   Use explicit null only for a final head known current through the last
   observation. Omit unknown times. Use whole seconds with timezone offsets.
   Copy the trusted `required` workflow and exact job names for **each**
   head, including matrix suffixes. An empty list means no requirements.
   Mark the history `complete` only with coverage through all job results.
   Reusing a head after a revert needs additional identity evidence and is
   unsupported.
4. Substitute those paths in the command. Use only already authorized
   exports in one access boundary. Keep inputs and output private outside
   the checkout. Output includes identifiers and job names. The command
   reads two files and prints JSON. It cannot verify provenance, obtain
   missing permissions, change workflows, waive checks or cancel runs.

### Read the measurements

Each attempt retains its conclusion, checkout match and jobs. For a required
job intersect request to completion (including queue and dependencies) with
submission to supersession. Each interval excludes its end. Union these
intervals per head for `required_wait_s`. This counts concurrent waits once
and excludes idle gaps before a rerun. A failure or cancellation ends that
observation without resolving policy. This measures time with outstanding
required jobs. It cannot prove that other work stopped or that the PR could
merge. A late job may still indirectly compete for runners.

`runner_s` sums start to finish across all jobs, including optional work,
retries and cancellations. Revision rows include only matched jobs. The
overall total also includes main and unmatched jobs. `post_supersession_s`
is the subset executed after the matched head's cutoff, excluding queue
time. Skips and confirmed `never_started` cancellations use zero execution.
These observations imply neither cancellation cause nor potential savings.

Inspect `warnings`, revision `gaps` and attempt `match` before interpreting
zeros. Incomplete inventory or pages suppress totals. Incomplete history
suppresses waits and late execution. Unknown parentage retains outcomes and
overall execution but withholds attribution for the affected head. Missing
policy, required jobs or completion evidence can leave wait null even with
known execution. A missing start alone leaves execution unknown while a
completed wait can still be measured. Null also marks inapplicable job
metrics such as optional-job wait. Reports with gaps exit 0. Conflicting
deliveries, overlapping windows and malformed files exit 2.

## Which landing checks are missing after a cancellation?

Run this after the [post-merge check](../verified/README.md#supply-evidence)
from the repository root. Both commands below use the **same synthetic
inputs**. Only the GitHub fixture reader writes a temporary checkpoint.

```sh
(set -eu
export HOME="$(mktemp -d)" PYTHONNOUSERSITE=1 PYTHONDONTWRITEBYTECODE=1
trap 'if test -f "$HOME/state.json"; then unlink "$HOME/state.json"; fi; rmdir "$HOME"' EXIT
python3 -m unittest discover -s examples/replay
python3 -m unittest discover -s metrics/check_pressure
python3 -m unittest discover -s metrics/verified
d=metrics/check_pressure/fixtures
python3 integrations/github/run.py --fixture "$d/rapid_merges.json" --state "$HOME/state.json"
python3 -m metrics.verified.post_merge "$HOME/state.json" "$d/landing_claims.json" "$d/cancelled_pushes.json"
python3 -m metrics.check_pressure.cancelled "$HOME/state.json" "$d/landing_claims.json" "$d/cancelled_pushes.json"
)
```

The replay passed 4 starter, 63 check pressure and 60 verification tests.
It exercises no live workflows or access controls.

Three pushes to main land 40 seconds apart. The first carries a stacked
pull. All four claims have later validation. Both reports find three
verified claims and one awaiting verification.

| Claim | Landing pull | Evidence | Missing required checks |
| --- | --- | --- | --- |
| 1 | 31 | Job 11 passed 19 seconds before run 101 was cancelled. Job 12 was cancelled. | Only browser on run 101 |
| 2 | 30 via 31 | The same job 11 covers the only requirement. | None |
| 3 | 32 | Job 13 was cancelled. Job 15 passed on attempt 2 of run 102. | None |
| 4 | 33 | Job 14 passed on run 103 before job 15 finished. | None |

Removing job 15 leaves **two** claims missing a browser check. The green
successor covers only claim 4. The shared job is one observation referenced
by two claims. Never sum the per-claim rows to count jobs.

### Prepare a local report

* Use one authorized repository and access boundary. Supply the completed
  GitHub reader checkpoint, [selection](fixtures/landing_claims.json) and
  one [inventory](fixtures/cancelled_pushes.json) per workflow as for
  `metrics.verified.post_merge`. Bind requirements independently of outcomes
  by workflow, run, exact job name (including matrix suffix) and kind.
  Include all attempts and actual checkout evidence. Omit unavailable
  inventories or mark partial ones `complete: false`. If run bindings or
  policy are unknown, leave the claim incomplete.
* In each inventory optionally add a local `cancellations` array. Include
  only attempts explicitly concluded cancelled, even those with no jobs.
  Copy the positive integer `run_id` and `run_attempt`, `event`, `branch`
  and full lowercase 40-hex `revision` from the run. Supply `cancelled_at`
  as the terminal cancellation time in UTC to the second, or omit it if
  unknown. A newer push alone proves neither cancellation nor its cause.
  Leave job conclusions unchanged. No shared schema changes are needed.
* Substitute the private paths in the final two commands. Preserve the
  original permissions and keep all files and output outside the checkout.
  Identifiers and digests can be sensitive. The report reads local JSON
  only, needs no logs or accounts and cannot fetch evidence, trigger CI,
  waive a check or record acceptance.

### Interpret the difference

`post_merge_counts`, `post_merge_state`, `post_merge_reason` and check
`state` give the original #412 results. For each confirmed landing, use
`via` and `revision` for the actual default-branch carrier. `missing` lists
only requirements without usable current success. Match `required_index`
to the zero-based position in that claim's `required` array. An empty list
means no missing checks, even if separate validation is absent. Null means
the landing or requirements could not be established.

* `covered` distinguishes `before_cancellation` (strictly earlier),
  `verified_rerun` (exact later attempt) and other `passed` checks.
  A tie or absent cancellation time cannot prove ordering. Inspect
  `attempts` for prior completions, including a shared success omitted on
  a selective retry. Like #412, only the latest attempt can verify a job.
* `run_unobserved` means no usable run rows in this export.
  `job_unobserved` means a run was seen without that job. A matching
  `run_cancelled` observation alone cannot establish `cancelled_job`.
  A queued cancellation may lack checkout evidence. Only a completed
  exact success can cover a browser check, with matching tested revision.
  An outstanding `failed` result survives a pending or cancelled retry.
* Inspect `gaps` before interpreting unknowns. A newer cancellation with no
  jobs is invisible to #412. This report withholds coverage in that case,
  or if cancellation identity or chronology conflicts, even when #412
  shows success. Reconcile the inventory before relying on it. Missing
  evidence by itself establishes no failure or need to rerun. Both tools
  trust snapshot completeness, job bindings and clocks. Reports with gaps
  exit 0. Invalid files or conflicting cancellation records exit 2.

## Which assertion is failing across PRs?

After finding an unresolved check in `pressure`, compare its annotations
across the heads in that snapshot. Run this offline example from the root.

```sh
(set -e
export HOME="$(mktemp -d)" PYTHONNOUSERSITE=1
trap 'rmdir "$HOME"' EXIT
python3 -m unittest discover -s examples/replay
python3 -m unittest discover -s metrics/check_pressure
python3 -m metrics.check_pressure.annotations metrics/check_pressure/fixtures/annotations.json
)
```

In the [synthetic export](fixtures/annotations.json), line 24 of
`tests/search.spec.ts` affects **3 current heads** (PRs 1, 2 and 3 on three
bases). The same expectation on line 41 affects only PR 1. Job 51 at 00:01
UTC is the earliest known occurrence, on a superseded head. Job 11 was
delivered twice and retried. PR 4 passed on rerun. PR 5 timed out on its
new head. Of 9 unique jobs, 7 concluded `FAILURE` and 6 supplied usable
assertions. PR 6 has only an exit code, so coverage is partial.

### Prepare a local snapshot

Use one repository, time window and access boundary per file. Replace the
sample path with a private UTF-8 JSON file built from already authorized
saved records. Keep inputs and output outside the checkout and within those
permissions. The output exposes paths, normalized assertions, commit IDs and
job links. Sanitize **before** use. Omit raw messages, logs, people and URLs.
Never broaden access to complete the report.

- Copy the current `heads` array from the head mapping above for the selected
  `repository` (owner/name). Use full nonzero lowercase 40-hex commit IDs.
  The single current head per PR comes from this snapshot, never job times.
- For each entry in `checks`, join the saved [GraphQL CheckRun](https://docs.github.com/en/graphql/reference/checks)
  with its PR number `pr`, `head_sha`, `base_sha`, actual checkout
  `tested_revision` and positive Actions `run_id`, `run_attempt` and `job_id`.
  Use a direct head checkout or supply the verified merge commit's ordered
  `[base_sha, head_sha]` in `parents` as in the revision report above. Leave
  unobserved checkout fields absent. Unverified checkouts cannot add matches.
- Save `checkRun.name` including matrix and shard, `conclusion`, and
  `completedAt` with timezone at whole-second precision. Combine pages of
  failed jobs' `annotations` into `nodes` with the original `totalCount`.
  Drop per-page `pageInfo` after a complete join. Either pagination flag
  left true signals that the combined connection is still incomplete.
  Include only producing jobs in the selected comparison, all attempts and
  outcomes including passes. Set `complete` true only for a complete inventory.
  Mark partial reads, access errors and uncertain joins incomplete.
- Preserve `annotationLevel`, relative `path` and the assertion's
  `location.start.line` and optional `column` (one-based). Add a local
  `normalized_failure` string for an identified assertion. Keep the subject,
  matcher, negation and expected value stable, removing volatile text such as
  elapsed time. Leave this field absent for generic process exits, timeouts
  and other diagnostics. The report never parses raw messages. This local
  projection requires no change to the reader or shared schema.

### Interpret the ranking

`observed_matches` groups exact path, start position and normalized failure
(trimmed at the ends). Preserve path whitespace exactly, since it can be
part of a filename. A missing column differs from a known one. Only
`FAILURE` annotations of `FAILURE` checks qualify. Each group counts each
current PR head once, even across jobs. Within a run the highest attempt
for each exact job name replaces earlier attempts, including on a partial
rerun. A pending replacement leaves a gap. Different runs are independent,
so a success in another run cannot clear a failure. Identical job deliveries
collapse. Conflicting identities or duplicate JSON keys fail with exit 2.

Read `evidence` for checkout details and job links, including superseded and
retried observations. `earliest_known` uses the earliest available check
completion across that history, or null if none is timed. It approximates
when the assertion was first seen. Inspect `coverage` and `gaps` first.
Only complete coverage with no groups affecting multiple heads means no
shared match in this export. Even then, relocated lines can split matches,
and different code can fail at the same position. Only the exporter can
attest completeness and normalization. A shared cause or a common repair
remains a hypothesis. Compare the linked jobs and diffs under existing
access. This command reads one file and prints JSON. It never contacts
GitHub, retries or suppresses checks, or decides whether a check is required.

## Which failing heads predate a repair on main?

After the ranking above points to a shared assertion and its repair passes on
main, the failing PR checks stay red. A PR job tests the head, or a merge
commit created when its run was requested. Rerunning that run tests the same
tree again. Place each affected head relative to the repair before deciding
what to verify next. Run this offline example from the root.

```sh
(set -eu
export HOME="$(mktemp -d)" PYTHONNOUSERSITE=1 PYTHONDONTWRITEBYTECODE=1
trap 'rmdir "$HOME"' EXIT
python3 -m unittest discover -s examples/replay
python3 -m unittest discover -s metrics/check_pressure
d=metrics/check_pressure/fixtures
python3 -m metrics.check_pressure.post_repair "$d/post_repair_checks.json" "$d/post_repair.json"
)
```

In the **synthetic** [snapshot](fixtures/post_repair_checks.json) and
[repair evidence](fixtures/post_repair.json), main moves from `a0…` to the
repair `a1…` and then `a2…`. The main `web` job passes on the repair at
00:30. Six PRs showed the assertion at line 357.

| PR | Tested checkout | Saved result | State | Next step |
| --- | --- | --- | --- | --- |
| 1 | Merge of the old base and the head | Failed at 00:05. A rerun of the same merge failed again at 00:50 | `pre_fix_head` | `update_then_verify` |
| 2 | Head rebased onto the repair | Failed at 00:45 with the repaired file | `failing_descendant` | `investigate_recurrence` |
| 3 | Head on later main that edits the test | Failed at 00:55 with a different file | `failing_descendant` | `compare_changed_test` |
| 4 | Old merge, then a merge with the repaired base | Failed at 00:10. Its own job passed at 00:40 | `cleared` | `none` |
| 5 | Merge whose base and head ancestry is unsaved | Failed at 00:15 | `unknown_ancestry` | `collect_parents` |
| 6 | Old head, then a rebased head | The old head failed. The new head passed at 00:48 | `cleared` | `none` |

PR 7 never showed the assertion and is not listed. The ranking above still
counts five current heads, including PR 4. Here one head is stale, two fail
with the repair, two cleared on their own results and one cannot be placed.
The main pass changed no PR state.

### Add it to the existing workflow

1. Find the unresolved check with `pressure` and the shared assertion with
   `annotations`, as above. Keep that snapshot format unchanged.
2. When a repair lands, take a new snapshot of the same repository in the
   same format. Cover the earlier failures and every later result of the
   producing jobs, including passes, reruns and new runs. A PR appears here
   only if some job in the snapshot reported the exact assertion.
3. Write a second private file like the [sample](fixtures/post_repair.json)
   from records you are already authorized to read.
   - `repository` must match the snapshot. `repair` holds the repair's
     `commit` on the default branch and the `path`, `line`, optional `column`
     and `normalized_failure` exactly as the ranking printed them.
   - `parents` maps a commit to its **full** ordered parent list, as in the
     [failure origin](../../integrations/github/failure_origin/README.md)
     export. Include the repair, each tested head and enough history to
     connect every fork point to the repair's ancestors. Use `[]` only for a
     true root commit. Leave unknown commits out. Verified merge checkouts
     still belong in the snapshot's own `parents`. Both maps must agree.
   - `main_checks` lists saved main results as the run's actual `event`
     and full Git `ref`, `run_id`, `run_attempt`, `job_id`, the actual
     `tested_revision` and the `checkRun` name, conclusion and completion
     time. Include every attempt you hold. Only a `push` to
     `refs/heads/main` counts. A run or job that the snapshot records for a
     PR is rejected here, as is a main row naming another `repository`. The
     snapshot format has no `ref`. A snapshot row that carries
     `refs/heads/main` anyway is rejected, whatever its event. Beyond that
     the exporter attests that each snapshot row belongs to its PR.
   - Optionally give the nonzero Git blob ID of `path` at the repair
     (`fixed_blob`), at its first parent (`prior_blob`) and at tested
     checkouts (`tested_blobs`, keyed by tested revision). An entry for the
     repair or its first parent must agree with those two, and each stands
     in for the other. Without the repaired blob every file comparison stays
     `unknown`.
4. Substitute both private paths in the last command. Keep inputs and output
   outside the checkout. The output repeats commit IDs, job links and the
   assertion. This local file format changes no shared schema.
5. Carry out each `next_step` under your own process and approvals. Then
   take a new snapshot and run the report again. The command reads two files
   and prints JSON. It never contacts GitHub, reruns a job, updates a branch
   or decides whether a PR may merge.

### Read the states

For each job name that reported the assertion on any head of a PR, the
report reads every saved attempt of every run on the **current** head. One
result replaces another only if it is a `SUCCESS` or `FAILURE` on a verified
checkout of that head and is either a later attempt of the same run or, in
another run, completed strictly later. Pending, cancelled, skipped, timed
out and unusable records replace nothing. Any failure on a tree that
contains the repair, or that could not be placed, yields only to a result
whose tree contains it, whether or not its saved detail shows the
assertion. A recurrence therefore ends only at a pass on a repaired tree.
All results left decide, including those with equal or unknown times, and
the worst one wins in the order below. If a later attempt of a run finished
before an earlier one, the two orders contradict, nothing is replaced and
every result of that job decides. Each observation shows `decides`, its
`checkout` and where its `tree` stands.

- `failing_descendant`: the repair is an ancestor of the tested tree and the
  assertion still failed. `investigate_recurrence` asks for a comparison with
  the head's own changes and says whether a saved main pass exists to compare
  with. `compare_changed_test` replaces it when the tested file is known to
  differ from the repaired version (`test` is `changed`, or `prior` when the
  head restored the old file).
- `unknown_ancestry`: the checkout is unverified or the walk reached a commit
  with no saved parents. The gap lists those commits. This is missing data.
  A pass on an unverified checkout lands here too and clears nothing.
- `pre_fix_head`: every path from the tested tree ends in a known ancestor of
  the repair or a root. This is a negative result. `update_then_verify` needs
  a new tested tree. `confirm_repair_on_main` replaces it when no saved main
  result for that job name establishes a pass. When a deciding result on a
  tree with the repair is already saved, no further update is proposed. The
  step then settles that result: `await_current_checks` if it is pending,
  `collect_result` if it has no usable conclusion, `inspect_latest_result`
  if it finished without a pass, and `order_results` if it passed but cannot
  be placed after the stale failure.
- `no_current_result`: the deciding result is explicitly pending with a
  null conclusion and no completion time (`await_current_checks`), absent
  from the snapshot (`find_current_check`, since the check may never have
  been requested), saved without a usable conclusion (`collect_result`), or
  finished without a pass and without this assertion in its saved detail
  (`inspect_latest_result`). `same_file_failures` lists other assertions the
  ranking saw in the same file, which may be a moved line.
- `cleared`: every deciding result for that job is the PR's own `SUCCESS` on
  a verified checkout of its head. The step says where that `tree` stands. A
  pass on a tree that lacks the repair did not test the repair.

A main job counts as passed only when at least one saved attempt tested a
tree containing the repair and every saved attempt on a tree not shown to
lack the repair was a successful push to main, reruns included. An unplaced
main result is a gap and, unless it passed, withholds the main pass. The
main status selects the step for a stale head and one sentence of the
recurrence step. It never moves a PR to `cleared`, and no step proposes
rerunning an unchanged checkout.

Read `coverage` and `gaps` before any count. Gaps repeat those of the ranking
and add missing parents of any deciding result (a cleared one included),
unknown file identity, absent, failed, unplaced or partly saved main
results, heads with no deciding result, job names left with several
deciding results and contradictory attempt order. An empty `prs` list is a
negative result only when `coverage.complete` is true. `unmapped_prs` showed
the assertion but have no current head in the snapshot. Reports with gaps
exit 0. Malformed files, duplicate keys, conflicting or cyclic parent lists,
conflicting blob IDs, main rows that reuse a PR's run or job or name another
repository, and snapshot rows on `refs/heads/main` exit 2. So does a repair
or main result on a PR's synthetic merge, meaning a commit some snapshot row
tested whose saved parents in either file are that row's base and head.

### Compare with the public example and know the limits

The scenario follows the symptoms that issue #473 reports for
bigthonk/exograph#1449: a repair to one shared assertion, a passing main
run 52213769192 after it, and other PRs still failing at line 357. PR 1
above is a synthetic illustration consistent with those symptoms. This
repository holds no export from that example. The public description does
not give any PR's tested checkout or parents, so **0** of its PR heads were
classified here and none is shown to be stale. Recurrence, changed test,
corrected merge, missing parent and rebase are further synthetic cases that
no live record has confirmed.

- Ancestry follows commit IDs. A cherry-picked or squashed copy of the fix
  reads as lacking the repair, and a later revert still reads as containing
  it. File identity covers one path, so other files of a repair go unseen.
- Matching is exact. A moved line or reworded assertion leaves the group,
  and a PR whose failures all fall outside the snapshot is never listed.
- Across runs, completion time stands in for request order. A slow older
  run that finishes last is read as the latest. Job names are compared
  without their workflow, so split a snapshot where two workflows share a
  name.
- Main results carry no assertions. An unrelated main failure of the same
  job on a repaired tree, even one that passed on rerun, withholds the main
  pass until you scope the saved rows.
- The exporter attests completeness, checkout evidence and full parent
  lists. A truncated parent list can turn missing data into a false
  negative. The report cannot see base branches, required checks or
  approvals, and `cleared` covers only the jobs that showed this assertion,
  never the whole PR.
