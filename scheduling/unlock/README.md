# Break scheduling ties by downstream work

Run from the repository root with Python 3.9 or newer. All inputs are
synthetic. The preview starts no workers and needs no network or accounts.

```sh
python3 -m unittest discover -s examples/replay
python3 -m unittest discover -s dispatcher
python3 -m unittest discover -s scheduling/unlock
python3 -m scheduling.unlock.replay
```

Expect 4, 17 and 24 tests respectively, all `OK`, then

```text
Synthetic completion times (minutes)
issue          FIFO  unlock  delay
demo/ship#1      14      12     -2
demo/docs#1       6       6     +0
demo/docs#2       6       9     +3
```

In [this release](replay.py), two workers each take one task at a time.
The queue contains a three-minute base change, two parallel branches (four
and two minutes), a one-minute milestone that needs both branches, and
two unrelated six-minute docs tasks. Both policies
replan at completions and carry forward `next_waited`. All priorities are
equal, so the stock dispatcher's longest ready wait gives FIFO, with issue ID
breaking simultaneous arrivals. FIFO starts both docs tasks first. Scoring
starts the base alongside one docs task. The older second docs task gets
the next slot at minute three. Delay is the change in finish time relative
to FIFO. This example measures one tradeoff and makes no general speed claim.

## Local preview

Call `scheduling.unlock.planner.plan(snapshot, minutes)` with a
[dispatcher snapshot](../../dispatcher/README.md) and an optional map of
issue IDs to positive integer durations (default one minute each). Each ID
in the map must be queued, claimed or completed in the snapshot. Budget
`estimate` stays separate. Use the same exact ID everywhere, including
the repository, such as `demo/lib#1`. Paths remain in one dispatcher
namespace. Prefix scopes consistently by repository for independent trees.

The result adds `scores` to the dry-run plan. Each unclaimed task whose
prerequisites are complete gets a score, even if resources will defer it.
For the base above, the entry is `{"dependents": 3, "critical_minutes": 8}`.

- Count distinct reachable, unclaimed queued dependents once per root, including
  joins with other prerequisites. Exclude missing links, cycles and all
  work depending on them. Assume active claims eventually finish. Only
  completed issues satisfy prerequisites on this pass.
- Estimate the longest chain in minutes starting at the candidate, including
  its own duration. Parallel branches contribute their maximum. The estimate
  ignores resource waits and time on other prerequisite chains.
- Keep effective priority and longest wait first. For ties below `patience`,
  prefer more dependents, then a longer chain if there are dependents,
  then lexical ID. At or above `patience`, retain the dispatcher's ID order
  so tied path reservations keep precedence.

The local adapter encodes that order in temporary priorities on a copy,
offsetting the dispatcher's age promotion. The existing planner checks
dependencies, claims, waiting-task reservations, path conflicts, capacity and
budget and supplies deferral reasons. Reported priorities use the original
values and normal promotions. No shared interface or live dispatch changes.

## Preview work with independent review

From the repository root run `python3 -m scheduling.unlock.review_replay`.
The [fixture](review_replay.py) compares the same two repositories, one
build slot held through review, and three one-minute passes.

| Policy | Starts at minutes 10, 11, 12 | Verified by end of 12 | Oldest still waiting |
| --- | --- | ---: | --- |
| Critical path | lib#1, idle, idle | 1 | demo/docs#1, 3 min |
| Review aware | docs#1, idle, lib#1 | 2 | demo/docs#2, 2 min |

At minute 10, lib#1 unlocks two tasks and docs#1 unlocks one. The joint
task lib#9 earns no credit because its other prerequisite lib#8 failed
and left the queue without verification. The library reviewer has zero
slots. The baseline ties up its worker waiting for review. The other
policy can deliver docs#1 immediately with the free docs reviewer.
Minute 11 reports an old free slot, so the review-aware pass waits for
fresh data. The library reviewer returns at minute 12. Both runs count
only distinct started issues with simulated review service and explicit
verification. Wait runs from first dependency readiness through the end
of the pass, including pending review. Ties use issue ID. This short
trace makes no prediction about live throughput.

### From the existing workflow

Keep the dispatcher snapshot and durations above. To opt in, call
`plan(snapshot, minutes, review=export, minute=now)` before committing
any assignments. Omitting both keywords preserves the original result.
Use the [fixture's evidence function](review_replay.py) as a local example
of the six export fields.

- `observed` is the oldest observation minute across the export. Supply
  the current minute separately. Null, future or over five minutes old
  yields `snapshot_unknown` and no proposals.
- `queue` maps exact queued IDs to `approved`, `held`, `failed` or null.
  Only approved tasks compete and earn downstream credit. Only dispatcher
  `completed` IDs satisfy dependencies. Pass active workers in `claims`.
  Include open changes in `prs` using the same claim shape, one per issue,
  even outside the queue. Their scopes add to existing claims without
  consuming another worker. Ownership protects paths even when the queued
  work is held, failed or unknown. Those branches earn no credit. Owners
  outside the queue are assumed to finish eventually for scoring. Prefix
  **all** paths by repository as above.
- `builds` and `reviews` map queued IDs to one current
  [eligible_routes handoff](../../providers/README.md) each. Bind request
  IDs to `build:demo/lib#1` and `review:demo/lib#1` respectively for lib#1.
  Use a trusted workspace-write build request and a read-only findings
  request excluding all author providers. The preview rechecks different
  selected providers and subscription access. It never tries alternatives.
- `free` maps each review provider to a whole count of idle, included
  reviews after outside commitments. Zero means busy. A missing or null
  count, disposition or handoff means unknown. Pauses for unavailable
  quota observations or unconfirmed overage settings also mean unknown.
  Other pauses and metered routes are denials. Malformed structures and
  mismatched request IDs raise `ValueError`.

`ranking` shows the order before resource checks. Read `deferred` reasons
alongside `scores` to see why a later proposal fits. Each assignment names
the builder and reviewer and uses one review slot across repositories.
A zero-capacity dispatcher pass supplies dependency and claim checks.
The preview reapplies budget, slot and path checks in order as it places
covered work. Carry forward `next_waited` after each actual pass. Approved,
ready tasks waiting for review still age and hold paths at `patience`.
An indefinite refusal can therefore block overlapping work until resolved.

Combine only repositories the caller may read together. Keep exports and
results within that boundary. Never infer ownership or permission from
issue text. Withhold the preview if ownership is incomplete. The caller
must authenticate evidence, check permissions, models, overage settings
and build capacity upstream, and provide disjoint build and review pools.
The handoff omits those checks' inputs. This greedy preview neither reserves
capacity nor guarantees future availability. Recheck before dispatch and
review. It starts nothing and grants no approval.
