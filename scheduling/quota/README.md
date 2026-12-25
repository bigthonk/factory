# Quota planning replay

Run the deterministic simulation from the repository root with Python 3.9 or newer.

```sh
python3 -m scheduling.quota.replay
```

All providers, permissions, units, allowances and events are fictional. The replay
prints JSON with the decisions and these expected simulated results.

| Policy | Completed | Deferrals | Unused shared turns | Unused solo requests | Unused other jobs | Budget violations |
| --- | ---: | ---: | ---: | ---: | ---: | ---: |
| Fixed | 5 | 7 | 4 | 10 | 0 | 0 |
| Planned | 7 | 4 | 4 | 7 | 0 | 0 |

Both finish `build`, `fix`, `lint`, `next` and `review`. The fixed baseline
tries only the first offered route and skips optional work. Both policies obey
the same limits. The planner can also place `check` on its explicitly offered
Claude route and fit the approved `extra` regression before reset. It defers the
optional Gemini review to preserve the final two shared turns for a fix and a
review of the earlier build. No work is generated when the input is empty.

[The fixture](replay.py) repeats the initial poll with live holds, cancels one
unused proposal, exhausts the shared pool, waits through reset, observes a
refill and encounters a stale Grok signal. A deferral counts each unsuccessful
offer of a task per poll, excluding duplicate holds. Completions count distinct
settled tasks. Unused capacity includes reserves and sums the last verified
balances before expiry and at the end, separately by pool and unit. The audit
counts proposals exceeding the fixture's window allowance or requesting
non-included billing or extra spend. These are examples on one workload.

## Local contract

- Use one in-memory `Planner` for a simulation. `poll(minute, tasks, signals)`
  takes a nondecreasing fake clock, eligible tasks and the current observations
  for all pools. It returns explained decisions and records proposal holds only.
  No dispatch, provider client, network or shared configuration is involved.
- Trusted inputs supply a map of permitted included routes to pool names and
  each task's ordered, explicitly authorized offers. A route names one fixed
  provider/model choice. A pinned task has one offer. API routes, overages
  and any nonzero additional cost are disallowed. Upstream eligibility covers
  reviewer independence. Dependencies name tasks completed in this simulation.
- A pool scopes one unit, worker limit and two allowance reserves. Repository
  shares cap concurrent proposals across pools, with zero slots by default.
  Foreground tasks go first, then backlog, each by ascending priority number
  and task key. The planner chooses the feasible route with the most whole
  copies of that task affordable above reserves, breaking ties in offer order.
  This greedy policy does not optimize future arrivals.
- Ordinary builds protect the review reserve. Foreground reviews can use it.
  Approved backlog reviews and regressions must leave both the review and
  priority reserves intact and have a known reset within three minutes.
  Reserves apply to allowance. Worker slots reopen on settlement or expiry.
- A `Signal` reports remaining included allowance **after outside use and
  before local usage and holds**. This synthetic convention avoids counting
  local usage twice. Never derive an entitlement from usage. Each pool needs
  agreeing observations no more than five minutes old. Reports may differ
  in time. The newest agreeing report sets the observation time. Missing,
  future, expired, invalid or conflicting data prevents new proposals and
  cannot establish a reset. Readings cannot backdate a refill or overwrite
  an earlier verified balance. After a rejected batch, all readings must be
  newer than its latest usable timestamp, even if another report lacked a
  date. A known reset cannot move within a window. Allowance cannot increase
  until a fresh observation at or after that boundary. With no known reset,
  ordinary work can use verified remaining capacity but no refill is assumed.
- Polls and settlements serialize within one planner. Use stable unique task
  keys and settle the current hold once. `settle(key)` consumes the proposed
  amount at the latest poll minute. `settle(key, cancelled=True)` releases
  an unused hold and allows a retry. The example assumes ordered settlement
  events and no partial charges.
- Optional proposals remain unstarted until settlement. They expire before
  ranking if the pool becomes unknown, its allowance changes or it resets.
  `planner.expired` lists the keys released by the latest poll. An expired
  task needs a new proposal before it can settle. Offering it again in the
  same poll subjects it to the new window's limits after foreground work.
  Foreground holds survive reset. If the verified allowance falls below
  committed holds and usage, `unused()` shows a negative balance and the
  pool cannot fund new proposals.

Run the offline checks from the same directory.

```sh
python3 -m unittest discover -s examples/replay
python3 -m unittest discover -s scheduling/quota
```
