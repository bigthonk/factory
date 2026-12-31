# Share one running check between worktrees

Several workers on one machine may ask for the same expensive check at the
same time. This opt-in wrapper runs it once if everything the callers declare
is identical, and gives each of them the actual output and exit code.
Anything it cannot establish runs separately, as it would without the wrapper.

Run from the repository root on Linux with Python 3.9+. Tests and demo use
real concurrent processes, temporary directories and synthetic projects.
They need no network, account or model.

```sh
python3 -m unittest discover -s workers/validation -v
python3 workers/validation/demo.py
```

The demo counts executions in a log that each check appends to. It prints one
JSON line per scenario with requests, killed callers, executions and the
longest wait among the rest.

## Try it with two worktrees

```sh
(
  set -eu
  root=$(mktemp -d)
  trap 'rm -rf "$root"' EXIT
  export HOME="$root" GIT_CONFIG_NOSYSTEM=1
  git init -q -b main "$root/one"
  printf 'echo run >> ../log; sleep 2; cat input\n' > "$root/one/check.sh"
  echo committed > "$root/one/input"
  git -C "$root/one" add .
  git -C "$root/one" -c user.name=Fixture -c user.email=fixture@example.invalid commit -qm base
  git -C "$root/one" worktree add -q --detach "$root/two"
  for tree in one two; do
    echo 'the same uncommitted edit' > "$root/$tree/input"
    python3 workers/validation/coalesce.py --state "$root/state" --scope demo \
      --root "$root/$tree" --exclude .git --tool 'cat --version' \
      -- sh check.sh &
  done
  wait
  echo "executions: $(wc -l < "$root/log")"
)
```

Both callers print the edited line. One status says `ran`, the other `joined`,
and the log has one execution.

## Use it in the workflow

A worker prefixes its local check. Nothing changes for anyone who does not.

```sh
python3 FACTORY/workers/validation/coalesce.py \
  --state STATE --scope PROJECT --exclude .git --exclude target \
  --tool 'cargo -Vv' --tool 'rustc -Vv' --tool 'cc --version' \
  -- cargo test --features fast
```

1. Choose one state directory per trust boundary, outside every checked root.
   It is created with mode 0700, and one that others can open is not used.
   Each lock and result must be a regular file owned by the caller with one
   link and no group or other permissions.
2. Give each project its own `--scope`. Only equal scopes ever share. Include
   the access level if workers on one project may see different things.
3. Name every tool the check depends on with a `--tool` command that prints
   its version. The command runs on every request.
4. Exclude what the check writes inside the root, and create those folders
   first (`mkdir -p target`). Adding or removing an entry in any other folder
   counts as a change, so the result would be withheld. An exclusion declares
   that the content cannot affect the result, so prefer a clean output folder
   over a stale one. A bare name matches at any depth and a path with a slash
   matches from the root.
5. Pass each needed variable with `--env NAME`. The check gets those and
   `PATH`, and no others.

Keep what the check reads inside the root. Use relative paths in check
arguments, variables (except `PATH`) and symbolic links. Absolute paths can
be redirected by moving a parent directory, even when they name this root.
They make the request unshared, as do paths that leave the root, even if
they lead back or do not exist. The wrapper cannot recognize every
way to write a path, or see what a script inside the root reads. If a check
reads an outside file without naming it, add a tool command that prints the
content, such as `--tool 'cat /shared/config'`.

From Python, call `run(Check(...), state)` in `coalesce.py`. It returns a
`Report` and raises `Cancelled` once the optional `cancel` event is set.

## Read the result

The check's output goes to the usual streams once it ends. The last line of
standard error is a JSON status after `coalesce:`.

| Field | Meaning |
| --- | --- |
| `verdict` | `passed` or `failed` is what a check that ended by itself reported. `none` means there is no result, which is neither. |
| `exit_code` | The check's own code, also used by the wrapper. Null without a verdict. The wrapper then exits with 125, or 128 plus the signal if cancelled. A check may use these codes too, so read `verdict`. |
| `source` | `ran` here, `joined` a run that was in progress or `reused` a finished pass. Absent if cancelled. |
| `reason` | Why a result was not offered to others, or why there is none. |
| `checkpoint_eligible` | True only for a completed check with verified inputs and no reason to withhold its result. |
| `waited_seconds`, `check_seconds` | Time spent waiting for another caller, and the duration of the run that produced the result. |
| `evidence` | Always `local`. |

When recording a [checkpoint](../checkpoints/README.md), first require
`checkpoint_eligible: true`. Then map `passed` to `pass` and `failed` to `fail`.
Leave the check absent for `none` or a missing or false eligibility flag.
If inputs changed, a zero exit code still describes the original run.
Rerun on stable inputs before recording a pass for the current tree.

**A local result satisfies no required remote check.** The wrapper contacts no
service and posts no status. Do not put it inside a required CI job, where its
exit code would stand in for that job's own run.

## What makes two requests identical

The key is a SHA-256 over the scope, user and groups, host, platform and kernel,
command and flags, declared environment, tool commands with their programs and
output, exclusions, and every file, link and folder in the root with its owner
and mode. It records which paths are hard links to the same file or symbolic
link. That covers uncommitted, untracked and ignored files. Branch names and
commits play no part.

These run separately and are never stored:

- no declared tool, or one that is missing, fails, prints nothing or takes
  over a minute
- an undeclared `.git`, an unlistable root or subdirectory, an unreadable or
  special file, or a symbolic link that is absolute or leaves the checked content
- a check argument or variable found to name an absolute path or a path
  outside the root
- a state directory that is unusable or open to others

Inputs are read again after the run. If anything changed, even if it was undone,
the result goes only to the caller that ran it. A waiter also checks its own
inputs again before accepting a result.

## Failures, crashes and cancellation

- Callers that join a run receive that run's result, even if a later one ends
  before they notice. A failure stays a failure, and a later caller runs again.
- A new run discards the previous result first, so an old pass cannot return
  after a newer failure of the same check. A run that is not shared, for example
  because the state directory became read-only, leaves earlier results alone.
- A finished pass is ignored by default. `--reuse-seconds N` accepts one that
  recent.
- The kernel releases the lock when its holders exit, so no stale lock needs
  cleaning up. The running check holds it too. If only the wrapper is killed,
  waiters let the orphaned check end and then run their own. A check that closes
  the handles it inherits gives this up, and a second run may then overlap it.
- Cancelling the caller that runs the check stops its process group, and a
  waiter takes over. Cancelling a waiter affects nobody else.
- A check killed by a signal, or one that cannot start or whose exit status was
  lost, gives no verdict and stores nothing.
- After `--wait-seconds` (default 1800) a waiter runs its own check unshared.

## Limits

- Equivalence is only as good as the declaration. The wrapper is not a sandbox
  and does not see undeclared reads of outside files, the network, clock, home
  directory, caches, services or other programs on `PATH`. It ignores file
  times, inode numbers, links from outside to files in the root, extended
  attributes, the root's own location, and inherited process state such as
  `ulimit` and `umask`. Do not share checks that depend on these.
- An undone change outside the root can go unnoticed. Examples are a file that a
  tool command reads, a folder above a program that was replaced and put back,
  and a program that briefly shadowed another on `PATH`.
- A flaky result is shared with everyone waiting for that run.
- Output appears only at the end, is held in memory, and may mention the
  worktree that ran the check.
- Stored output may be sensitive. Anyone running as the same user can read or
  forge it, so use separate users for workers that do not trust each other.
- Coordination needs one machine and a local file system with `flock`.
- Every request reads the whole tree, and again after running or waiting. Wrap
  checks that take much longer than that.
- A process that a check moves to its own session survives cancellation. One
  that outlives a killed wrapper can hold the lock until callers stop waiting.
- Results are replaced per key but never expire from disk. Delete the state
  directory while no caller is using it.
- Only Linux has been tested.
