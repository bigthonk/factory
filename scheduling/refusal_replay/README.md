# Replay reviewer refusals

Run from the repository root with Python 3.9 or newer. The example is
synthetic and offline. It starts no workers, calls no provider and grants
no approval.

```sh
python3 -m scheduling.refusal_replay
python3 -m scheduling.refusal_replay --details
python3 -m unittest discover -s scheduling/refusal_replay
```

## What changes in the example

Grove and Orchard share one independent reviewer. The minute 10 assignment
precedes quota refusals at 11 and 12. The second refusal extends the hold
through minute 16 unless a recovery report arrives. At 14, both builds
wait even though the static window still shows a free seat.

At 15 a `recovered` history entry reports availability observed at 14.
This report clears the shared hold. The completion in Grove's service
trace alone would leave both builds waiting. A separate task rejection
at 15 holds only `demo/grove#15`, so Unlock can select Orchard. At 20
the report shows that task hold as expired. This snapshot queues a new
attempt, `demo/grove#20`, which was always outside the earlier task hold.

| Preview | Planning | Admitted | Completed | Unreviewed | Total wait (min) | Oldest wait (min) |
| --- | --- | ---: | ---: | ---: | ---: | ---: |
| Reserve | Unchanged | 8 | 3 | 5 | 22 | 4 |
| Reserve | Adjusted | 5 | 3 | 2 | 10 | 4 |
| Unlock | Unchanged | 4 | 2 | 2 | 10 | 4 |
| Unlock | Adjusted | 3 | 3 | 0 | 2 | 2 |

These are admitted build counts across four snapshots. Fewer admissions
can reduce total wait. Each pass uses the same later traces for both runs.
A qualifying independent review completion counts once per admission.
`unreviewed` counts known cases without that completion by the horizon,
including starts still in progress. Missing service or unknown eligibility
goes to `unknown_completion`. Wait runs from review readiness to a matching
start or the horizon, in minutes. Check `waits_observed` for the denominator.
Without any measured waits, both wait values are null. Deferred builds and
existing waiting reviews are outside these totals.

## Use an existing audit export

To inspect the local input format, run

```sh
sample="$(mktemp)"
python3 -c 'import json; from scheduling.refusal_replay.example import fixture; print(json.dumps(fixture(), indent=2))' > "$sample"
python3 -m scheduling.refusal_replay --details "$sample"
rm "$sample"
```

1. Put one or more unchanged [Reserve and Unlock audit inputs](../reviewer_reserve/README.md#check-reservations-against-later-service)
   in `passes` in increasing assignment minute order. Each includes the
   authorized snapshot, horizon, deadline, observations and idle readings.
   Use unique attempt IDs for distinct builds. A missing or null observation
   means unknown. An empty event list confirms no service through the horizon.
2. Add `history` on the same clock. For example, a refusal reported one
   minute late is `{"minute":11,"known":12,"provider":"claude","reviewer":"claude-plan","issue":null,"kind":"quota"}`.
   Use the selected subscription route ID as `reviewer` and keep it stable
   for that reviewer within a provider. Unlock accepts a nonblank route
   name for future reviews. Reserve also excludes `#` in waiting offer
   names. Bind reports to trusted selections upstream. Audit events
   alone lack the route and receipt time, so the
   replay never infers history from later outcomes. Use `[]` for confirmed
   empty history or `null` for incomplete history. The latter returns only
   the unchanged comparison and leaves adjusted results null.
3. Use `quota` or `provider` with null issue for a refusal affecting that
   reviewer and provider across projects. Use `task` or `independence`
   with the exact `repo#key` for a rejection limited to one attempt.
   A trusted `recovered` report (for example confirmed successful service)
   clears only its matching scope. A task hold and a general hold can
   coexist. Use the first decision minute that could see the report as
   `known`, including for events arriving after a same-minute assignment.
4. Inspect `windows` for the latest event per scope where `known` is at
   most the assignment minute. Later occurrence wins, with file order
   breaking ties. Each refusal expires five minutes after occurrence,
   exclusive of `until`. The fixed duration is a simulation choice.
   `expired` allows a fresh attempt without claiming recovery. `recovered`
   records positive evidence at the displayed minute. Neither overrides
   a stale window, spent quota or missing permission.

`withheld` lists paused builds and withdrawn waiting offers. The future
review handoff stays intact. For both previews a local build pause
(`build_denied` with message `review_refusal_window`) preserves priority
aging and path holds. This pause applies even with zero reviewer quota
because unchanged Reserve can admit a build with `quota_exhausted`
coverage. Inspect the unchanged audit for that diagnostic.

For waiting reviews only affected offers with positive capacity are
withdrawn. Other independently authorized offers still compete for shared
provider seats. Missing and exhausted capacity retain their original
diagnostics. Use `--details` to inspect both audits, including gate
decisions, deferrals and service for waiting reviews.

## Boundaries

Use only exports the reader may access together. Keep private inputs and
results outside the checkout. The producer must authenticate history,
permissions, reviewer identities, included usage, disjoint build and future
review pools, ownership and capacity net of commitments. The existing audit
matches later service by provider. With multiple routes on a provider,
supply only service attributable to the selected reviewer or mark it unknown.
No report introduces fallback routes or changes live capacity.

Each snapshot is an independent comparison. The caller supplies updated
queues, holds and balances. Repeating a candidate in multiple snapshots
counts each admission opportunity separately. The replay cannot estimate
how different dispatches would change future demand, service, delivery
or actual provider behavior.
