# Forecasting included quota

From the repository root, run these offline checks with Python 3.9 or newer.

```sh
python3 -m unittest discover -s examples/replay
python3 -m unittest discover -s scheduling/runway
python3 -m scheduling.runway.replay
```

Expect 4 and 18 passing tests respectively, then this synthetic trace.

```text
297 propose build (priority 1, chose codex (codex: 3 task(s) fit above reserve))
297 defer regression (gemini: 5h forecast protects reserve)
burst reserve in 3 min, reset in 3 min (at reset), committed=2
298 propose review (priority 1, chose gemini (gemini: 1 task(s) fit above reserve))
299 defer regression (gemini: insufficient allowance)
burst (turns) forecast=3 unused=0 absolute_error=3
300 defer regression (gemini: unknown (5h: invalid or conflicting signals))
301 confirmed refill, free=10
597 propose regression (priority 2, chose gemini (gemini: 3 task(s) fit after projected demand))
idle (turns) forecast=8 unused=8 absolute_error=0
600 weekly free=18
```

At minute 297 the two-turn build leaves six free turns. At one outside
turn per minute the pool would reach its three-turn reserve exactly at
reset. Outside use accelerates and a dependent review consumes the last
turn. At minute 597 both observed rates are zero, so an approved regression
fits. Each score compares a forecast made **after** proposals with the
closing five-hour balance after settlements. The fixture has no further
activity from the final reading to expiry. Error is absolute difference in
turns and includes subsequent work. Weekly capacity overlaps both windows.
The replay ends before weekly expiry, so it reports the weekly balance
without scoring the weekly forecast.

## Local contract

- Use one `Runway` per simulation. [The example](replay.py) calls
  `poll(minute, eligible_tasks, snapshots)` and `settle(key, cancelled=False)`
  on a [quota planner](../quota/README.md) subclass. It reuses the planner's
  serialized ranking, holds, settlement, dependency and route checks. Trusted
  inputs define pool membership, eligible foreground work and authorized offers.
  Nothing runs or spends money.
- Supply a complete poll of [quota snapshots](../../metrics/usage/README.md)
  from trusted synthetic sources. Minute zero is 2026-01-01 00:00 UTC.
  For `allowance` add a local `window` of `5h` or `week` as in `samples()`.
  Both need whole minutes, a confirmed next reset on a fixed cadence
  (300 or 10080 minutes) and the same whole task units. Percentages with
  different denominators cannot be combined. Missing, conflicting, expired
  or stale readings (over five minutes by default) block new proposals.
  An allowance with no pool blocks all pools. Malformed #7 records raise
  before polling. A timer never creates capacity.
- As in #14, report the balance after **outside** use only. One local
  completion debits both windows containing its settlement minute. A hold
  counts once against each until cancellation or settlement, even across
  resets. Optional holds expire on uncertainty or a change to either
  backing balance or reset. `unused()` gives the smaller signed free
  balance per pool, or `None` if either limit is unknown.
- `other_funding(pool)` keeps #7 reports separate. In this example `credits`
  denotes linked credits and `api` denotes metered overflow. Neither can
  fund proposals, even when fresh. Unknown balances retain null usable amounts.
- `forecast(pool)` returns each window's forecast or `None`. Outside burn
  is the drop between the last two distinct verified observation times
  in that window divided by elapsed minutes. Gaps longer than the freshness
  limit leave the rate unknown. The projection extends that rate from
  observation through reset, rounds demand up and assumes all holds settle.
  Depletion measures minutes from now until both reserves together are
  reached. A zero rate above reserve is idle. This simple extrapolation
  can miss bursts and overstate sustained weekly demand. For example, a
  single outside turn in the latest minute projects 9,783 turns over the
  rest of the week at minute 297. That can block backlog until the rate
  drops or the weekly reset approaches.
- Foreground work uses verified balances and #14 reserves. Builds leave
  the review margin, and reviews may use it. Backlog requires an approved
  review or regression within three minutes of either reset. Both windows
  must cover the proposal, projected outside demand and both margins.
  An empty queue stays idle.
