# Check runway forecasts at observed resets

Run from the repository root with Python 3.9 or newer. Everything runs
offline. The [example](replay.py) prints a JSON report for synthetic polls.

```sh
python3 -m unittest discover -s examples/replay
python3 -m unittest discover -s scheduling/runway
python3 -m unittest discover -s scheduling/calibration
python3 -m scheduling.calibration.replay
```

## Reading the example

The first two five-hour windows overestimate by 2 and 1 turns. Freeze a
two-turn discount at minute 601. Here is what happens on later windows.

| Reset minute | Limit | Runway forecast | Unused | Signed error | Below 3-turn reserve |
| ---: | --- | ---: | ---: | ---: | --- |
| 900 | 5h | 4 | 2 | +2 | yes |
| 1200 | 5h | 2 | 8 | −6 | no |
| 1500 | 5h | stale | 10 | unknown | no |
| 1200 | week | 41 | 47 | −6 | no |

Concurrent claims at minute 897 leave two proposals. A burst consumes
two more turns. A later hold settles exactly at 900, so its debit belongs
to the next five-hour window and the same week. At 1197 a forecast veto
defers one approved regression that could have fit both observed margins.

For the two comparable held-out five-hour windows, mean absolute error
is 4 turns both before and after the discount. The current forecast misses
one reserve violation. The discount flags it, but worsens the idle forecast
from 2 to 0. This changes no outcomes. The weekly series has no training
resets and gets no discount.

## Replay an existing workflow

Use [backtest](backtest.py) in place of the loop in the
[Runway example](../runway/replay.py). Supply data in memory from one
authorized, sanitized trace. Only use synthetic examples in this repository.

```python
from scheduling.calibration.backtest import Poll, Window, backtest
from scheduling.runway.replay import samples, simulation

policy = simulation()
polls = [Poll(m, samples(m, 8, 20)) for m in (296, 297, 299)]
polls.append(Poll(300, samples(300, 10, 20, reset=600)))
report = backtest(polls, [Window("shared", "5h", 300)], holdout=297,
                  pools=policy.pools, permitted=policy.permitted,
                  repo_slots=policy.repo_slots)
assert report["windows"][0]["error"] == 0
```

- Use the trusted pool, route and repository maps from the original
  [quota policy](../quota/README.md). Replay starts empty. Include the
  history of all local charges and holds affecting the requested windows.
  Supply expected `Window(pool, name, reset)` entries even for missing
  observations. Names are `5h` and `week`. Times use Runway minutes since
  2026-01-01 00:00 UTC. Use one fixed cadence per pool and limit.
- Make one `Poll(minute, snapshots, tasks, completed, cancelled)` per
  minute with events, in strictly increasing order. Combine simultaneous
  claims in the tuple of eligible `Task` objects. Use stable keys. The two
  settlement tuples contain keys for that minute, after proposals. Runway
  debits the selected offer amount once at completion. Cancellations release
  unused holds. A settlement without a current proposal fails the replay.
  Only traces following Runway's decisions and full-charge convention are
  comparable. An omitted settlement cannot be inferred.
- Pass complete [quota snapshots](../../metrics/usage/README.md) plus
  Runway's `window`. The balance includes outside use only. Feeding net
  balances would double count local work. Keep pool, unit and optional
  `plan` labels anonymous. These labels and provider names appear in the
  report. No raw snapshots, task keys or source fields are exported.
  Included snapshots must name a permitted provider. A mismatched pool
  fails replay. An allowance snapshot with no pool blocks all pools at
  that poll, as in Runway. Unscoped or unclassified allowances count as
  unverified evidence for affected limits.
  API and credit balances never fund work. Shared routes have one balance and
  separate provider completion totals. Never sum overlapping limits.
- Two optional local snapshot fields describe the allowance. Use
  `cadence="rolling"` for sliding limits and a consistent short `plan`
  label per plan version. An omitted or null plan means an unlabeled plan.
  An omitted or null cadence defaults to `fixed`. Rolling
  periods, moving resets and changes of plan inside a window are excluded.
  A new plan at a boundary gets its own history. Old and future-dated
  observations cannot label the new period. An undated rolling snapshot
  conservatively excludes the period in which it arrives. Undeclared plan changes
  cannot reliably be identified from balance changes alone.

## Measurement and limits

Sample Runway's `projected_unused` after proposals three minutes before
each reset. It includes all holds. Use the final minute's exact observation
after settlements, assuming no more activity before expiry. Require a fresh
observation exactly at the boundary showing the next reset. Elapsed time
alone never confirms a reset. Unused is the nonnegative remaining balance
including reserves, without subtracting unsettled holds. Signed error is
forecast minus unused. An overestimate is its positive part. A reserve
violation here means the signed closing balance fell below the combined
priority and review margin. Foreground work can legitimately use that margin.

Gap fields explain unavailable comparisons. Null metrics mean unknown. A
window without observations stays in the report without generating a plan
recommendation. Only forecasts issued at or after `holdout` enter test
metrics. Only resets confirmed strictly before it train the recommendation.
Straddling samples stay visible. For each pool, window and plan, report the
training sample count and observed signed error range. This range is descriptive,
with no confidence guarantee. With two or more samples, subtract the worst
observed overestimate from the projection, flooring at zero. Compare both
forecasts on identical held-out samples. A miss predicts at least the reserve
when the observed balance falls below it. This is advice only. The replay
does not change routing, budgets or accounts.

Count only single-offer backlog deferrals with an explicit Runway forecast
veto. Each poll is an independent opportunity. A premature deferral means
one immediate extra settlement would have left both reserves intact at
every recorded poll through each respective reset, with no retry accepted
before the first expiry. Both confirmed windows are required. An intervening
gap leaves the result unknown unless another poll rules out a fit or shows
an accepted retry. The count is null without
resolved cases. This hindsight check holds later work fixed. It cannot
prove execution time, infer activity between polls or add up simultaneous
opportunities into spendable capacity.
