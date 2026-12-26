# Read-only worktree inventory

Run from the repository root on Linux with Python 3.9+ and Git (tested with
Git 2.43). All checks run offline using synthetic repositories, disposable
homes and the Python standard library.

```sh
python3 -m unittest discover -s examples/replay
python3 -m unittest discover -s workers/worktree_inventory -v
python3 -m unittest discover -s workers
```

This tool is **strictly read-only**. It inspects only explicitly supplied
worktree paths and lease exports, attributes physical disk usage, shows active
owners and unpushed commits, and computes a conservative reclaim estimate. It
never deletes, prunes, moves, modifies, or suggests automatic removal of any
worktree or file.

## Try a synthetic inventory

This self-contained shell example uses `workers/leases.py` in an isolated
temporary home to create one clean landed worktree with build output and one
worktree with an ignored untracked draft, then inventories both read-only:

```sh
(
  set -eu
  root=$(mktemp -d)
  trap 'rm -rf "$root"' EXIT
  export HOME="$root/home" GIT_CONFIG_NOSYSTEM=1 GIT_CONFIG_GLOBAL=/dev/null
  mkdir -p "$HOME" "$root/leases"
  git init -q --bare -b main "$root/origin.git"

  read -r wt_clean wt_draft <<EOF
$(python3 -c 'import sys
from workers.leases import Leases
leases = Leases(sys.argv[1])
a1 = leases.claim("SYNTH-1")
a2 = leases.claim("SYNTH-2")
leases.complete(a1.attempt_id)
leases.complete(a2.attempt_id)
print(a1.workspace, a2.workspace)' "$root/leases")
EOF

  git init -q -b main "$wt_clean"
  git -C "$wt_clean" remote add origin "$root/origin.git"
  printf 'target/\ndrafts/\n' > "$wt_clean/.gitignore"
  printf 'print("ok")\n' > "$wt_clean/app.py"
  git -C "$wt_clean" -c user.name=Fixture -c user.email=fixture@example.invalid add .gitignore app.py
  git -C "$wt_clean" -c user.name=Fixture -c user.email=fixture@example.invalid commit -q -m init
  git -C "$wt_clean" push -q -u origin main

  git clone --no-hardlinks -q "$root/origin.git" "$wt_draft"

  mkdir -p "$wt_clean/target" "$wt_draft/target" "$wt_draft/drafts"
  dd if=/dev/zero of="$wt_clean/target/build.o" bs=1024 count=32 2>/dev/null
  dd if=/dev/zero of="$wt_draft/target/build.o" bs=1024 count=32 2>/dev/null
  printf 'local draft notes\n' > "$wt_draft/drafts/notes.md"

  python3 -m workers.worktree_inventory \
    --worktree "$wt_clean" \
    --worktree "$wt_draft" \
    --lease-export "$root/leases/leases.sqlite" \
    --base-ref origin/main
)
```

## Use it from the existing workflow

1. **Gather explicit inputs.** Supply each worktree path with `--worktree PATH`
   (repeatable) and each lease export with `--lease-export PATH` (repeatable).
   The tool never scans parent directories or discovers unrequested paths.
2. **Consume existing lease stores read-only.**
   - **SQLite (`workers/leases.py`):** pass `leases.sqlite` directly. The reader
     opens SQLite with URI `?mode=ro` and `PRAGMA query_only = ON`, reads
     `clock` and `attempts`, and maps each attempt to `<db_parent>/<attempt_id>`
     without creating lock, WAL, or journal files.
   - **JSON / JSONL exports:** pass an exported snapshot from an external
     scheduler. JSON files accept a list of lease objects or an object with
     `{"clock_minute": <int>, "leases": [...]}` (`attempts` is also accepted).
     JSONL files accept one lease object per line. Each record requires
     `worktree` (or `workspace`) and `state` (`active`, `completed`,
     `cancelled`, `expired`, or `released`), and may include `attempt_id`,
     `issue`, `issue_state`, `owner`, `expires`, `clock_minute`, `pid`, and
     `stale_heartbeat`.
3. **Pass `--base-ref` when needed.** By default, Git checks `@{upstream}` and
   `origin/HEAD` / `origin/main` / `origin/master`. For checkouts without a
   remote-tracking base ref, pass `--base-ref REF` explicitly so landed commits
   can be verified without assuming a default.
4. **Inspect the output before any manual decision.** Use `--json` for
   machine-readable reports or the default text summary for operator review.
   Every reclaim estimate is observational accounting only and requires
   operator review under the deployment's own policy.

## Disk attribution and physical byte reconciliation

Physical disk usage is measured from `os.lstat().st_blocks * 512` (never
following symlinks) and deduplicated by `(st_dev, st_ino)`. Logical byte sizes
(`st_size`) are reported separately.

- **`build_output`**: Gitignored regular files (and pure build directories)
  matching a conservative allowlist of build/cache directories (such as
  `target`, `build`, `dist`, `node_modules`, `__pycache__`) or compiled
  artifact suffixes (such as `.o`, `.a`, `.so`, `.pyc`, `.rlib`, `.wasm`).
- **`tracked_work`**: Files tracked in the Git index and non-symlink Git
  metadata (`.git` directory or linked `.git` pointer file).
- **`unknown`**: Everything else — including unignored untracked files,
  **gitignored untracked drafts** (such as `drafts/` or `*.draft.md`),
  untracked symlinks, special files, and all contents of any worktree whose Git
  state is unavailable or uncertain.

Every unique inode across all supplied worktrees is reconciled exactly once:

- `sum(worktree.physical_bytes_referenced) - cross_worktree_duplicate_bytes == total_unique_physical_bytes`
- `exclusive_physical_bytes + shared_unique_physical_bytes == total_unique_physical_bytes`
- `attribution.build_output_bytes + attribution.tracked_work_bytes + attribution.unknown_bytes == total_unique_physical_bytes`
- Shared hardlinks (seen in multiple supplied worktrees, or regular files whose
  `st_nlink` exceeds observed links within the worktree) are counted once in
  reconciliation and excluded from every worktree's reclaim estimate.

## Missing data vs. negative results

| Signal | Missing / uncertain data (always excluded) | Negative result (verified) |
| --- | --- | --- |
| Lease history | `missing_export` (no export given), `missing_record` (worktree absent from export), `unreadable_export`, `conflicting_records`, or `expired` (stale heartbeat alone does not confirm process exit) | `inactive` with `has_active_owner: false` (explicit `completed`, `cancelled`, or `released` record with no active or expired record) |
| Unpushed commits | `missing_reference` (`count: null`) when neither upstream nor base/remote ref exists, or `uncertain` on Git error | `verified_none` (`count: 0`) against a named ref, plus `landed_in_base.status: "landed"` |
| Active processes | `unavailable` (`/proc` unreadable or zero processes inspected), `skipped` (`--no-process-scan`), or `uncertain` lease PID check | `none_observed` across all processes readable under the caller's OS permissions (see visibility boundary below) |
| Worktree files | `unknown` files (including ignored untracked drafts), external symlinks, unreadable entries, or mid-scan mutations | `unknown_bytes == 0`, clean Git status, no stashes/locks, no external links |

## Access boundaries and limitations

- **No link following:** Symlinks inside worktrees are never traversed or
  `stat()`ed; symlinked worktree roots, symlinked `.git` entries, and
  symlinked lease exports are refused without following them. Linked worktrees'
  `.git` pointer files are validated bidirectionally against their admin
  directory (`commondir`, `HEAD`, and `gitdir` back-pointer) for read-only Git
  queries, while disk traversal never walks outside the linked worktree root.
- **Standalone repos with linked worktrees:** When a standalone checkout's
  `.git/worktrees/` contains registered linked worktrees, the standalone
  checkout is flagged `linked_worktrees_present` and excluded from reclaim
  estimates because it hosts the shared common Git object store.
- **Process visibility boundary:** `/proc` inspection reads only `cwd`, `exe`,
  `fd/*`, and `maps` targets matching the explicitly supplied worktrees; it
  never reads process environments or command lines and never sends signals.
  Under unprivileged Linux accounts, processes owned by other UIDs or marked
  non-dumpable (`PR_SET_DUMPABLE=0`) return `EACCES` and are reported in
  `process_scan` (`other_uid_uninspected_count`, `same_uid_unreadable_count`)
  rather than bypassed. Thus `none_observed` means no readable process held a
  reference at scan time, not a global proof across other UIDs or namespaces.
  Supplying `pid` in lease exports additionally performs a read-only `kill(pid, 0)`
  existence check (treating `EPERM` as alive).
- **Point-in-time snapshot:** Filesystem traversal, Git queries, lease reads,
  and `/proc` checks cannot form an atomic kernel snapshot. A brief post-scan
  re-stat detects mid-scan file mutations, but activity starting after the
  inventory finishes is outside its observation window.
- **Trusted repository assumption:** Git runs with `GIT_OPTIONAL_LOCKS=0`,
  `GIT_ALLOW_PROTOCOL=""`, `GIT_CONFIG_NOSYSTEM=1`, `GIT_CONFIG_GLOBAL=/dev/null`,
  `core.fsmonitor=false`, and `core.hooksPath=/dev/null`, but Git still reads
  local repository configuration inside `.git/config`. Run this tool only on
  operator-controlled repositories, not untrusted checkouts.
- **Linux `/proc` & POSIX `st_blocks`:** Live process scanning assumes Linux
  `/proc`, and physical byte accounting relies on POSIX `st_blocks * 512`
  (copy-on-write reflinks or filesystem compression are not separately measured).
- **No interface changes:** Existing modules (`workers/leases.py`,
  `examples/replay/`) are untouched. If a future dispatcher adds a public
  read-only export method to `Leases`, this package can consume it directly.
