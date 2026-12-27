# Preview independent review capacity

From the repository root with Python 3.9 or newer, run

```sh
python3 -m scheduling.reviewer_reserve
python3 -m scheduling.reviewer_reserve --example mixed-repository
python3 -m scheduling.reviewer_reserve --replay
python3 -m scheduling.reviewer_reserve --audit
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

## Check reservations against later service

Run `python3 -m scheduling.reviewer_reserve --audit` for a synthetic
comparison of Reserve and [review-aware Unlock](../unlock). To inspect
or change the local input, run

```sh
sample="$(mktemp)"
python3 -c 'import json; from scheduling.reviewer_reserve.replay import audit_fixture; print(json.dumps(audit_fixture(), indent=2))' > "$sample"
python3 -m scheduling.reviewer_reserve --audit "$sample"
rm "$sample"
```

Two projects have one independent reviewer between them. Reserve protects
existing reviews and admits both builds. Unlock assigns the single review
slot to Grove and defers Orchard. At minute 11 the reviewer refuses Grove
for quota, starts at 13 and finishes at 14. Orchard has no start by 15.
The one-minute start deadline expires at 12 for both.

| Preview | Admitted | Without coverage at assignment | Missed start deadline | Completed | Stranded reviewer-min | Oldest wait (min) |
| --- | ---: | ---: | ---: | ---: | ---: | ---: |
| Reserve | 2 | 1 | 2 | 1 | 2 | 4 |
| Unlock | 1 | 0 | 1 | 1 | 1 | 2 |

### From the workflow

Before assignment, save one authorized `snapshot` on a common minute clock.
After the observation window, add the other fields below and run the audit.
Only combine projects the reader may see together. Protect the output like
the input. Keep private data outside this repository. The caller must check
ownership completeness, author identity, permissions, included usage and
observation provenance. No event grants access or triggers a fallback.

- Use the `minute`, `policy`, `pressure` and `windows` above. Put current review
  jobs in `waiting`. Supply the unchanged [dispatcher](../../dispatcher)
  input as `dispatcher`, prefixing paths by repository. Use unique
  `repo#key` attempt IDs across both lists.
- Put Unlock's `observed`, `queue`, `prs`, `builds` and `reviews` in `evidence`.
  Bind each selected handoff to `build:repo#key` or `review:repo#key`.
  The adapter checks those bindings before translating build requests for
  Reserve. It derives Unlock's `free` from the same windows after accounting
  for existing review assignments. Supply disjoint build and future review
  pools as required by Unlock. A stale, future or undated export stops builds.
- Both passes use the full review-aware Unlock ranking, ownership, path
  holds and build checks. Reserve defers consideration of future review
  coverage until after build placement. Inspect `unlock.recommended` before
  the common Reserve pressure and capacity checks and `builds` for gate
  decisions. Neither pass
  backfills after gate rejection. The comparison lists admitted IDs in
  `both`, `reserve_only` and `unlock_only`. Each pass checks simultaneous
  coverage in admission order after deducting builds and waiting reviews.
  `reserved` is a projection. `without_coverage` excludes `unknown_coverage`.
- Set `through` to the inclusive end minute and `max_wait` to the allowed
  minutes from review readiness to start. Map each attempt ID in
  `observations` to its review `ready` minute and complete ordered `events`
  since the snapshot. Each event has `minute`, `provider` and `kind`. A
  `refused` event adds `reason` of `quota`, `independence` or `provider`.
  Refusals may precede one `started` and one matching `completed`. Use file
  order for ties. Only refusals from the selected provider invalidate its
  reservation. A different reviewer or the builder cannot confirm service.
  Inspect `waiting[].outcome` separately for existing assignments.
- Omit an observation or use `null` for incomplete telemetry. An empty
  event list confirms no service through the horizon. A missing review
  handoff leaves eligibility unknown even with a recorded start. A missing
  capacity reading leaves the projection unknown but a known authorized
  reviewer can still confirm later service. `missed_start` excludes unknown
  outcomes and still-open deadlines. A late completion never erases a delay.
- Metrics cover admitted builds in each pass. `oldest_wait` takes the maximum
  observed wait to a matching start or the horizon. Check `waits_observed`
  for sample size. `idle` maps each reviewer provider to measured unused
  included seats per minute from the snapshot up to, excluding, `through`,
  net of actual work. `stranded_minutes` counts those seats while matching
  demand waits, capped by that demand each minute. Missing readings needed
  by the calculation or an unknown wait give `null`. Use `idle: null` if
  unmeasured.

Both previews use exactly the same later observations. They cannot predict
how a different dispatch would change service, detect unreported competing
work or verify approval. Completion here records only review service.
