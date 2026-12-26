# Check proposed assignments for path conflicts

From the repository root, with Python 3.9+ and the standard library, run

```sh
python3 -m dispatcher.conflicts dispatcher/conflicts/queue.json
python3 -m dispatcher.conflicts dispatcher/queue.json
python3 -m unittest discover -s dispatcher/conflicts
```

The first command replays [30 synthetic proposals](queue.json). The second
reads the existing [planner sample](../queue.json). That sample has no PR
inventory, so the report shows the known overlaps and holds all proposals
with `unknown_active_scope`. Use `-` for JSON on stdin. Exit 0 means a report
was produced, even if everything was held. Malformed input exits 2 without
a plan.

## Before starting workers

1. Use the [dispatcher](../README.md) to check eligibility, capacity,
   prerequisites and budget. Take one consistent snapshot per repository.
   Add the plan's `assigned` array and the active PR file lists to a **copy**
   of that queue. For example, this complete synthetic export can be piped
   to the command.

   ```sh
   python3 -c '
   import json
   from dispatcher.plan import SAMPLE, plan
   queue = json.loads(SAMPLE.read_text())
   queue.update(assigned=plan(queue)["assigned"], active_prs=[
       {"number": 2, "files": [{"filename": "web/icons/edit.svg"}]}
   ])
   print(json.dumps(queue))' | python3 -m dispatcher.conflicts -
   ```

   Expect `search` and `changelog` together. PR 2 holds `icons` because
   `web/icons` includes `web/icons/edit.svg`.
2. Inspect `repositories[].unknown_active`, `stale_claims`, `held` and
   `collisions`. Reconcile stale work before dropping a claim. Expiry alone
   cannot establish that the worker stopped or the change landed.
3. Consider only the first batch for this pass. Refresh the export and
   recheck before each dispatch. Changes between preview and atomic claim
   can invalidate the result. This command never claims work, grants
   permissions, launches workers or changes planner decisions.

Supply only authorized, complete exports. Keep reports inside the same
access boundary as their inputs since they include raw paths and issue IDs.
For refused, truncated, stale or unavailable inventories, use `null` for
the affected list. Use `[]` only for a verified empty list. The command
cannot detect silent omissions. It reads no checkout paths, resolves no
symlinks, and calls no remote services. The existing GitHub outcomes adapter
doesn't provide file lists. The example simulates that evidence locally.

## Local queue extensions

Accept one queue (default repository `local`) or wrap multiple queues as
`{"repositories": [...]}` with a unique `repo` like `demo/api` on each.
Repository names are lowercased. Issue strings and paths are case sensitive.
Use one canonical ID per issue and one canonical name per repository.

| Field | Meaning |
| --- | --- |
| `tasks` | Required array of planner tasks. For a path-only export, supply `issue`, `reads`, `writes` and optionally `priority` and `waited` (both default to zero). |
| `assigned` | Optional array of planner assignment rows keyed by `issue`. Scopes and ranking come from the matching task. Omit to compare **all** tasks as proposals, including any blocked by other policies. |
| `claims` | Active dispatcher claims, with an optional boolean `stale` flag. The claim's own scopes stay reserved even if the queued declaration differs. |
| `active_prs` | Each has a positive integer `number`, optional associated `issue` and `files` projected to `filename`, optional `status` and optional `previous_filename`. Both sides of a rename are writes. Supply `status: "renamed"` for renames. |

Missing tasks for selected issues, absent or null reads or writes, and two
empty arrays cause `missing_declaration` for that proposal. A read-only
task declares its reads and explicit empty writes. Incomplete active claims,
missing claim or PR inventories, missing PR files and renames with an unknown
old path put the entire affected repository on hold. Known evidence stays
visible. The same issue already claimed or associated with an active PR is
held even without a path match.

## Matching and batching

- Plain scopes cover themselves and descendants by whole component, as in
  the planner. `.` covers the repository. Repeated separators and dot components
  collapse. No case folding or Unicode normalization applies to paths.
- Only this local export adds globs. `*` spans zero or more characters in a
  component, `?` spans one, and standalone `**` spans zero or more components.
  Globs match full paths, including dotfiles. A trailing slash also covers
  descendants. Declare `src/*` for direct children or `src/**` for the tree.
  Unsupported bracket and brace syntax, embedded `**`, absolute paths, drive
  prefixes, backslashes, NUL, parent traversal and surrounding whitespace
  are rejected in declarations. PR filenames match literally, including
  pattern characters. Use plain enclosing directories in the stock planner.
- Each matching scope pair gives both sources, modes and original claims
  plus one concrete common path. `example: true` marks a glob witness
  without a PR file observation. It can describe a future file. The matcher
  walks both patterns together, so two globs can conflict even in an empty tree.
  Broad scopes can overestimate conflicts, especially when a plain path
  intended as a file could also name a directory.
- Two reads (including shared test consumption) produce `shared_read`.
  Any write produces `hard`. An active conflict holds the proposal. Two
  incompatible proposals go in separate batches. Existing active overlaps
  also appear for inspection.
- Sort by dispatcher effective priority, longest wait, repository and issue.
  Take the earliest compatible batch for each proposal. This greedy preview
  compares all pairs for small queues. It does not optimize batch size or
  recheck non-path constraints.

## Synthetic replay result

Six of 30 proposals are held across two repositories. Two touch the old
and new sides of PR 41, three overlap claims (including one stale claim)
and one lacks a declaration. All 24 remaining proposals appear exactly
once in batches of **13, 8 and 3**. First-batch parallelism retains **13/30
(43.3%)** of the unrestricted queue, or **13/24 (54.2%)** of the eligible
proposals. The test independently lists 19 incompatible proposal pairs and
checks that none share a batch. These widths measure path compatibility
only. They do not predict speedup or available worker slots.
