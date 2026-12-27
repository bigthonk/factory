# Read-only worktree inventory

Run from the repository root on Linux with Python 3.9+ and Git. Reading SQLite
requires Python 3.11+ with `sqlite3.Connection.deserialize`. JSON and JSONL
also work without that feature. No accounts, network access or dependencies
outside the standard library are required. The live C test uses a local
`cc` when available.

## Run the offline checks

```sh
python3 -m unittest discover -s examples/replay
python3 -m unittest discover -s workers/worktree_inventory -v
```

The tests create synthetic remotes, isolated Git homes and disposable worktrees.
They exercise a real compiler waiting on input and a simulated writer with an
open file outside its working directory. Tests requiring complete process
visibility use a synthetic process tree or a controlled PID list with real
Linux process files. The CLI also runs against the full visible process table.
A separate check compares the
inventory against an independent count of allocated blocks.

## Observe an existing workflow

Use the workspace paths from the attempts returned by `workers.leases.Leases.claim`.
Run from outside those worktrees so the observer's own working directory does
not count as an active reference. In the example, set `WORKTREE` and
`LEASE_ROOT` to the checkout and the original lease store directory.

```sh
python3 -B -m workers.worktree_inventory \
  --worktree "$WORKTREE" --lease-export "$LEASE_ROOT/leases.sqlite" \
  --base-ref origin/main --json
```

Expect a **zero estimate** when access controls hide any visible user process's
descriptors or maps. On a shared or restricted host this is common, even for a
clean, landed branch. The report still provides attribution and ownership.
Keep the existing access boundaries.

Repeat either path option for multiple inputs. Omit `--json` for a text
summary. The CLI prints the report and exits 1 for inaccessible roots,
unreadable entries or failed exports. Other exclusions such as incomplete
process visibility are in the report and do not imply a CLI failure.
The observer never calls lease lifecycle methods, changes a checkout,
fetches, or recommends automatic removal. It produces a point-in-time estimate
for manual review. No issue status or heartbeat alone makes a path eligible.

- Supply a stable, sidecar-free rollback-mode `leases.sqlite` from the existing
  workflow. The reader queries a private in-memory copy with query-only mode.
  It rejects WAL databases, journals, unreadable files and missing tables.
  The workspace for each row is the export's parent joined with `attempt_id`.
  Moving the export elsewhere breaks that association.
- Alternatively supply a JSON array, a JSON object with `leases` or `attempts`
  and an optional integer `clock_minute`, or a `.jsonl` file with one record per
  line. Each record needs `worktree` (or `workspace`) and `state`. Relative
  workspace paths are relative to the export directory. Optional fields are
  `attempt_id`, `issue`, `issue_state`, `owner`, `expires`, `clock_minute`, `pid`
  and `stale_heartbeat`. Exports are limited to 10 MiB each.

```json
{"leases":[{"worktree":"checkout-a","state":"completed"},{"worktree":"checkout-b","state":"active","owner":"fixture-b"}]}
```

## Interpret the estimate

| Evidence | Enough to continue | Reasons to exclude |
| --- | --- | --- |
| Lease | Explicit `completed`, `cancelled` or `released` history | Active or expired lease, missing export or record, conflicting data, unresolved alias, export changing during the scan |
| Git | Clean index and checkout, landed HEAD and no observed unpushed commits | Local changes, stash, locks, main checkout hosting linked worktrees, missing remote evidence, unsupported Git layout |
| Processes | `none_observed` across visible userspace processes | Active reference, unreadable PID or descriptor, partial visibility, unavailable or skipped scan |
| Files | Complete traversal with no unknown inodes or observed mutations | Unknown files including zero-byte drafts, nested mounts or repositories, symlinks and special files |

A missing owner observation has `has_active_owner: null`. An explicit inactive
record has `false`. Similarly, `unpushed.count: null` and an uncertain process
scan differ from a verified zero or a complete scan with no matches.
`--no-process-scan` always excludes estimates. Inspect `exclusion_reasons`
and `path_exclusion_reasons` for each worktree.

Only **exclusive build files** contribute. Ignored regular files must match
both a known directory such as `build` or `target` and an artifact suffix such
as `.o`, `.rlib` or `.pyc`. Directory blocks count toward attribution only. Names are a
heuristic and cannot establish provenance. An ignored `build/notes.md` is
unknown. Tracked files and Git metadata are attributed to `tracked_work` and
never enter the estimate. Unclassified entries are `unknown`. When Git cannot
be inspected safely the entire worktree is unknown.

Physical bytes are `st_blocks * 512`, counted once per device and inode.
An inode referenced across worktrees or with more links than observed in a
worktree contributes zero to reclaim. Multiple names within one worktree
count once. Mixed categories prefer unknown, then tracked work. The fleet
totals satisfy these identities for a stable, fully readable snapshot.

- Referenced bytes summed across roots minus cross-worktree duplicates equal unique physical bytes.
- Exclusive plus shared unique bytes equal unique physical bytes.
- Build output plus tracked work plus unknown bytes equal unique physical bytes.

## Access and observation limits

- Supply only trusted, operator-controlled repositories and exports. Workspace
  paths in lease records are checked for directory identity and aliases without
  walking their contents. The inventory walks only named roots. It refuses
  symlink components and parent traversal in inputs. Linked worktrees require
  the standard absolute Git pointer, matching back-pointer and `../..` common
  directory. Their common Git metadata is inspected for safety and Git history,
  and counted only when its own checkout is supplied.
- Git runs with isolated configuration, optional locks disabled and protocols
  blocked. An allowlist of local settings excludes includes, external filters
  and other unsupported settings. Shallow, split-index and alternate object
  stores are unsupported. Raw tracked bytes and executable mode are compared
  with the index, so line-ending conversions may cause conservative exclusions.
  Pushed history is relative to **local remote-tracking refs**, which can be
  stale. Landing uses `origin/HEAD`, `origin/main` or `origin/master` in order,
  or the supplied remote-tracking base. Local branches alone cannot prove a
  push. Up to 20 unpushed HEAD commit IDs are shown in JSON.
- Linux process checks compare visible working directories, executables, open
  descriptors and memory maps to the supplied paths, including the caller's.
  Only matching relative paths are reported. A lease PID also receives a
  signal-zero existence check. No command lines or environments are read.
  Hidden processes, other namespaces and path aliases may be invisible.
  For a missing working directory or executable, the observer checks the
  kernel-thread flag and single-threaded zombie state in the PID stat record.
  Missing links are expected in those two cases. Only positively identified
  kernel threads are outside the userspace scan. Their readable references
  remain exclusions, and incomplete kernel observations are counted separately
  as kernel_thread_partial_count. Inaccessible userspace processes and tasks
  whose kind cannot be established still block estimates on any read failure.
- Git is resolved by absolute path in /usr/bin, /bin and `/usr/local/bin`.
  A warning from a successful Git query is treated as uncertain because Git
  can warn and omit unreadable entries while exiting successfully.
- The observer rechecks all entries and lease exports. Filesystem, Git and
  process observations are not atomic. They cannot detect every concurrent
  change or defend against malicious replacement during Git subprocesses.
  Unreadable and mounted subtrees leave disk totals incomplete. Reflinks,
  compression and storage-level deduplication are outside inode accounting.
