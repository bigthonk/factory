# Preview independent review capacity

From the repository root with Python 3.9 or newer, run

```sh
python3 -m scheduling.reviewer_reserve
python3 -m scheduling.reviewer_reserve --example mixed-repository
python3 -m scheduling.reviewer_reserve --replay
python3 -m unittest discover -s examples/replay
python3 -m unittest discover -s scheduling/reviewer_reserve
```

The first command shows why a generic review slot can stay empty. The
author cannot review the change and each proposed Codex build would take
the last independent reviewer. The plan defers those builds, assigns the
oldest review and leaves the other two waiting. All examples are synthetic.
The command only reads local data and prints JSON. It never dispatches,
changes a budget, calls a provider or approves a change.

## Try a snapshot

Export a [fixture](replay.py), edit the fictional inputs and rerun the plan.

```sh
sample="$(mktemp)"
python3 -c 'import json; from scheduling.reviewer_reserve.replay import fixture; print(json.dumps(fixture("scarce"), indent=2))' > "$sample"
python3 -m scheduling.reviewer_reserve --snapshot "$sample"
rm "$sample"
```

For a shadow pass, combine ready [dispatcher](../../dispatcher) proposals
and waiting reviews across repositories at one integer `minute`. Keep the
existing ownership, path, approval and budget checks upstream. Supply only
trusted, authorized data. This local projection cannot authenticate a
snapshot. Keep real inputs outside the checkout.

- `policy` supplies the global cap and reserves to the [pressure gate](../pressure).
  `pressure` is its complete Snapshot, with Work objects for running and
  reserved attempts and pairs for claims. Use a fresh key per attempt.
  A pending review count different from the supplied queue stops builds.
  Each preview starts a new gate with default pressure thresholds. Withhold
  builds upstream during any cooldown or when the queue is stale.
- `builds` are in proposal order. `reviews` add the originating provider as
  `author`. Each job has a repository, key, ready minute and `offers`.
  Set the provider request ID to `repo#key` (neither part contains `#`).
  Supply one current [eligible_routes](../../providers/README.md) handoff per
  independently authorized policy for that job. Use read-only findings
  requests excluding the author for review. The producer must verify
  permissions, capabilities, model, included use and overages before export.
  Never expand fallback lists into offers. Only a selected subscription
  route can qualify. The planner rechecks provider independence and pools
  routes on the same provider, keeping the first eligible route.
- `windows` maps each provider to idle workers and remaining included turns
  net of commitments, with a common observation minute per row and an
  optional reset time (`null` if unknown). Supply one effective window
  covering all applicable limits per provider. A start needs one of each.
  The [quota balance](../quota) rejects missing, future, expired or over
  five minute old readings. A reset timer cannot replenish a balance.
  The caller must reconcile history, shared pools, concurrent holds and
  fresh refills across snapshots. Providers are independent pools here.
- Use `null` for missing author, offers, idle, remaining or observed window
  data. An absent provider row or an invalid reading such as a negative
  count or a boolean also means unknown. Unknown options never count
  toward coverage. Other verified options remain usable. If a gate-eligible review
  with missing evidence has no confirmed assignment, defer builds across
  the fleet (`unknown_review_coverage`) until the evidence is refreshed.
  This conservative rule can leave unrelated workers idle. With no
  usable option, refresh missing evidence, wait for known busy or exhausted
  capacity, or seek manual independent review if no route qualifies (including
  an explicit empty offer list). Structural errors and mismatched request IDs
  exit with status 2. Gate refusals take precedence even without a route.
  Reviews already claimed, occupied or blocked by the gate do not trigger
  a separate hold for missing evidence.

## Read the decision

`initial_coverage` and `coverage` map simultaneous reviews to providers
before and after planned builds. Each review's `available` lists individual
possibilities before assigning reviews. Several may need the same worker.
An oldest-first matching pass (ties by job ID) can move earlier reviews
to other eligible providers to fit another review. The gate then limits
the batch to available fleet slots.

Each feasible build attempt shows the simultaneous counts before and
after, the reviews losing their last option (`last_for`) and those losing
a place in the batch (`displaced`). Either loss releases the tentative
hold and tries the next authorized offer. Only a non-null `route` is
proposed. This greedy, one-minute preview protects current demand. It
cannot predict arrivals, guarantee future service or optimize build order.

## Simulated comparison

Both policies see the same four ready builds and three waiting changes in
each pair, from minute 10 through the end of minute 13. Builder-first
retains the same pressure gate, provider restrictions and windows but
accepts feasible builds even when they displace reviews. Starts finish in
one minute. Each review has an explicit simulated verified outcome. Only
reviewed issues with that outcome count once as accepted. Builds are
reported separately and generate no new demand during the replay.

| Scenario | Policy | Accepted | Oldest wait (min) | Idle worker-min | Builds |
| --- | --- | ---: | ---: | ---: | ---: |
| Scarce | Builder-first | 0 | 8 | 4 | 4 |
| Scarce | Reserve | 3 | 4 | 4 | 1 |
| Plentiful | Builder-first | 3 | 4 | 9 | 4 |
| Plentiful | Reserve | 3 | 4 | 9 | 4 |
| Quota reset | Builder-first | 0 | 8 | 6 | 2 |
| Quota reset | Reserve | 2 | 6 | 6 | 0 |
| Mixed repositories | Builder-first | 1 | 6 | 7 | 4 |
| Mixed repositories | Reserve | 3 | 4 | 7 | 2 |

Oldest wait is the maximum time from ready to review start, or to minute
14 for unfinished work. Idle time sums physical worker-minutes without a
start, including excluded and quota-blocked workers. The reset at minute
11 has no confirmed refill until minute 12. Mixed repositories share Codex
and only the oldest review can move to Gemini. Protecting reviews trades
builds for earlier acceptance on these short traces. They provide no
estimate of sustained throughput or live provider behavior.
