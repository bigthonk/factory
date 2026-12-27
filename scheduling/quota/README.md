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

## Can other routes relieve a provider hold?

Run this read-only report from the repository root. The default replay
uses fictional data. To inspect and replay the local input format, run

```sh
python3 -m scheduling.quota.alternatives
(
  set -eu
  sample="$(mktemp)"
  trap 'rm "$sample"' EXIT
  python3 -m scheduling.quota.alternatives --example > "$sample"
  python3 -m scheduling.quota.alternatives --snapshot "$sample" --minute 60
)
```

At minute 60 the weekly pool has zero turns. Of five affected jobs, one
is claimed and four are unclaimed. One is pinned. Three have a permitted
alternative, but one relies on a six-minute-old reading. **Two fit
individually and one can start**. Claude and Gemini share three turns.
An existing reservation takes one and the build floor protects one for
review. See `capacity.build.shared` and the `shared_capacity` reason for
the second job. The result is partial until the stale pool is refreshed.

### Prepare one authorized export

Before the next planning pass, use the same ready work, verified policy
and pressure export as [reviewer reserve](../reviewer_reserve/). Run the
command with the current minute supplied independently. The envelope
below is local to this report. Keep private snapshots and output outside
the checkout. Combine only information the reader is authorized to see
together. Output includes job, route and pool IDs. Use opaque labels.

- Supply `minute`, `policy`, `pressure`, `builds` and `reviews` in the
  [existing format](../reviewer_reserve/README.md#try-a-snapshot).
  Include every pending review. Carry active claims from the
  [queue export](../../integrations/queue_export/) into `pressure.claims`
  as exact repository and issue pairs, including leases and open changes.
  Include all running and reserved attempts. Use canonical identities
  throughout. Keep approval, path compatibility, budgets and cooldowns
  upstream. Supply mutually compatible ready work.
- Set `held_provider` to the provider under investigation. Map every
  affected `repo#key` to its explicit pin in `pins` (true for pinned,
  false for flexible, null for unknown). Include only affected builds.
  Reviews outside this map still compete for capacity and do not count
  toward relief. The producer must verify which jobs the hold covers.
- Each job's `offers` contains current, role-specific
  [provider eligibility handoffs](../../providers/README.md) for that
  request, one per independently authorized policy. Never copy fallback
  lists or infer permission from a healthy pool. Verify model, permissions,
  included use, disabled overages and independent reviewer identity
  upstream. Only subscription selections on another provider qualify.
  Reviews require a known `author` provider and exclude it. The first
  eligible selection per provider suffices.
- Replace provider windows with `provider_pools` (provider to physical
  pool ID) and `pools`. Map aliases to the same pool. Each pool has
  `workers`, `remaining` included turns, `review_reserve` in turns,
  `observed` and a nullable `reset` minute. Supply limits after outside
  use and settled charges, **before** the listed running and reserved
  work. Each such attempt consumes one worker and one turn, once even
  during handover. Claims alone exclude issues without implying usage.
  Use one effective pool per provider covering every applicable limit.
  Multiple accounts with incompatible windows and variable demand are
  outside this estimate.

### Interpret the evidence

A fresh zero balance confirms the hold. A positive balance returns
`not_exhausted`. Missing or stale evidence for the hold, incomplete
ownership or a review count mismatch yields `unknown` with null counts.
Supply null for unavailable exports and empty collections for confirmed
absence. The export minute must match now, pressure can be up to three
minutes old and quota up to five. Future readings and elapsed resets
cannot establish capacity. Invalid structure or duplicate JSON fields
exit 2. Reports exit 0.

Counts cover distinct unclaimed, unoccupied targets. `permitted` measures
policy eligibility before capacity checks. `unknown_quota` counts jobs
with an uncertain option, even if another route works. Check each job's
`unknown`, `excluded` and `options` before interpreting a zero.
A `partial` result counts only confirmed possibilities. A missing author
or other unresolved review evidence with no placement holds builds.

Within each role, the report matches jobs to pool seats, moving earlier
jobs to other eligible pools when needed. It checks fleet pressure and
protected review and recovery slots with a temporary gate. Reviews go
first in readiness order. Builds follow in export order and must still
leave the pool review floor intact. `individually_feasible` tests each
job before competition within its role. `simultaneous` counts target
placements in the combined batch. The two capacity tables show successive
views of the same balances. Do not add them. Review priority can reduce
total starts. This single snapshot cannot verify historical refills,
detect silent omissions or predict contention after export. It makes no
claims, provider calls, policy changes or dispatch decisions.
