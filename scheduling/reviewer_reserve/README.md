# Preview independent review capacity

From the repository root with Python 3.9 or newer, run

```sh
python3 -m scheduling.reviewer_reserve
python3 -m scheduling.reviewer_reserve --example mixed-repository
python3 -m scheduling.reviewer_reserve --replay
python3 -m scheduling.reviewer_reserve --audit
python3 -m scheduling.reviewer_reserve --held
python3 -m scheduling.reviewer_reserve.outstanding scheduling/reviewer_reserve/outstanding.json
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

## Find reviewers for final-round holds

Run the synthetic [held snapshot](held.json) from the repository root.
Omitting the file runs the same example.

```sh
python3 -m scheduling.reviewer_reserve --held scheduling/reviewer_reserve/held.json
```

At minute 20, seven entries describe six outstanding decisions. Three fit
in the batch. Orchard moves to Pine so Cedar can take Grove's less flexible
case. Sage takes the mandatory human decision. One Codex slot remains
protected for ordinary review.

| Issue | Age in minutes | Proposal or reason to wait |
| --- | ---: | --- |
| orchard#1 | 14 | pine |
| grove#2 | 12 | cedar, counting the repeated hold once |
| grove#3 | 10 | sage |
| grove#4 | 9 | one owner and one provider conflict |
| grove#5 | 8 | ash refused |
| grove#6 | 19 | Cedar took the only unreserved start in Elm's pool |

### Prepare one authorized snapshot

1. Start with the [held router](../../review/README.md#finish-a-held-change)
   on a pinned head. Export only outstanding `adjudicate` recommendations
   after checking for existing claims and decisions. Keep missing verdicts
   and ambiguous histories with the operator. Supply one current PR per
   `issue` (`repository#key`), its exact `revision` and the `ready` minute
   when it began waiting. Set `verified` to true only when independent
   evidence confirms the decision is blocking otherwise verified work.
   False and null (unknown) retain their values and get no priority boost.
2. In `owners` include **all** authors, prior reviewers, verifiers and
   excluded providers across revisions. Every held change has an author,
   so an empty list also signals missing history. Resolve aliases upstream. Supply
   `human_only` from trusted policy. Use true for the
   [human disposition workflow](../../review/disposition_state/README.md).
   In `eligible` list only individually reviewed owner IDs allowed to read
   and adjudicate this case at this revision. For automated candidates use
   only current, independently selected subscription routes from
   [eligible_routes](../../providers/README.md) with read-only access,
   included usage and overages disabled. Never copy fallback lists. Remove
   case-specific refusals before export.
3. The `roster` maps each distinct reviewer ID to one named `provider` or
   `human` and a state of `available`, `busy`, `reserved`, `refused` or null.
   Mark people held for ordinary reviews as reserved. Apply outstanding
   provider refusals to every affected owner. Each owner supplies at most
   one start across repositories. The local matcher supports up to 128
   owners. Issue and owner matching ignores case and surrounding spaces.
   Equivalent holds collapse. Conflicting versions of an issue, duplicate
   roster identities or malformed structure stop the preview with exit 2.
4. Set `minute` to now and `observed` to the common time of the queue,
   policy and roster export. Set `limit` to the maximum starts allowed
   after fleet pressure, ordinary reviews and other commitments. Use the
   same [windows](#try-a-snapshot) as Reserve, net of existing commitments.
   Each automated start uses one idle worker and one included turn. Set
   `review_reserve` per provider to the number of additional ordinary starts
   to protect in both balances, explicitly zero if none. Never subtract
   the same commitment twice. Human availability comes from the roster.

Only `action: propose` selects a reviewer. Verified holds come first,
then oldest within each group, then issue ID. The matcher tries owners in
sorted order and can move an earlier case to another listed owner while
keeping it covered. `available` shows individual options before contention.
Inspect `excluded` for known restrictions and `unknown` for missing evidence.
If confirmed options lose out to shared capacity or the batch limit,
that constraint explains the wait even when another option is unknown.
With no confirmed options, refresh missing evidence or revisit eligibility
with the operator. The tool never invents a substitute.

Use `holds: []` for a confirmed empty queue and `holds: null` for missing
data. Missing holds or a null, future or more than five minute old
observation give null totals. Use `eligible: []` for no authorized options
and null for missing eligibility, owner history or human policy. Missing
roster entries, windows or reserve counts cannot provide capacity. A zero
balance is a known constraint. A reset without confirmed refill is unknown.

Use only de-identified inputs within one access boundary. Keep real files
outside the checkout and protect stdout like the source. The preview
cannot authenticate identities, permissions, personhood or evidence, detect
omitted commitments or reserve capacity between runs. Recheck the head,
ownership and quotas before any handoff. It neither starts another review
round nor records a decision, approval or landing.

## Build the held batch from outstanding findings

Run from the repository root with an isolated home.

```sh
(
  set -eu
  export HOME="$(mktemp -d)" PYTHONNOUSERSITE=1 PYTHONDONTWRITEBYTECODE=1
  trap 'rmdir "$HOME"' EXIT
  python3 -m scheduling.reviewer_reserve.outstanding scheduling/reviewer_reserve/outstanding.json
  python3 -m unittest discover -s scheduling/reviewer_reserve -p test_outstanding.py
)
```

The [sample](outstanding.json) uses the first five rounds of the
[Grid history](../../review/disposition_state/events.jsonl) with explicit
test references. The first blocker and the new should-fix still need one
decision after five minutes. The held planner proposes `arbiter` once,
excluding the previous reviewer and the automated candidate. The mixed
snapshot test adds a duplicate, a verified clearance, a changed head and
a partial run. Only the original case gets a proposal.

### Export one authorized JSON object

1. Use the [held snapshot](#prepare-one-authorized-snapshot) capacity fields
   and one common clock. Give this export a fresh opaque `snapshot` ID.
   Wrap the roster as `{"snapshot": "batch-7", "reviewers": {...}}` and
   include the same ID in each case. Use stable, authenticated actor IDs
   throughout. Confirm human status independently, including for past
   adjudicators. Keep them on the roster even if unavailable.
2. Replace `holds` with `cases`. Include one unclaimed PR per
   `issue` (`repository#key`), its independent full current `revision`
   and a unique `case` equal to the original `started` event ID. Embed
   the ordered [disposition history](../../review/disposition_state/README.md)
   as an `events` array. Every event must carry exactly that issue key.
   Use distinct start IDs across repositories. The fifth review supplies
   the wait start. Use short opaque disposition labels for snapshot, case,
   issue key and revision. Use test receipt identifiers for repository
   aliases and actors. Do not use display names.
3. Supply `human_only` and `eligible` as above, `excluded` for additional
   barred actors and providers, and `resolvers` for actors trusted to
   verify fixes or resolve findings in the history. The converter adds
   historical owners itself. Use `true` for the human disposition workflow.
   Null eligibility, exclusions or policy prevents a proposal. Null
   resolvers grants no authority to close findings.
4. Embed the independently pinned [inventory and receipts](../../review/composition/README.md)
   in each case as `inventory` and `receipts`. Use a distinct revision,
   run ID and platform tuple per case. Include the final review's
   `test_refs` and every copy of the matching run's receipt, including
   incomplete or failed runs. Use `null` for a missing inventory and
   `[]` for missing receipts or history. Never substitute a PR summary.

### Read the result

- `cases`, `pending` and `proposed` cover just the batch passed to
  [the held planner](held.py). Each case has open canonical IDs, five
  reviews, an independent complete fifth verdict on the current head,
  no prior decision, matching passing evidence and no outstanding failed
  head check. Only `action: propose` selects a slot.
- `closed` records verified held clearances. This is finding closure only.
  The router may still require checks. A disposition requires both a trusted
  resolver and confirmation as human. Only accepted fixes drop out before
  disposition. Never infer a decision from a pass.
- Inspect `deferred` separately even when `pending` is zero. Changed
  heads, incomplete histories, disputed or existing decisions and cases
  without an open finding stay with the operator. Follow the held router
  for required repairs or a final decision with no findings. For
  `test_evidence`, inspect `evidence.problems` and each case's `observed`
  list. Missing observations or `absent` differ from an observed `failed`.
  Refresh the authorized export before planning again.

Exit 0 means a report was produced. An unknown queue (`cases: null`) or
stale observation yields null totals and lists. An observed empty queue
uses `[]`. Identical repeated cases count once. Conflicting duplicates,
mixed snapshot IDs, malformed required inputs or any nested `authorized`
flag other than true stop the entire preview with exit 2 and no report.
Keep inputs and output under the same permissions. The converter trusts
the exporter to bind each repository, history, policy and test run to its
case, authenticate pins and enforce access. It cannot detect omissions,
forged labels or changes since export. No scanner, remote calls, file
references inside records, evidence execution or queue writes are involved.

## Explain why an outstanding case is waiting

Add `--explain` to the outstanding command above, using the same authorized
input. The Python equivalent is `preview(data, explain=True)`. Keep the
whole report within the export's access boundary. It links issues, reviewer
roles and shared balances across the batch. The same access checks apply
even to records that would be deferred. To try two synthetic cases, run

```sh
(
  set -eu
  export HOME="$(mktemp -d)" PYTHONNOUSERSITE=1 PYTHONDONTWRITEBYTECODE=1
  trap 'unlink "$HOME/batch.json" && rmdir "$HOME"' EXIT
  python3 -c 'import json; from scheduling.reviewer_reserve.replay import contention_fixture; print(json.dumps(contention_fixture()))' > "$HOME/batch.json"
  python3 -m scheduling.reviewer_reserve.outstanding --explain "$HOME/batch.json"
  python3 -m unittest discover -s scheduling/reviewer_reserve -p test_explain.py
)
```

Both cases can use `arbiter`, who can take only one. Grid wins the tie
by issue ID. Width requires a human, and `reader` already reviewed it.
Grid could move to `cedar`, but the only remaining Codex turn is protected
for ordinary review. One more idle worker leaves coverage at one of two.
One more confirmed included turn lets Grid move and Width take `arbiter`,
covering both with the reserve intact. The refill trial reports

```json
{
  "change": {"provider": "codex", "field": "remaining", "value": 2},
  "proposed": 2,
  "additional": 1,
  "gained": {"orchard#width": "arbiter"},
  "moved": {"orchard#grid": "cedar"},
  "displaced": []
}
```

Read `capacity` alongside the unchanged plan.

- Find the issue in `waiting`. Each listed candidate shows its roster state,
  the case using it (`assigned_to`), owner or provider conflicts by historical
  role or explicit exclusion, and `blocked_by`. Check `human_only` and the
  original case's `unknown` map too. A null candidate map means missing
  eligibility. An empty map means no listed candidates. Missing roster
  entries and incomplete evidence are unknown. A stale or missing batch
  gives `capacity: null`.
- `limit_left` counts unused batch slots. For each referenced provider,
  `unreserved` is the smaller of idle workers and included turns after
  protecting `review_reserve`, floored at zero. Subtract the starts in
  `used_by` to get `left`. A null balance is unknown. `tight` lists each
  balance too low for another start.
- Each trial reruns [the planner](held.py) on the same admitted batch,
  including flexible incumbents. It changes one known input at a time.
  A busy eligible owner becomes available, an approved provider has one
  more idle worker or included turn, or a full batch has one more permitted
  slot. Trials keep all roles, policies, eligibility lists, refusals and
  ordinary reserves fixed. No trial uses paid capacity or assumes a refill
  at reset.
- Check `gained` for the waiting issue and `moved` for reassignments.
  A gain with `additional: 0` displaces another case. Only a positive
  `additional` increases total coverage. Inspect `displaced` before acting.
  Empty trials mean no changes were tested. Zero improvement applies only
  to the tested single changes on confirmed evidence. Combined changes
  and larger refills are outside the simulation.

These are conditional results for one snapshot. The tool cannot predict
when capacity will return. Confirm current permission, pressure, ownership
and included balances in a fresh export before planning a handoff.
