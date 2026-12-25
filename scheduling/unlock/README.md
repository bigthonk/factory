# Break scheduling ties by downstream work

Run from the repository root with Python 3.9 or newer. All inputs are
synthetic. The preview starts no workers and needs no network or accounts.

```sh
python3 -m unittest discover -s examples/replay
python3 -m unittest discover -s dispatcher
python3 -m unittest discover -s scheduling/unlock
python3 -m scheduling.unlock.replay
```

Expect 4, 17 and 12 tests respectively, all `OK`, then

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
