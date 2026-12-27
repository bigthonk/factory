# Observe a held worktree

When the [dispatcher observer](../dispatch_observer/) shows a hold and the
worker has no PR, keep the hold. Ask the current owner for the outstanding
attempt and generation, its authorized workspace and a private, **current**
export for that workspace. The issue ID alone is insufficient. Use the same
reader's access for every source. Never take arguments from task text,
logs or the checkout being observed.

Run from a separate trusted Factory root on local POSIX with Python 3.9+.
Here `WORK` is the approved worktree root, `OWNER` the export file and
`NOW` the current whole Unix minute from an independent clock. Supply the
expected attempt and producer generation from the dispatch handoff.

```sh
python3 -B -m operations.worker_progress.observe --workspace "$WORK" \
  --owner "$OWNER" --attempt a --generation 2 --minute "$NOW"
```

For a linked worktree, also supply `--common-dir "$COMMON"` only if the
shared Git metadata directory is independently authorized. Use physical
paths through trusted parents. Keep the export in a trusted private directory
outside both checkouts, protect stdout equally and keep the association
private. The [classifier's report](README.md#interpret-the-report) gives
advice only. Nothing renews, releases, cleans up or restarts a worker.

## What the owner exports

This local input combines the assignment, latest heartbeat and CI snapshot
in one atomic publication. For example, at synthetic Unix minute 20 the
following describes a running check. Replace the fictional device, inode,
revision and times with measured values.

```json
{
  "attempt_id": "a", "generation": 2, "observed": 20,
  "workspace": {"device": 1, "inode": 42},
  "lease": {"state": "active", "expires": 25},
  "launch": {"pid": 42, "instance": "run-1"},
  "heartbeat": {"pid": 42, "instance": "run-1", "observed": 20},
  "ownership_replies": [12, 16],
  "stage": "check", "started_ns": 120000000000,
  "base_head": "aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa",
  "artifacts": ["src/output"],
  "run_id": "check-1",
  "ci": {
    "attempt_id": "a", "generation": 2, "run_id": "check-1",
    "head": "aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa",
    "observed": 20, "running": true, "completed": null
  }
}
```

- Have the trusted producer authorize one repository and one stage execution.
  Publish at a stable workspace-specific path **before** handing the workspace
  to a different owner. Invalidate on revocation. A detached copy of an old
  attempt cannot detect replacement. Bind the workspace at assignment with
  `os.stat(workspace).st_dev` and `st_ino`. Increase the nonnegative
  generation on restart and use a fresh attempt ID on retry.
- Follow the [existing export rules](README.md#use-alongside-the-dispatcher)
  for the lease, original process identity, heartbeat, unchanged reply
  times and inventory minute. Use whole Unix minutes across sources,
  translating any simulation clock consistently. Keep missing records null.
  At stage entry save the full lowercase Git HEAD as `base_head` and record
  `started_ns` in Unix **nanoseconds** to separate edits within that minute.
  Preserve both across polls.
- For `implement`, set `run_id` and `ci` to null. For `check`, provide
  the expected run ID separately from the CI record. Require the same
  attempt, generation, run, current HEAD and stage interval. The producer
  must bind the run to this repository and execution. Use `running: false`
  for verified inactivity and `completed` for the original result minute,
  including failures. Null completion means verified no result yet. If
  status or result coverage is unavailable use `ci: null`. A missing or
  mismatched run leaves check evidence unknown. A linked status poll never
  advances progress. Use the original classifier for review results or
  independently confirmed exits.
- For the [batch command](batch.md#prepare-the-roster), optionally include
  `ci.job` with an opaque `repository` ID and positive integer `run_attempt`
  and `job_id` bound to the exact job. Omit it for run-only status.
  The single-worker command validates this field without reporting it.
- List only authorized, relevant regular files under `artifacts`, including
  untracked work. Use slash-separated components of up to 128 ASCII letters,
  digits, dots, underscores or hyphens, with no leading dot. No discovery
  or globs. Use `[]` when HEAD covers all relevant workspace output and
  `null` for incomplete coverage. Include newly created files as the
  inventory changes. Do not silently drop deleted output or earlier results
  when that would lose the last event. Use the prepared projection instead
  if history is required.

## What counts

The reader checks the expected attempt, generation, freshness, active lease
and workspace identity before collecting. It reopens the workspace and
rereads the same owner path afterward. A replacement, changed export or
lost binding yields a short `unknown_snapshot` report with
`missing: current_owner`. Refresh and retry even if a heartbeat update alone
caused the change. Missing or expired leases and stale snapshots go directly
to the classifier without reading the worktree. Reports exit 0. Malformed
exports, including repeated or extra fields, exit 2 without a report. Use
a caller-owned regular UTF-8 JSON file of at most 64 KiB, mode 0600.

The adapter runs no Git or shell commands. It reads only HEAD and loose
branch references, plus the Git directory pointers for linked worktrees.
Linked layouts require the usual absolute pointer and backlink. It checks
HEAD twice. It uses the loose ref's modification time for a revision that
differs from the baseline, or HEAD's own time when detached. For files it
uses only modification times after entry, never contents. The latest such
event is rounded down to a minute. An unchanged baseline and complete
inventory with no events give an empty stage. Missing files, symlinks,
hard links, unsupported refs (including packed-only branches), moving HEAD
or events later than the inventory leave coverage unknown. A linked running
check remains visible even with missing artifact coverage.

Use ordinary trusted Git metadata, reliable timestamps and a dedicated,
stable local workspace. A ref move or file touch can resemble work. Resets,
preserved timestamps, coarse clocks and edits between samples can hide it.
This checks neither object contents nor authorship. It cannot authenticate
the exporter, detect rollback between calls, prevent concurrent changes
or see a transfer the producer failed to publish. Recheck authority before
using a result.

## Offline verification

Run the [replay commands](README.md#replay) with Git 2.28+ available on the
system default path. The adapter tests use temporary homes and disposable
standalone and linked Git worktrees. They date a real new commit at minute
17, an uncommitted edit at 14 and an untracked file at 18. Polling again at
22 keeps the latest file at 18. Replacing the attempt during collection
discards the observation.
