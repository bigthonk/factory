# Revisit a recovered route without losing the tail

Run this synthetic comparison from the repository root with Python 3.9+
and the standard library. It prints JSON and makes no provider calls.
The cleanup step expects the temporary home to be empty after the run.

```sh
(
  set -eu
  export HOME="$(mktemp -d)" PYTHONNOUSERSITE=1 PYTHONDONTWRITEBYTECODE=1
  export TMPDIR="$HOME"
  trap 'rmdir "$HOME"' EXIT
  python3 -m unittest discover -s examples/replay
  python3 -m unittest discover -s scheduling/resume_gate
  python3 -m unittest discover -s scheduling/refill
  python3 -m unittest discover -s dispatcher
  python3 -m unittest discover -s dispatcher/refill_replay
  python3 -m dispatcher.refill_replay
)
```

The first 35 proposals share an exhausted build scope. Apple work-00
can switch to a second provider. Apple work-01 is pinned even though the
same alternate is listed. Berry work-00 at index 35 has a healthy route.
Both runs have two build slots for the entire simulation. The bounded run
allows eight route decisions and four local quota lookups per poll.

| Minute | Bounded indices (zero-based) | Rows | Lookups | Exhaustive rows | Exhaustive lookups |
| --- | --- | ---: | ---: | ---: | ---: |
| 60 | 0 twice, 1–6 | 8 | 3 | 37 | 4 |
| 61 | 7–14 | 8 | 1 | 36 | 3 |
| 62 | 0 twice, 15–20 | 8 | 3 | 2 | 2 |
| 63 | 21–28 | 8 | 1 | 0 | 0 |
| 64 | 29–35 | 7 | 2 | 0 | 0 |
| Total | | 39 | 10 | 75 | 9 |

At 62 the alternate recovers before its estimated reset. The scan retries
Apple work-00 on its primary, confirms exhaustion and selects the alternate.
It continues at 15 in that poll. Berry work-00 waits until 64. The exhaustive
run selects Berry at 60 and Apple at 62. Both count one claim per project,
with zero final misses. Starting fresh gates on each page costs the bounded
run an extra lookup here. Each run also indexes 15 local reading entries.
The bounded run indexes three per poll. The exhaustive run indexes three
per planner batch, giving 6, 6, 3, 0 and 0 across the five polls.

## Use with refill

Build [Poll](replay.py) values as in [the example](__main__.py). Call
`replay(polls, row_limit=8, lookup_limit=4)` once per authorized feed.
Keep observations and results inside one access boundary outside the
checkout. Results include project, issue and attempt IDs. Use opaque
labels. Combine only projects and account observations authorized together.

1. Supply a fresh [refill Snapshot](../../scheduling/refill/README.md#refill-idle-slots-during-a-quota-hold)
   and independent nondecreasing minute per poll. Keep the project set,
   ordered resumes then backlog, proposal identities and primary routes
   fixed. Start a new replay for another feed. Refresh active leases, route
   authorization and independent reviewer attestations. Use separate build
   and review slots net of external commitments. Each run subtracts its own
   accepted selections from those limits. Keep the inputs free of these
   simulated selections. They remain occupied through the end, with new
   proposals reserving their dispatcher paths, project capacity and costs.
2. Pass a frozen local map of exact account, provider, role and window to
   same-minute authoritative [Readings](../../scheduling/resume_gate/).
   Use `None` for missing evidence. Exhaustion must cover the whole scope.
   Provide sufficient numeric allowance separately for every available
   route. The replay has no balance allocator.
3. Omit alternatives for primary-only work. For an unclaimed backlog build
   supply at most one `Alternative` by proposal ID. Its
   [Candidate](../../scheduling/resume_gate/unclaimed.py) needs the same
   project, issue and role, a verified unclaimed status and separate current
   permission for the exact included offer with overages disabled. Set
   `pinned=False` only with explicit permission to switch. True keeps the
   primary and None means unknown policy. A fresh gate checks the alternate
   only after the planner confirms a primary hold. Resumes stay pinned.

The bounded run calls [plan_intake](../plan.py) in priority order, ending
a batch at a possible switch. It retains unfinished indices and puts
changed scopes, controls and reopened opportunities back in their original
order. A lookup stop counts the attempted row. A switch costs a second row
and up to one more lookup. If a pair cannot finish, retry from the primary
next poll. Allow at least two rows and two lookups for progress through a
switch. Continuous higher priority changes can delay later work.

The exhaustive run starts [refill's poll](../../scheduling/refill/bounded.py)
at the front of each remaining batch with room for every row. It shares
the switch rules and uses separate simulated claims. Compare the two
`claims` lists for routes and order. `confirmed_missed` and `extra` compare
final project and issue pairs. The runs can differ under scarce capacity.
`by_project` counts observed selections only. A gap skips that poll and
leaves its remaining row count (`pending`) null.
An unknown decision or gap in either run makes `eligible_missed` null.
Check `stop`, `pending`, `gaps` and `visits` before interpreting a zero.

`checks` counts actual local gate probes including missing results.
`indexed` counts reading entries traversed separately for change detection
and refill's index. Validation, inventory planning, indexing and ordering
may examine the full input even on a short page. Limits apply only to
route decisions and probes. This measures neither runtime nor cost. The
replay uses refill's internal validation helpers and keeps progress in
memory. It cannot verify hidden commitments, enforce atomic ownership,
persist a cursor or dispatch work.
