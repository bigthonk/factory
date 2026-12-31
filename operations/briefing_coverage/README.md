# Are fresh briefs reaching eligible workers?

Run from the repository root with Python 3.9+ and the standard library.
The [synthetic replay](demo.py) runs the assignment receiver in temporary
homes. No account, service or model is needed.

```sh
(
  set -eu
  export HOME="$(mktemp -d)" PYTHONNOUSERSITE=1
  trap 'rmdir "$HOME"' EXIT
  python3 -m unittest discover -s examples/replay
  python3 -m unittest discover -s integrations/exograph/delivery_receipts
  python3 -m unittest discover -s integrations/exograph/runtime_status
  python3 -m unittest discover -s operations/briefing_coverage
  python3 -m operations.briefing_coverage.demo | python3 -m operations.briefing_coverage
)
```

All four readers poll successfully at seconds 95 and 103. The report at
110 distinguishes these outcomes. A dash means no observed timestamp.

| Project | Assignment history | Last delivery | Last fresh delivery | Last eligible miss | Misses / observed |
| --- | --- | ---: | ---: | ---: | --- |
| p1 | Idle | — | — | — | No starts |
| p2 | Old cache after refresh | 105 | — | 105 | 1 / 1 |
| p3 | Missing feed, gap from 100 through 110 | — | — | — | Unknown |
| p4 | Fresh start | 105 | 105 | — | 0 / 1 |

For p2 the spec rendered at 100 used the read at 95. The renewal at 103
didn't change that spec. At worker entry it had reached the ten-second
age limit. For p4 the spec rendered at 104 used the new read.

## Connect an authorized launcher

This is an opt-in local projection. Keep the inputs, mappings and results
private outside the checkout. Digests can be guessed. Use one stable alias
(`p` and 1–9 digits) per authorized repository, vault, endpoint and reader
access boundary. Combine only scopes the observer may see together.
Authenticate all sources, check permissions and discard invalidated data
upstream. Never transfer a cached read or receipt across an access change.

```python
from operations.briefing_coverage import Scope, report

scope = Scope("p1", repository, vault)
polls.append(scope.poll(target, refresh_receipt))
starts.append(scope.start(issue, attempt, started_at, eligible=eligible))
deliveries.append(scope.delivery(
    issue, attempt, started_at, selected=selected, received_digest=receiver_digest,
    origin=opened_spec[1], max_age=age_limit))
feeds = dict(polls=polls, starts=starts, deliveries=deliveries, gaps=gaps)
summary = report(dict(now=now, projects={"p1": feeds}))
```

Collect the three streams independently.

1. At each actual reader refresh use the expected
   [runtime target and capture](../../integrations/exograph/runtime_status/)
   for that same lookup, with the original completion time. Include
   failures. A cache hit, broker renewal alone or repeated status export
   cannot advance the clock. Only a scoped, authenticated successful
   lookup advances `last_successful_poll`. A verified empty result also
   advances `last_empty_poll`. Neither establishes delivery.
2. Inventory every worker start independently of reader and delivery
   results. Set `eligible` true when policy expects a reviewed brief at
   entry, false for confirmed exclusions such as opt-outs, null when
   undecidable. Use a new attempt ID on each actual retry. Preserve the
   same ID and timestamp when replaying a prior start.
3. Use [create_spec](../../integrations/exograph/delivery_receipts/) and
   retain the original selection privately. At trusted ingress, pass the
   receiver's full request digest and the origin paired with its actual
   bytes to `delivery`, which calls `worker_entry` and `report` from #162.
   Supply the independently known session scope and same entry second as
   the roster. Use `None` for absent provenance. Omit an unobserved entry.
   Use `scope.omitted(issue, attempt, started_at)` only for independently
   verified receipt of an assignment without a brief.

Freeze a single history through `now` using whole Unix seconds below 2^53.
For each project include all four arrays, using JSON null for unavailable
feeds and empty arrays for verified absence. Record known assignment
producer outages as inclusive `[first, last]` pairs in `gaps`. Include
unreconciled restart intervals through `now`. Use independent producer
monitoring such as the [dispatch observer](../dispatch_observer/) and
convert its minute clock at the source. A new heartbeat alone cannot
establish historical completeness. Update gaps after reconciliation.

Pass the object shown above to `report` or pipe its UTF-8 JSON to
`python3 -m operations.briefing_coverage`. Replay the full history across
restarts and replace the previous result. Exact repeated projections count
once per scoped attempt. Overlapping gap seconds count once. Conflicting
attempts, mismatched entry times, foreign project rows, future observations
and unexpected fields raise `ValueError` or exit nonzero without a report.

## Interpret the result

- `last_delivery` covers matching assignments, including stale ones.
  `last_fresh_delivery` requires #162 confirmation at entry. Both are
  independent of eligibility. Keep checking [evidence currency](../../integrations/exograph/runtime_status/#is-the-reader-still-serving-an-obsolete-decision)
  separately. Confirmation proves neither current support nor application,
  citation or decision impact.
- Each known eligible start contributes one outcome. Stale, changed and
  verified omitted are misses of the expected fresh brief. Missing or
  inconclusive receipts remain in `eligible` and outside `observed`.
  Compare `misses / observed` alongside `observed / eligible` only for
  positive denominators. `last_eligible_miss` gives the latest witnessed
  miss. `poll_before_last_miss` is the last successful poll strictly earlier
  (ties cannot establish order). `last_miss_in_gap` indicates overlap with
  a known outage. Null means the corresponding fact is unavailable.
- With no assignment feed, `eligibility` is `unknown` and `starts` is null.
  Gaps, absent gap history, unknown eligibility or receipts without starts
  make a supplied roster `partial`. Counts then describe only witnessed
  starts. Gaps never create misses or invalidate positive observations.
  Otherwise `idle` means zero eligible starts and `known` means at least
  one. Check `missing_feeds` before interpreting a quiet period.

The observer trusts scope attribution, eligibility, clock agreement and
completeness. It cannot detect silent omissions, rollback or mislabeled
inputs. Memory grows with replay size. It performs no collection, storage,
dispatch or authorization and changes no approval, lease or fallback
checks. No live installation was tested.
