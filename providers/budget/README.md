# Budget reservations for paid routes

A local ledger that sits beside [provider selection](../README.md). It holds the most an attempt could use before the attempt starts, and gives back the rest only when a final statement matches the recorded charges. Paid routes are off by default. Every amount, account and bill here is invented. Nothing starts a model, opens a connection or pays for anything.

From the repository root, with Python 3.9 or newer, run

```sh
python3 -m unittest discover -s examples/replay      # 4 tests, OK
python3 -m unittest discover -s providers/budget     # 60 tests, OK
python3 -m providers.budget.replay
```

The replay uses the [sample policy](fixtures/policy.json) and prints

```text
== disabled (simulated): Paid routes are off unless the policy turns them on.
  cash: paid_routes_disabled
  credit: paid_routes_disabled
== zero (simulated): Paid routes are on, but the cash limits are left at zero.
  cash: over_run_limit
== credit (simulated): An 80-cent credit covers one 50-cent hold. The next request does not become cash.
  first: reserved
  second: grant_exhausted
  cash committed: 0
  after expiry: grant_expired
== rollover (simulated): Settled January cash frees February. An uncertain January run does not.
  a settles at 45 of 50: settled
  b starts, January: {'committed': 95, 'monthly_limit': 120}
  c: over_monthly_limit
  b never reported back: uncertain, holding {'cash': 50}
  February: {'committed': 50, 'monthly_limit': 120}
  c: reserved
  d: over_monthly_limit
== partial (simulated): A partial charge keeps the whole hold until a final statement matches.
  finished: uncertain
  statement of 35, bills of 20: uncertain
  still held: {'cash': 50}
  statement of 35, bills of 35: settled
  charged: {'cash': 35}
== fallback (simulated): Claude's plan runs out and #10 may fall back to its API. Cash still needs its own choice.
  plan only: paused, funding_not_chosen
    API calls: 0
    cash committed: 0
  cash chosen: succeeded
    API calls: 1
    cash committed: 50
```

## Three kinds of funding

| Kind | Counted in | Limited by |
| --- | --- | --- |
| `cash` | US cents | Per-run and monthly limits |
| `credit` | US cents of one promotional grant | The grant's amount, expiry and eligible routes, plus its own per-run and monthly limits |
| `allowance` | The subscription's own unit, such as turns | The amount and expiry of one confirmed window |

Each keeps its own limits, and none is converted into another. Only the optional limit on one request, described below, adds cash and credits together. A proposal names one of them and a maximum. If it is refused, the answer is a reason and nothing else is tried, even when other funding is available.

The policy is a trusted operator file, like the one in #10. A paid attempt needs all of these.

- `allow_paid_routes: true`. This covers credits too, because a provider may charge cash once they run out.
- The route, with this funding listed under it and a maximum per attempt at least as large as the proposal's.
- Room under the per-run and monthly limits. A limit left out is zero.
- For a credit, an eligible route, enough left, and an expiry no earlier than the attempt's deadline.

Only an allowance can fund a subscription route, so paid overages cannot be configured. A grant never refills. After a confirmed reset or a new promotion, add a grant with a new name. Reusing a name keeps what was already used.

## Life of an attempt

| Call | Effect |
| --- | --- |
| `reserve(proposal)` | Holds the maximum. The same proposal again returns the same hold |
| `start(key)` | Checks the current policy again and says yes once. Run the client only after that |
| `cancel(key)` | Releases a hold that never started |
| `finish(key, reported_cents)` | Confirms that the client has stopped. The attempt is now `uncertain` |
| `charge(id, key, funding, amount)` | Records one billed charge. An exact repeat is ignored |
| `settle(key, totals)` | Closes a finished attempt if the final totals equal its charges, and returns `settled`. `{}` means nothing was charged |
| `review(key, version)` | A person looked at a flagged attempt. `version` comes from `attempt(key)`, and newer evidence voids the review |

`configure`, `advance`, `review`, `charge` and `settle` are for the operator or a trusted billing source, not for agents. The ledger does not authenticate its callers.

- **Concurrency.** Clients share one SQLite file on one machine. Each call takes the write lock before it reads a balance.
- **Retries.** A retry needs a new key and its own hold. Earlier attempts still count toward the run.
- **Crashes.** A hold that never started lapses at its deadline. One that did start becomes `uncertain` and keeps its full maximum. The deadline does not stop a process, so someone must check that it is gone and call `finish` before the attempt can settle.
- **Partial or unknown cost.** The full maximum stays held. A client's own cost report can raise the hold but cannot lower or settle it.
- **Surprises.** A charge for a known attempt is always recorded in full, even over a limit and whatever its size. If its funding source is unknown, it counts as cash until a policy names that source. A charge above the maximum, from other funding, after settlement or without a start flags the attempt. So does a client that reports a higher cost after settlement, a charge id used for two different charges, or a statement lower than an earlier one, which may be an old copy. A flag blocks its route and all paid work until someone calls `review`. Until then the attempt keeps its hold and cannot settle. Reviewing does not settle it or remove a charge.
- **Reused charge ids.** Bills that share an id but differ in amount, funding or attempt are all held, each once, and later charges add to them. The order does not matter for the hold. The first one counts as the charge that a final statement must match, and settling releases the others.
- **Months.** These are UTC calendar months. An attempt counts in full in each month from its reservation until it settles, and at least until its deadline, since any of them could be billed. Move the clock with `advance` before every other call, from one component, because it refuses to go back. Per-run limits do not reset.

## With provider selection

[guard.py](guard.py) wraps the #10 clients. The caller chooses the funding for each route before the run. When #10 falls back to a metered route with no funding chosen, or the ledger refuses, the client is not called. The wrapper returns `approval_required`, which #10 never treats as a reason to try another route, and puts the reason in `output`. A paused request needs a new request id to run again.

All attempts of one request share its `spend_cents`. #10 subtracts what each client reports, but the wrapper counts everything still held, so an unconfirmed cost of zero frees nothing. A direct caller can set the same limit with `request` and `request_cents` on a proposal. If proposals for one request disagree, the lowest limit counts, even from a refused one. The wrapper calls `finish` when the client returns, so a live client must stop its process first, also after a timeout. It does not move the clock during a request. It sets deadlines from the request's `total_seconds`, so a credit must last that long.

No shared file changes are proposed. A scheduler that uses `eligible_routes` could carry the chosen funding name beside each `metered_api` route, for example `{"route": "claude-api", "funding": "cash", "maximum": 50}`.

## Limits of this prototype

- It sees only what passes through it. Lower the amounts in the policy to account for other use of the same credits, plan or account.
- The caller supplies the run name and the clock. A new run name gets a new per-run limit, so the dispatcher must choose it. The monthly limit still applies.
- Amounts are whole cents in one currency. Round charges up. Refunds and taxes are not modeled. A charge for an unknown attempt raises an error, so take it off the monthly limit by hand.
- If a client reports a subscription charge without a readable amount, the attempt is flagged but no cash is held for it. Record the charge before calling `review`.
- Any delivery for an attempt voids a review in progress, even an exact repeat of a known charge. Review again with the new version.
- A repeat of a disputed charge flags the attempt again. So does a client report above 10^18 cents that the bills do not cover. It is stored as 10^18, so a repeat cannot be told from a higher one.
- `settle` refuses totals above 10^18 with an error and does not record them. An attempt with larger bills stays held for good.
- If the final statement agrees with the later of two bills that share an id, the attempt cannot settle on it and stays held.
- Removing the file removes the history. A new file refuses everything until it is configured, and any earlier spending has to be taken off the limits by hand.
- Totals are recomputed from all attempts on every call, which suits a replay and not a large history.
