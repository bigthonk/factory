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
