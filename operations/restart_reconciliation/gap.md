# Reconcile attempts after a gap in visibility

Before merging a resume list into the current queue, run this offline
comparison alongside [restart review](README.md) and
[slot reconciliation](../slot_reconciliation/). Keep every hold. The
report never starts a worker, changes a lease or authorizes resumption.

## Replay

Run from the repository root on local POSIX with Bash and Python 3.9+.
The [synthetic example](gap_example.py) uses the observer's roster capture
at minute 60. It reads fresh assignments at 120 and GitHub outcomes at 121.
The producer has independently verified exit, inactive leases and no
outstanding resumes for Widgets a and c and Parts c by minute 120.

```sh
(
  set -eu
  umask 077
  export HOME="$(mktemp -d)" PYTHONNOUSERSITE=1 PYTHONDONTWRITEBYTECODE=1
  trap 'for name in snapshot bindings current first second; do
    if test -f "$HOME/$name"; then unlink "$HOME/$name"; fi
  done
  rmdir "$HOME"' EXIT
  python3 -m unittest discover -s examples/replay
  python3 -m unittest discover -s operations/dispatch_observer
  python3 -m unittest discover -s operations/restart_reconciliation
  for sample in snapshot bindings current; do
    python3 -m operations.restart_reconciliation.gap_example "$sample" > "$HOME/$sample"
  done
  for result in first second; do
    python3 -m operations.restart_reconciliation --gap "$HOME/snapshot" "$HOME/bindings" "$HOME/current" --minute 121 > "$HOME/$result"
  done
  cmp "$HOME/first" "$HOME/second"
  cat "$HOME/first"
)
```

| Repository | Issue | Saved attempt | Result |
| --- | --- | --- | --- |
| example/widgets | 8 | a | `independently_completed` through PR 20 at minute 90 |
| example/widgets | 9 | b | `continuing` despite a repeated export |
| example/widgets | 10 | c | `superseded` by d in owner generation 2 |
| example/parts | 10 | c | `waiting_for_proof` after reopen |

The tests also remove a page, add a competing claim and check the existing
GitHub adapter's output. Repeated reads produce the same report with
`automatic_restarts` zero. Replace the prior report on each read.

## Prepare the three private files

Use one authorized producer and access boundary, including for historical
records. Keep all files and stdout under trusted private directories outside
the checkout. Use new files with mode 0600 and a private pipe or `umask 077`
for output. Omit inaccessible data and mark coverage partial. Use canonical
repository keys and opaque issue, attempt, shard and revision IDs of 1–64
ASCII letters, digits, underscores or hyphens. Exclude text and identities.
These projections are local to this command.

1. Preserve the [version 2 observer snapshot](../dispatch_observer/)
   before advancing the heartbeat. Use the last verified `claims.json`.
   An incomplete refresh keeps the last complete attempts visible for
   inspection only. Legacy or unbound holds appear in `unbound_claims`.
   With no saved roster, supply `{"previous":null,"projects":{}}` for
   the second file. A binding outside the saved roster or on a different
   issue is an input error.
2. At that same trusted handoff, save a companion object with the exact
   `last_complete.previous` stamp in `previous`. Under `projects`, key by
   repository and then by saved attempt ID. The observer lacks the owner
   generation and revision. Project them from the original assignment,
   for example `{"issue":"8","generation":1,"revision":"head-a","pull":20}`.
   Use the exact PR head revision if published and include the positive
   PR number when known. Omit missing bindings or use null for unknown
   generations or revisions. Never fill these from fresh claims.
3. Prepare `current` using the [restart evidence](README.md#prepare-the-two-files)
   shape with only `generation` and `projects`. Use the independently known
   current dispatcher generation, unchanged or higher. Each project has
   `shards` and `github`. Inspect the replay files for full examples.

   - Use the saved expected shards. Project **outstanding** assignments,
     including pending resumes and unresolved inactive claims, across
     each shard. Use restart lease rows plus
     `generation` and `revision` from the current handoff. Like the
     [slot snapshot](../slot_reconciliation/), row generation tracks
     ownership. It must increase on replacement within an issue. It is
     independent of the shard's dispatcher generation.
   - Omit a predecessor as resolved history only after independently
     verifying an inactive lease, worker exit and no pending resume or
     other ownership hold. A landing, replacement or expiry alone cannot
     establish that. Otherwise retain its row with worker evidence and
     any known publication. If coverage is uncertain mark the shard
     incomplete. Every supplied row represents an outstanding claim,
     even a completed lease with an exited worker. Such a row alone keeps
     a landed attempt waiting. Alongside a replacement it flags a conflict.
     Confirm resolution with the owner and collect a fresh projection
     before interpreting a landing or replacement as decisive.
   - Pair `github.data` with the correct repository at collection. Use
     [GitHub outcomes](../../integrations/github/) JSON with both `issues`
     and `pulls`, including associations, reopen counts, checks revisions
     and landing records. The adapter lacks repository and owner IDs.
     Mark `complete` true only after verifying coherent, authorized
     coverage of all pages and associations. Use false for gaps, null
     data for missing sources and empty collections for verified absence.
   - Supply the current whole Unix minute independently as `--minute`.
     Use the same clock for all observations and expiries. Shards must
     postdate the saved watermarks. The oldest contributing GitHub read
     must follow every shard. All fresh observations must be within the
     last three minutes. Refresh if ownership changes during collection.

## Interpret the report

Read `gaps` and `inventory_complete` first. The flag covers the roster,
revision file stamp and assignment shards. Check GitHub gaps and individual
bindings separately. Even partial `assignments`
preserve observed claims. Absence is meaningful only for a complete
inventory. The report lists each saved attempt once per repository.

- `conflicting_ownership` flags multiple assignments, including across
  shards, reused attempt IDs across issues, or an incompatible claim
  without a newer generation. Identical copies within one shard collapse.
- `superseded` preserves a single newer active, unexpired lease even if
  the old revision landed or the attempt ID is unchanged. The newer
  generation supersedes the old lease. A confirmed exit of the replacement
  worker leaves ownership unresolved.
- `continuing` requires the same live attempt, owner generation and
  revision, an active unexpired lease and a clear open issue without a
  reopen or PR evidence. Continue tracking the existing worker.
- `independently_completed` requires no outstanding assignment and a
  closed issue with a confirmed PR association, merged PR, matching head
  and default-branch landing. The PR must match the saved number when
  known. Its UTC landing time must equal the adapter's first landing
  since the last reopen, after the saved watermark and by the GitHub
  observation. This verifies delivery independently of worker reports.
  It cannot establish authorship or acceptance of all requirements.
- `waiting_for_proof` covers missing or stale evidence, closure alone,
  unmatched revisions, unresolved exits, reopened work and ambiguous
  timing. Inspect the reason and collect new authorized evidence.

Reports exit 0 even with gaps. Unsafe files, duplicate JSON keys and
invalid input structure exit 2. The reader trusts coverage, clock alignment,
repository pairing and original bindings. It cannot detect rollback,
unreported changes, reverts or false attestations. Recheck with the
current owner before making any decision.
