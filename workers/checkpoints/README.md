# Resume a local investigation

Run from the repository root on Linux with Python 3.9+ and Git (tested with
2.43). Git must be on Python's `os.defpath` because the observer discards
the caller's search path. These offline tests use disposable homes and
fictional local commits.

```sh
python3 -m unittest discover -s examples/replay
python3 -m unittest discover -s workers/checkpoints -v
python3 -m unittest discover -s workers
```

The interruption test sends SIGKILL to a separate writer after it flushes the
new snapshot and before it replaces the old one. Both previous checks survive.
Moving the local base while leaving HEAD alone invalidates both. The expiry
test recreates the same commits in a new workspace and replays the old writer.

## Try a handoff

This shell example claims an attempt through [Leases](../README.md), prepares
a standalone checkout in its workspace and saves one synthetic result. It
prints the handoff before and after moving the local base branch.

```sh
(
  set -eu
  root=$(mktemp -d)
  trap 'rm -rf "$root"' EXIT
  export HOME="$root" GIT_CONFIG_NOSYSTEM=1
  attempt=$(python3 -c 'import sys
from workers.leases import Leases
print(Leases(sys.argv[1]).claim("A").attempt_id)' "$root")
  work="$root/$attempt"
  git init -q -b main "$work"
  git -C "$work" -c user.name=Fixture -c user.email=fixture@example.invalid commit -q --allow-empty -m base
  git -C "$work" checkout -qb topic
  git -C "$work" -c user.name=Fixture -c user.email=fixture@example.invalid commit -q --allow-empty -m topic

  python3 -m workers.checkpoints handoff "$root" "$attempt" > "$root/before"
  python3 -c 'import json, sys
before = json.load(sys.stdin)
progress = {"completed": ["trace-input"], "next": "inspect-output",
            "checks": {"parser": {"result": "pass", "evidence": "evidence-7"}}}
print(json.dumps(dict(version=before["version"], tree=before["tree"], progress=progress)))' \
    < "$root/before" | python3 -m workers.checkpoints save "$root" "$attempt"
  python3 -m workers.checkpoints handoff "$root" "$attempt"
  git -C "$work" branch -f main HEAD
  python3 -m workers.checkpoints handoff "$root" "$attempt"
)
```

## Use it in the workflow

The trusted dispatcher owns a private lease root (mode 0700). Give each
attempt its own checkout. Run the command from the dispatcher's trusted
Factory repository root, supplying the lease root and **current** attempt
ID. It locates the attempt workspace automatically. Use the same local
`--base BRANCH` (default `main`) for **every** save and handoff in an
investigation. The snapshot stores only the commit ID. Switching branches
can hide movement of the original branch if the new one still points to
that commit. No fetch, lease renewal or time advance occurs. Keep using the
existing heartbeat and simulated clock.

1. Before investigating, call `handoff(leases, attempt_id, base="main")` from
   `workers.checkpoints` or run the handoff command. Keep its top-level
   `version` and `tree` for the next save.
2. At each completed step, call
   `save(leases, attempt_id, version=version, tree=tree, progress=progress)`
   or send the same three fields as one JSON object on standard input.
   Replace the whole snapshot and retain the returned new version. Include
   only results obtained on that tree. After edits, observe again and rerun
   affected checks. A changed observation or a stale version rejects the save.
3. After interruption, stop the old process before reusing a workspace.
   Read again, including after an ambiguous save. Continue at `progress.next`
   only for reusable work. Check the lease again before acting or completing.

| Handoff status | What the reader knows |
| --- | --- |
| `missing` | No saved checkpoint. A null tree separately means Git observations were unavailable. |
| `reusable` | Same active lease, base and HEAD, clean at both observations. Keep the completed steps and check outcomes, including failures. |
| `invalidated` | Use the snapshot as history only. Rerun the checks. Reasons identify a moved base or HEAD, dirty saved or current state, unavailable tree or expired source lease. A defensive check also flags inconsistent path lists on otherwise matching clean snapshots. |

A retry gets the newest available snapshot from the **same issue** when it
has none of its own. Even with identical commits that history is invalidated.
Version zero starts the new lease. Never open an expired workspace to recover
a checkpoint. Inactive attempts, unavailable storage and corrupt records
return errors (nonzero CLI exit). There is no fallback to older evidence
after a read error. Corrupt history can block a retry's first handoff.
Stop the affected workers and have the dispatcher quarantine the damaged
`<attempt_id>.json` in private storage once its source lease has expired.
Read again under the current lease and repeat any unverified work. Never
reset a live lease's version by moving its checkpoint.

## Local format and limits

- `checkpoint` contains the source attempt, version, observed tree and progress.
  The tree holds full base and HEAD commit IDs, a dirty flag and the sorted
  union of base-to-HEAD changes and Git status paths (including staged and
  nonignored untracked files). Missing refs, unsupported names or excessive
  output yield a null tree and prevent saving. Git output is capped at 32 KiB
  per command, with at most 128 relative paths of 200 ASCII characters each
  using letters, digits, dot, underscore, hyphen and slash.
- `completed` holds up to 64 distinct step IDs. `next` identifies one
  unresolved step. `checks` maps up to 64 IDs to `pass` or `fail` results
  with an evidence ID (`evidence-` and 1–10 digits) or null. Absent checks
  are unknown. Null evidence means no reference was supplied. IDs start
  with a lowercase letter and use lowercase letters, digits and hyphens
  (40 characters maximum). Use public, non-sensitive labels and filenames.
  No free-form field, command, transcript or check output is accepted.
  The format cannot detect secrets deliberately encoded in valid names.
  Evidence is never opened. Resolve it only under the original access policy.
- Each JSON request and saved snapshot is limited to 64 KiB. Publication
  uses a private file, fsync and atomic rename under the lease write lock.
  A crash can leave one ignored staging file per attempt until the next save.
  Dispose of records with the simulated lease root. This local adapter uses
  `Leases._transaction` and reads the existing attempts and clock tables so
  expiry cannot race publication. A public transaction callback would remove
  that private dependency. No shared schema changes are needed.

This is a local simulation for trusted standalone repositories with ordinary
Git settings and a single dispatcher security boundary. Keep the root,
database and Git metadata under dispatcher control. Do not use untrusted
Git configuration, filters, sparse checkouts, hidden index changes or linked
worktrees. The API is not a sandbox against another process with filesystem
access. Keep the checkout stable during observations and checks. Git and the
lease database cannot take a joint snapshot. Ignored files, changes between
observations, external dependencies and remote branch movement are outside
the comparison. Results convey no authority to merge or skip required gates.
