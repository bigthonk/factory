# Offline capacity gate

Run from the repository root with Python 3.9 or newer. The simulation uses
fictional inputs and a fake clock. It never launches or preempts work.

```sh
python3 -m unittest discover -s examples/replay
python3 -m unittest discover -s scheduling/pressure
python3 -m scheduling.pressure.replay
```

Expect 4 and 14 tests respectively, both `OK`. The [replay](replay.py) prints

```text
0 search=host_pressure guide=admitted audit=admitted retry=admitted next=2
2 search=above_low next=4
4 search=cooldown next=6
6 search=cooldown next=8
8 search=admitted next=10
```

One build is running. Three lighter proposals take slots immediately. The
second build waits for host pressure to fall and stay low for four minutes.

## Local interface for the planner

Use one `Gate(Policy(cap=5))` across **all** repositories and providers in a
simulation. Call `gate.poll(now, sample, proposals)` with nondecreasing integer
minutes, even when there are no proposals. Pass eligible `Work(repo, key,
provider, kind)` rows in planner order. The result has one decision per row
(`work`, `admitted`, `reason`) and a shared absolute `next_evaluation` minute.

For a shadow pass, take the [planner's](../../dispatcher/README.md) assigned
issues, supply trusted route and kind metadata, and merge the queues in the
desired order. Keep the planner's claims for ownership and path checks.
Its capacity currently counts every claim. To preview all eligible work,
give it enough slots for claims plus queued tasks, then apply this global
gate. A deferred assignment may already have displaced another task on
scope or budget. Replanning and shared schema changes are outside this example.

- A `Snapshot` covers the whole fleet at one `observed` minute. Supply tuples
  of `running` and `reserved` work, plus `claims` as (repo, key) pairs.
  Give every attempt a fresh (repo, key), including build retries, reviews
  and recovery on the same issue. Reusing a key lets a delayed observation
  of an old attempt take over the new hold. Keep the key, provider and
  kind fixed throughout each attempt.
- Claims alone prevent duplicate proposals (`already_claimed`) and consume
  zero slots. A running process, reservation or local hold consumes one
  (`already_occupied`), including when the same job appears in multiple lists.
  A different provider cannot take that job again.
- Each `admitted` proposal holds a slot immediately. Concurrent calls serialize
  in lock order. Use one batch for reproducible tie breaking. Call
  `gate.cancel(work)` once if work is abandoned or finishes before it appears
  in a snapshot. Once a valid sample reports it running or reserved,
  the snapshot takes over and omission from
  a later valid sample releases it. Supply complete snapshots and ordered
  cancellations. Holds have no automatic timeout or cross-process persistence.
- `global_cap` stops every kind when full. By default keep one slot each for
  `review` and `recovery` (`review_slots`, `recovery_slots`). Each kind fills
  its own reserve first and can then use general slots. `reserved_slots`
  protects unfilled reserves from other work. If existing work leaves too
  few slots to cover both, eligible reserved work gets them in proposal order.

## Pressure and time

| Snapshot and policy field | Measure | Default low | Default high | High reason |
| --- | --- | ---: | ---: | --- |
| host_percent | Host utilization in percent | 60 | 85 | host_pressure |
| ci_wait | Oldest CI wait in minutes | 3 | 10 | ci_pressure |
| pending_reviews | Reviews waiting | 1 | 4 | review_pressure |

Set each band with `Threshold(low, high)`. A new gate starts open.
Any accepted reading at or above high blocks new `build` work. If several
signals are high, the first one in table order supplies the pressure reason.
`light`, `review` and `recovery` still need free
capacity. Between thresholds the gate retains its state. After overload,
all readings must be at or below low for `cooldown` minutes (default 4).
A reading above low (`above_low` or a high reason), invalid sample or gap
longer than `max_age` restarts that wait. After an invalid sample, recovery
requires low readings observed at or after the failed poll's minute.
Only observation time advances `cooldown`. Repeated polls cannot establish recovery.

A `stale_sample` (age greater than `max_age`, default 3), `future_sample`
or `older_sample` than the last accepted reading defers every proposal.
Reuse the identical snapshot, including row order, within a timestamp.
A changed snapshot (`conflicting_sample`) requires a newer observation.
The gate checks for inconsistent work under one key within a snapshot
or against a local hold (`conflicting_work`). Callers must ensure consistency
across successive snapshots. If a route changed, cancel the abandoned local
hold before reporting its replacement in a newer snapshot.
These failures keep holds, discard the sample's readings, reset any cooldown
in progress and request a retry in one minute. Malformed values such as
negative counts or a backwards simulation clock raise `ValueError`.

Otherwise poll after `poll_interval` minutes (default 2), sooner if the
sample reaches its age limit or cooldown is due. The next evaluation is
always at least one minute ahead. It requests fresh evidence and never
guarantees admission.
