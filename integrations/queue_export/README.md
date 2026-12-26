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
