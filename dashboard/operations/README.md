# Operations dashboard

Use this page beside the [event dashboard](../README.md) and [delivery report](../delivery/README.md).
It shows what the dispatcher could start in one pass, who is waiting for review and what
is holding up the rest. It never dispatches, approves, changes a lease or contacts a service.

## Offline example

From the repository root with Python 3.9 or newer and the standard library, run

```sh
python3 -m dashboard.operations.build
python3 -m unittest discover -s dashboard/operations
python3 -m unittest discover -s examples/replay
```

Open `dashboard/operations/.local/index.html`. All examples are synthetic.
The [settings](fixtures/operations.json) combine existing examples at minute 30.

| Project | Runnable | Claimed | Blocked | Awaiting review | Distinct observed |
| --- | ---: | ---: | ---: | ---: | ---: |
| Sample store | 3 | 1 | 9 | 4 | 17 |
| Sample catalog | 0 | 1 | 1 observed | unknown | 2 |

The store's oldest review wait is 27 minutes. Expand `late-blocker` to see why it
needs independent adjudication. The catalog has a full slot, a stale dispatcher
snapshot and no review export. Refresh those inputs before deciding to refill it.

Tab first reaches **Skip to content**. Use Enter to follow a count to its heading,
then Tab to an issue. Space or Enter toggles its reasons. Shift+Tab moves back.
The standard tests check the markup. With Node, Playwright and its Chromium already
installed, run the optional offline browser check after building the example.

```sh
node dashboard/operations/keyboard.cjs
```

## Bring existing exports

Work from a trusted checkout with authorized, self-contained offline copies.
Use one settings file per audience and include only projects and identifiers that
audience may see. Keep inputs and output private. The builder reads paths supplied
by the settings file, so never take settings from issues or untrusted changes.
There is no login or access check in a static file. The page includes project,
issue, related issue and allowance pool labels. It escapes them, uses local
fragment links and embeds the dashboard stylesheet under a restrictive content
policy. It omits task descriptions, paths, raw messages, finding text, evidence,
attempt IDs and reviewer names.

To try the JSON command outputs directly, run from the root

```sh
mkdir -p dashboard/operations/.local
python3 dispatcher/plan.py > dashboard/operations/.local/plan.json
python3 review/route.py > dashboard/operations/.local/reviews.json
python3 -m metrics.usage.quota > dashboard/operations/.local/quota.json
```

Save this local example as `dashboard/operations/.local/settings.json`.

```json
{
  "minute_zero": "2026-02-03T11:30:00Z",
  "as_of": 30,
  "quota": "quota.json",
  "projects": {
    "Store": {
      "dispatcher": "plan.json",
      "reviews": "reviews.json",
      "observed": {"dispatcher": 29, "reviews": 30},
      "since": {"Runnable": {"icons": 26}}
    }
  }
}
```

```sh
python3 -m dashboard.operations.build --settings dashboard/operations/.local/settings.json --out dashboard/operations/.local/export
```

Open `index.html` in the output directory. Use a separate output directory for
each report. A successful build replaces its `index.html` (owner-only on POSIX).
A settings error exits with status 2 and leaves any previous report in place.

## Reading the counts

The settings file is local to this page. Paths are relative to it. Use a separate
entry under `projects` for each project. All its exports must use the same exact
issue identifiers and simulation clock. Each issue appears once per project.
The following sources are optional.

- **dispatcher** accepts the [queue snapshot](../../dispatcher/README.md) or its
  dry-run JSON. Prefer the snapshot, which includes total slots and claims outside
  the queue. Assignments are runnable candidates, even if the provider's current
  capacity is unknown. Deferred work is blocked unless already claimed. Slots left
  are measured after hypothetical assignments.
- **leases** takes a closed, consistent copy of [workers](../../workers/README.md)
  `leases.sqlite`, opened immutable and read-only. Do not use a live database or
  one needing journal files. Active attempts with deadlines strictly after
  `as_of` take precedence over the dispatcher. A deadline that passed since the
  copy leaves ownership unknown. Claims and remaining runnable candidates have
  partial coverage.
  The affected issues stay blocked pending a refresh unless a dispatcher claim
  or review supplies their status. An inactive attempt does not cancel a separate
  dispatcher claim. A completed or cancelled latest attempt, or an expired
  attempt with no retries left, prevents the worker from claiming a proposed
  assignment. The page blocks that assignment for reconciliation. An expired
  attempt with a retry left allows it. Inactive history alone adds no open work.
- **reviews** takes [router](../../review/README.md) JSON or its input events
  (`.jsonl`, default five-round limit). The router's next step takes precedence
  over both other sources. Review, adjudication and operator decisions count as
  awaiting review. Fixes and checks are blocked. A landing alone drops out.
  A landing conflicting with open work is blocked for reconciliation. Expand the
  issue to see overlapping evidence. A claim can therefore consume a slot while
  its issue counts under review.
- **quota** takes [quota](../../metrics/usage/README.md) snapshots in JSON Lines
  or the command's JSON array (`.json`). Each included allowance reading is
  assessed again at the report time. Stale, future, incomplete and reset readings
  remain unknown. Missing funding is flagged separately, even alongside a known
  allowance. The page cannot infer route permission or match pools to tasks.
  It never sums readings or treats credits or metered access as capacity.

**Time.** `as_of` is a nonnegative whole minute since `minute_zero` in UTC.
Use `observed` for collection minutes absent from exports. Otherwise reviews in
JSON Lines use the latest event minute, leases use their clock and undated inputs
show unknown freshness. Over 15 minutes is stale. Counts describe the observations,
even when stale. Refresh and rebuild to see changes. Optional `since` maps a lane
heading and issue to the minute that wait began. Omit uncertain starts. The oldest
age is unknown if any observed member lacks a start. Dispatch wait counts are
passes, and lease deadlines can move with heartbeats. Neither gives a start time.
Review event minutes measure source freshness only. For review age, set `since`
to the start of the current wait. Later events can leave the recommendation
unchanged, so the latest event need not mark the start of a wait.

**Coverage.** A valid snapshot with no tasks shows an empty queue. A populated
queue may have zero runnable issues. Missing, blank or unreadable sources are
flagged and supply no negative evidence. A router export with an empty issues
map records zero reported reviews. A blank events file leaves review unknown.
Partial counts cover observed issues only. Claims require at least one ownership
source and complete coverage from every configured dispatcher and lease source.
A dry run alone cannot supply all claims, even alongside a valid lease copy.
A failed lease copy also leaves blocked counts and any remaining runnable
candidates uncertain. A preview with no assignments still has zero runnable issues.
If a configured review export fails, observed assignments and claims are marked
partial because an unseen review could change their status. Omit an optional
source only when it does not apply to that project. Source precedence does not
recompute a plan, release slots or verify completeness. Divergent snapshots can
disagree, so consult the underlying workflow before acting.
