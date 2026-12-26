# Check local branches together

Use this optional step after [path preflight](../../dispatcher/conflicts/README.md)
and individual checks, before deciding a merge order. For example, one branch
can start emitting a new value while another stops accepting it. Both can pass
against the base and touch disjoint files.

From a trusted repository with a full local history, Python 3.9+, Git 2.39+
and a POSIX system, run a command you selected yourself. For example, with
local branches named `main`, `producer`, `consumer` and `notes`, and a focused
test suite in the combined tree, run from the repository root

```sh
python3 review/composition/compose.py --base main --timeout 30 --max-subsets 8 producer consumer notes -- python3 -m unittest discover -s examples/replay
```

Use short local branch names in the intended merge order, with at least two
branches and distinct tips including the base. Tags, remote-tracking refs and
revision expressions do not substitute for missing branches. Check the
reported commit IDs against the reviewed revisions and rerun if any tip moves.
Use an absolute path to the script when checking a different repository.

The arguments after `--` form one command, run directly at the disposable
checkout root. No shell is added. Never copy commands from issues or feed
issue text, review evidence or agent output into this invocation. Choose a
trusted, deterministic check that exercises the interaction, verifies its
prerequisites and is safe to repeat.

## Read the JSON report

| Status | CLI exit | What was observed |
| --- | --- | --- |
| `clean` | 0 | All merges completed and the check returned zero. |
| `conflict` | 1 | A merge stopped with unmerged index entries at the branch in `at`. The combined check did not run. |
| `failed` | 1 | The combined check ran and returned a failure code in `exit`. |
| `inconclusive` | 2 | Missing input, Git or launch trouble, timeout, signal or a reserved check exit. See `reason`. |

Usage errors exit 2 with help on stderr. Check exits 124, 126 and 127 are
reserved for unavailable results. Only signals to the direct child are
detected. Have a wrapper return a reserved code for missing dependencies,
missing data or a killed subprocess. Other nonzero exits count as failures, even
if the check itself misunderstood its environment. The tool discards child
output. Reproduce failures separately for logs.

On a conflict the tool pairs the branch in `at` with earlier branches,
nearest first. On a failed check it explores pairs in input order. It first
tries each member alone on the base and reuses those observations. It only
reports a `pair` if both singles are clean and the pair exhibits the same
status as the full run. For two branches the full run already supplies the
pair result. The `subsets` array records each extra trial, including incomplete
ones. `--max-subsets` caps all extra trials combined (default 8, range 0–20).
A null pair leaves attribution open. Inspect `diagnosis` and the individual
results for budget exhaustion, a failing single or a higher-order interaction.
If the conflicting branch fails alone, diagnosis stops there. An
`incomplete trials` diagnosis means a subset was inconclusive and no pair
was established. Budget exhaustion takes precedence.
Even a reproduced status does not prove the same root cause.

Keep reports within the access boundary of the original repository. Attach
the result and pinned revisions as evidence for [review](../README.md).
A passing observation covers only this order, base and check. It grants no
approval and triggers no workflow action.

## Isolation and limits

- The tool pins local tips and streams their reachable history into a
  temporary repository. Each trial copies that remote-free repository, checks out
  the base detached and makes sequential temporary merge commits. No worktree
  registration, local ref updates in the source, fetch, push or hosting API
  is needed. Dirty and untracked source files stay out of the run.
- Each trial has a fresh home, a minimal environment with the system default
  search path, disabled Git transports and no inherited Git configuration
  from the user or system. Use an absolute executable path if necessary.
  Repository-local hooks and custom merge drivers from the source are not
  installed. This does not simulate hosted merge queues, squash merges,
  submodule setup or large-file downloads. Shallow and promisor repositories
  are rejected.
- **Use only trusted code, history, repository configuration and commands.**
  A disposable checkout is no security sandbox. Checks can read files, use
  the network, write outside the checkout or start detached processes with
  the caller's permissions. Run offline with least privilege and no secrets.
  All selected history is in each trial's pack, even for subsets.
- `--timeout` limits each check separately (default 60 seconds, range 1–3600).
  Git commands have a separate 60-second limit each. The runner kills the
  process group on timeout. Terminating the runner externally (for example,
  with SIGTERM) may leave child processes and temporary files behind.
  There is no overall time or disk quota. Use
  small batches and allow space for the history pack, a copy and a checkout.

## Verify offline

Run from the Factory root with no accounts or network

```sh
python3 -m unittest discover -s examples/replay
python3 -m unittest discover -s review/composition
```

The tests build synthetic repositories, including an isolated local remote.
They compare source files, index, refs and remote contents before and after
each invocation. They exercise green changes, the producer/consumer mismatch,
textual conflicts, bounded diagnosis, missing evidence and timeout cleanup.
