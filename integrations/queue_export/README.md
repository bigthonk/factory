# Check assignments before refilling the queue

Run this offline replay from the repository root with Python 3.9+.
It feeds the [refill planner](../../scheduling/refill/) unchanged. Only
the synthetic input, a private audit and the planner input use local files.

```sh
(set -e
work=$(mktemp -d)
export HOME="$work"
python3 -m unittest discover -s examples/replay
python3 -m unittest discover -s integrations/queue_export
python3 -m unittest discover -s scheduling/refill
python3 -m unittest discover -s dispatcher
python3 -m integrations.queue_export.example > "$work/bundle.json"
python3 -m integrations.queue_export "$work/bundle.json" --minute 60 --audit "$work/audit.json" > "$work/refill.json"
python3 -m scheduling.refill "$work/refill.json" --minute 60
python3 -m scheduling.refill "$work/refill.json" --minute 62
rm "$work/bundle.json" "$work/audit.json" "$work/refill.json"
rmdir "$work"
)
```

At minute 60, Apple has **30 open, 12 claimed and 15 ready**. Two
assignments also have open PRs. The other ten have no observed open PR.
One issue is blocked, one is an umbrella and an open PR reserves the path
of one more issue. All 15 ready items are independent, so the deficit is
**15**. The lease for `work-15` has just expired. Berry uses the same IDs
and has 30 ready, with zero deficit. At minute 62 the PR observations
are four minutes old and both inventories are unknown.

## Before a planning pass

1. Use already authorized, read-only exports on one minute clock. Prepare
   one local JSON bundle like [the example](example.py). Include every
   expected repository under `projects`, keyed by canonical lowercase
   `owner/repository`, each with a positive integer `target` and the four
   sources below. Keep each independent tree separate. Use exact dispatcher
   issue strings throughout.
2. Run the `integrations.queue_export` command above with that bundle, a
   **new** audit path and the current minute supplied independently.
   Save stdout in a fresh file and pass it to `scheduling.refill` with
   the same minute. Add `--json` to the planner for issue exclusions.
   Regenerate both files on each pass. No command contacts GitHub, reads
   a live queue, claims work or changes dispatcher state.
3. Inspect the audit before acting. Keep the bundle, outputs and logs in
   a private directory outside the checkout, within the same access
   boundary. Combine repositories only with permission to see them all.
   The adapter trusts the caller's authorization and completeness checks.
   Use opaque IDs and omit people, free text and unrelated data.

Each source wraps its `data` like `{"observed":58,"complete":true,"data":[]}`.
Use the oldest collection minute behind that source. Times are nonnegative
integers. Mark incomplete pages or uncertain associations with
`complete: false`. Omit a source or use `null` for an unavailable source,
time or payload. Only use empty collections for verified absence.

| Source | Complete data |
| --- | --- |
| `queue` | Map every open issue to a trusted refill disposition such as `approved`, `blocked` or `umbrella`. Use `null` for unknown approval. Never infer approval from text. |
| `dispatcher` | Existing [snapshot](../../dispatcher/queue.json) with tasks, active claims, verified completions, capacity and remaining budget. Follow the [dispatcher rules](../../dispatcher/README.md) for paths and project budgets. |
| `assignments` | List of leases, each with string `id`, `issue`, path lists `reads` and `writes`, and integer `expires`. Include work assigned before a PR exists. |
| `prs` | All open PR associations, one per issue and PR, with the same fields except `expires`. Include drafts and scopes outside the open queue. |

## Reading the evidence

The audit keeps each source minute and groups individual claim records
by repository and issue. The planner receives the queue minute and the
oldest of the other three minutes. Each issue reserves the union of all
active read and write scopes. Conflicting evidence stays visible in
`claims`. An assignment with `expires <= minute` goes to `expired` and
cannot cancel an independent dispatcher claim, another lease or an open PR.
`holds` retains all explicit refill holds, including blocked and umbrella
issues, even when a claim takes precedence. `assigned_without_open_pr`
lists active dispatcher or lease claims without an observed open PR.
It cannot establish that a PR never existed.

Check `problems` for the list of gaps per source and `unknown` for the
planner's reasons. The deficit is unknown if observations are missing,
partial, in the future or more than three minutes old. A missing active
scope or a claim against a verified completion also prevents a deficit
estimate for that repository. Affected planner inputs are null. Supplied
rows still undergo validation and the audit retains active claims as
partial evidence. The no-PR list is null when inventory is unknown and
empty only after a complete negative check.
Unknown reports exit 0. Invalid input or an unavailable audit destination
exits 2 without a planner export.

Snapshots can race with renewals and new changes. Silent omissions, aliases
and incorrectly declared scopes or timestamps cannot be detected. This
local format adds no shared fields and supplies no start history, so there
is no rate forecast. A refill estimate grants no authority to dispatch.

## Reconciling #162 assignment receipts and launches

A claimed issue may not have an open PR yet, and a spec can be created even
when the launcher never starts a child. Use [reconcile.py](reconcile.py) to
join private receipts from
[delivery_receipts](../exograph/delivery_receipts/) (#162) with queue
snapshots by `(repository, issue, attempt, launch_id)`, preserve holds until
an authoritative release and report ready counts through unchanged
[scheduling.refill](../../scheduling/refill/).

Run the offline synthetic replay from the repository root with an isolated
home:

```sh
(set -eu
work=$(mktemp -d)
export HOME="$work"
trap 'rm -rf "$work"' EXIT
python3 -m unittest discover -s examples/replay
python3 -m unittest discover -s integrations/queue_export -v
python3 -m unittest discover -s scheduling/refill
python3 -m integrations.queue_export.reconcile --audit "$work/audit.json" > "$work/refill.json"
python3 -m scheduling.refill "$work/refill.json" --minute 60
python3 -m scheduling.refill "$work/refill.json" --minute 62
)
```

In the synthetic scenario at minute 60, `demo/apple` has **30 open, 6
claimed and 24 ready** (deficit 6) with zero open PRs: `work-00` is
`confirmed_entry` before its first PR, `work-01` is `awaiting_entry`,
`work-02` is `failed_launch` (explicit failed start, hold preserved),
`work-03` is `insufficient_evidence` (unavailable worker receipt, hold
preserved), `work-04` has `attempt-4a` as `replaced_attempt` and
`attempt-4b` as `confirmed_entry` (counted once), `work-05` is
`failed_launch` with an expired lease and an authoritative release (counted
as ready) and `work-06` is `failed_launch` with an unlaunched spec, an
expired lease and no authoritative release (hold preserved). `demo/berry`
reuses `work-00` and `attempt-0` independently as `failed_launch` (1
claimed, 29 ready). At minute 62, the synthetic PR snapshot (minute 58) is
four minutes old (past the three-minute freshness limit), so both
repositories report `UNKNOWN` (`dispatcher` stale) with null deficits.

### Calling from an existing planning pass

Keep #162 `Spec` and `Entry` objects in memory inside the trusted planning
boundary; do not write raw digests or vault names to shared files. Wrap
each repository's four receipt feeds with `source(observed, data,
complete=...)` on the same minute clock as the queue bundle:

```python
from integrations.queue_export.reconcile import (
    EntryRecord, LaunchRecord, ReleaseRecord, SpecRecord, reconcile, source,
)

refill_input, refill_report, audit = reconcile(
    bundle,
    {
        "demo/apple": {
            "specs": source(60, [SpecRecord("demo/apple", vault, "work-00", "attempt-0", spec)]),
            "launches": source(60, [LaunchRecord("demo/apple", "work-00", "attempt-0", "started", "launch-0")]),
            "entries": source(60, [EntryRecord("demo/apple", vault, "work-00", "attempt-0", "launch-0", entry)]),
            "releases": source(60, []),
        },
    },
    now=60,
    max_age=20,
)
```

`reconcile` never mutates inputs, changes ownership, releases leases or
starts workers. It folds every preserved hold into `refill_input` once per
issue (taking the union of active and preserved scopes) and calls
`scheduling.refill.report.preview(refill_input, now)` unchanged.
Launch IDs are local to a repository. Two attempts claiming the same ID
within one repository conflict, while independent repositories can reuse
that ID. Every `replaces` reference identifies a predecessor to check.
An invalid or ambiguous successor spec cannot authorize a handoff, and
releasing that successor leaves the predecessor's hold intact.

### Attempt classifications

| Classification | Meaning | Hold behavior |
| --- | --- | --- |
| `confirmed_entry` | Valid #162 `Spec` and `Entry` (neither from a future feed) confirm within `max_age` and review expiry, and `launch_id` matches a `started` launch. Works before any PR exists. | Preserved until authoritative release. |
| `awaiting_entry` | Valid #162 `Spec` and `started` launch with `launch_id`, and a complete, fresh `entries` feed observed at or after `launches` reports no worker entry yet. | Preserved until authoritative release. |
| `replaced_attempt` | Superseded by an acyclic retry on the same `(repository, issue)` via a valid spec's explicit `replaces` edge (predecessors named only in `replaces` are also reconciled) or a currently active lease in a valid `assignments` snapshot covering an already-expired lease (`Spec.rendered_at` alone never establishes succession). | Hands off to the retry only with authoritative succession and complete, fresh, unambiguous, non-colliding `specs`, `launches` and `entries` feeds covering any spec or lease-expiry cutoff and verifying no launch/entry occurred; otherwise preserved until authoritative release. |
| `failed_launch` | Launcher reported `status="failed"` in a complete, fresh `launches` feed with verified absence of worker entry (`entries` complete, fresh and `>= launches`), or a valid `Spec` with a known observation minute has verified absence in complete, fresh `launches` and `entries` feeds observed at or after `specs`. | Preserved until authoritative release. |
| `insufficient_evidence` | Missing, partial, stale, future, contradictory or mismatched records (including unavailable worker receipt, missing/colliding `launch_id`, invalid scope, or #162 `stale`/`changed`/`missing`). | Preserved until authoritative release. |

### Missing data vs negative results and access boundaries

- **Missing data vs negative result:** An empty list with `complete: true`
  and a fresh `observed` minute at or after the upstream feed (`entries >=
  launches` for `awaiting_entry` and `failed_launch` after `status="failed"`;
  `launches >= specs` and `entries >= specs` for unlaunched `failed_launch`)
  is a verified negative result. An omitted feed, `data: null`,
  `complete: false`, a stale/future minute, an older observation minute or
  an explicit `EntryRecord(..., entry=None)` cannot establish verified
  absence and yields `insufficient_evidence` with the specific deficient
  records listed in `missing_records` (including on `replaced_attempt` rows
  whose handoff is blocked by missing feeds). Positive, non-future #162
  worker entry receipts that pass freshness (`max_age` and review expiry)
  and launch-identity checks can still yield `confirmed_entry` even when
  the `entries` feed is `partial` or `stale`, while attempts without a
  positive entry remain `insufficient_evidence`. Likewise, `has_open_pr`
  reports `true` for a non-future open PR witness, `false` only when `prs`
  verifies absence, and `null` when `prs` is missing, partial, stale or
  future. Expired leases without receipt records are omitted only when
  `specs`, `launches` and `entries` all verify absence at or after both
  `assignments.observed` and the lease `expires` minute; that same cutoff
  also applies before an explicitly replaced expired lease can hand off its
  hold.
- **Inventory gating and exported freshness:** A missing, partial, stale or
  future `specs`, `launches` or `entries` feed makes that repository's
  inventory `unknown`. Each feed can be the only evidence of a hold.
  The audit retains observed claims and lists source gaps in `problems`.
  An unavailable `releases` feed leaves holds in place and still permits
  ready counts. The oldest minute in `refill_input`'s `observed.dispatcher`
  calculation includes all three hold sources, even when empty, and
  `releases` whenever a release removes a hold. This lets replay detect
  when those observations become stale. An unscoped receipt hold
  fails closed with `missing_scope` even if an unrelated claim or open PR
  exists for the issue; a hold on a completed issue fails closed with
  `claimed_and_completed`. PR-only and dispatcher-only claims are included
  in issue-level audit counts, with `counts.issues.held_in_queue` matching
  `scheduling.refill` `inventory.claimed` and `counts.issues.held_external`
  tracking out-of-queue reservations separately. When a replaced attempt
  still holds the issue after a retry is released, the issue summary
  surfaces the still-held attempt in `held_attempts` and `current_attempt`.
- **Authoritative release:** Only a non-future `ReleaseRecord` from a
  complete, fresh `releases` feed releases a receipt-only hold for that
  specific `(repository, issue, attempt)`. It never cancels an active
  `assignments` lease, a `dispatcher` claim or an open PR.
- **Access boundaries and privacy:** Every record is validated against its
  repository key, and #162 `Spec`/`Entry` scopes are verified via
  `delivery_receipts.worker_entry` and `delivery_receipts.report`. No vault
  names, SHA-256 digests, snapshot checksums, prompt text or cross-repo
  details are emitted in `refill_input`, `refill_report` or `audit`. The
  CLI writes audits with mode `0600` and refuses to overwrite existing files.
- **Limitations:** Reconciliation is passive and offline. It trusts the
  caller's authorization, feed completeness, launcher status, launch IDs
  and authoritative release records. Silent omissions, unrecorded external
  claims, clock skew between minute snapshots and Unix-second receipts, and
  live worker execution are not detected or verified here.
