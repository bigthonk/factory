# Can an investigation continue after a reset?

Run from the repository root with Python 3.9 or newer. The examples use the
[exploration scheduler](../README.md), synthetic clocks and disposable
ledgers. They make no provider calls, payments or submissions.

```sh
(
  set -eu
  export HOME="$(mktemp -d)" PYTHONDONTWRITEBYTECODE=1
  trap 'rmdir "$HOME"' EXIT
  python3 -m unittest discover -s examples/replay
  python3 -m unittest discover -s scheduling/exploration
  python3 -m unittest discover -s scheduling/exploration/reset_replay -v
  python3 -m scheduling.exploration.reset_replay
)
```

The last command emits one JSON comparison per line. Each runs the same
outside observations with exploration off and with the stated allocation.
The investigation needs two one-minute steps, starting at minute 299.
The first holds three tokens and uses two. The retry holds three and uses one.

| Simulation | Policy | What happens at minute 300 | Total experiment tokens |
| --- | --- | --- | ---: |
| early | spare-only | Five-hour refill confirmed, new demand rate unknown | 2 |
| late | spare-only | Retry fits before the reset at 301 | 3 |
| unconfirmed | reserved | No reading, retry withheld | 2 |
| allocated | reserved | Confirmed refill and enough headroom for retry | 3 |
| mid_slice | spare-only | Priority demand blocks retry | 2 |
| weekly_burst | reserved | Weekly balance falls to two after local usage, one below reserve | 2 |

In `mid_slice` a build arriving 15 seconds into the first step waits
45 seconds for the only general slot, versus zero with exploration off.
A review arriving instead waits zero in either run. In `weekly_burst`
the five-hour balance recovers but the build cannot leave two weekly
tokens for review even at the next poll. With exploration off, four
weekly tokens remain and either proposal fits.

## Replay an authorized synthetic trace

1. Keep selection, approval, project access, readable evidence, ownership
   and the [repeat check](../../../experiments/repeat_guard) upstream.
   Only pass an unchanged approved candidate envelope for the fixture's
   `blue` project and `codex` subscription route. For
   [proposal intake](../../../experiments/proposal_intake), use
   `decision.candidate.envelope` only after a `candidate` decision and
   the other checks. The intake example permits just one attempt, so
   it checkpoints even with six minutes available. Revalidate permission
   before each use. Keep inputs and reports within the same authorized
   audience. The replay cannot authenticate them or resolve references.
2. Follow [the examples](__main__.py). Supply consecutive
   `Tick(minute, rows, held, priority)` entries on the
   [Runway clock](../../runway/README.md). Use a tuple of timestamped
   allowance rows in tokens for both `shared` windows, after **outside**
   use only. Supply outstanding outside holds separately, including zero,
   and a boolean for priority demand. Use `()` for missing readings and
   `None` for unknown holds or demand. Malformed inputs can raise.
3. Call [compare](replay.py) with those ticks, a first offer minute
   `start`, the `envelope` and a trusted scheduler `allocation` (default
   off). Earlier polls warm up the forecast. The last poll only settles.
   Every intervening minute offers one interruptible step, subject to
   request, attempt, route, grant and allocation limits. Waiting consumes
   no worker time. Choose `spare-only` for projected surplus within three
   minutes of either reset. Choose `reserved` only for a deliberate
   earmark within the included grant. It can skip the burn forecast,
   but still needs verified balances above both margins and holds.
   Neither a new window nor a pause renews the allocation or changes mode.
4. Optionally set `arrival` to an absolute second strictly inside an offer
   minute. The scheduler latches demand through the next boundary. We
   independently probe a one-token build and a two-token review against
   the pressure gate and quota planner at arrival and that boundary.
   Probes cancel immediately. They model alternatives, never consume
   quota, and assume unchanged observations within the minute. Supply
   continued demand and any subsequent outside use in later ticks.
   A null wait means unknown evidence or no admission observed by release.
   Check the two statuses to distinguish them.

## Reading the result

Each trace shows post-claim balances. `remaining` includes settled local
debits within that window. Subtract active maximum holds (`committed`)
and outside holds to get `free`. The current `shortfall` is the positive
part of the combined reserve (one build plus two review tokens) minus
free. Compare the two arms at the same minute. A null window or shortfall
means missing evidence. Never sum overlapping shortfalls or balances.
Count only settled attempts once in the overall totals. For example,
`allocated` closes with seven five-hour and nine weekly tokens because
only the second debit falls in the new short window.

A reset time alone never grants capacity. Runway requires confirmation
on its fixed cadence. Early and late are different initial schedules.
Moving an announced reset mid-window invalidates the reading. The replay
assumes an otherwise idle host and the existing synthetic budget fixture.
It measures admission opportunities under identical outside demand,
without simulating queue service, future bursts, continuous jobs across
a boundary or live billing. An unstarted job, unknown reading or checkpoint
supplies no experiment result. Only a completed synthetic retry can
support or refute the fixture's hypothesis.
