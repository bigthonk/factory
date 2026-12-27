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

## Check the final review's test citations

Before using a verdict to advise on composition, compare it with the
[case receipt](../test_receipts/README.md) for **one branch at a time**.
This separate, read-only step never runs the branch check. Try the synthetic
two-case example from the Factory root with Python 3.9+ and the standard library.

```sh
d=review/composition/fixtures
scratch=$(mktemp -d)
python3 -m review.test_receipts.receipt "$d/inventory.json" "$d/report.json" > "$scratch/receipt.json"
python3 -m review.composition.evidence "$d/history.jsonl" "$d/inventory.json" "$scratch/receipt.json" --issue grid --head grid-b
```

Both `empty` and `wide` were cited and passed on `grid-b`. Omit the receipt
argument to see `missing_current_receipt` with empty observations.

1. Pin the full immutable head and the mandatory [inventory](fixtures/inventory.json)
   independently of the reviewer and discovery. Use a fresh run ID on each
   rerun. Generate a receipt even for incomplete or failed runs. The producer
   exits 1 for those and still emits evidence.
2. Use the same complete, ordered JSON Lines export as the
   [disposition check](../disposition_state/README.md). The last `review`
   for the issue must be among its independent current reviews and have
   explicit findings and a verdict. No earlier review can substitute.
   The only local extension is `test_refs` on that [review](fixtures/history.jsonl).
   Each entry gives `run_id`, `platform`, `suite`, `case` and the cited
   `outcome` from the receipt's `checks`. It inherits the review revision.
   An explicit `revision` must agree. Always qualify cases by suite, even
   when names look unique. Prose and aggregate checks cannot supply citations.
3. Supply all copies of that run's receipt as separate arguments. Check each
   platform and run separately. Identical copies agree. Different copies or
   a stale run, head or platform require investigation. The tool checks each
   copy against the whole inventory and excludes stale observations.

| Exit | Report | Meaning |
| --- | --- | --- |
| 0 | `matched` | Every required case was cited as passed and observed passing in a finished suite, with no discrepancies. |
| 1 | `attention` | Inspect both the top-level and per-case `problems` before relying on the evidence. |
| 2 | No report | Input, access or format error. Obtain a valid authorized export. |

Empty `cited` or `observed` lists mean missing evidence. An explicit `absent`,
`filtered`, `skipped`, `ignored` or `cancelled` result cannot establish
execution. A `failed` result records a negative observation. Conflicting
claims and results remain visible together. A match can accompany a request
for changes. It leaves the verdict, holds, repair comparisons and routing
untouched and grants no approval. Recheck if any pin moves. Branch receipts
cannot establish that the combined tree works.

Use only small, trusted, de-identified exports for one PR within a single
access boundary. Keep the output there too. It includes IDs and results.
Any `authorized` field other than true refuses the entire input. The caller
must authenticate the sources, reviewers and pins, ensure complete history
and inventory, and enforce access. This comparison cannot detect fabricated
reports or omitted runs. It opens only the named files and never executes
evidence, contacts a service or writes events.

## Separate final-round findings from the hold

After the fifth review and before repair, use the same authorized history,
inventory and receipts as above. From the Factory root, replay the
[acknowledged nit](fixtures/final.jsonl) with the two passing cases.

```sh
(set -eu
export HOME="$(mktemp -d)" PYTHONNOUSERSITE=1 PYTHONDONTWRITEBYTECODE=1
export TMPDIR="$HOME"
trap 'unlink "$HOME/receipt.json"; rmdir "$HOME"' EXIT
d=review/composition/fixtures
python3 -m review.test_receipts.receipt "$d/inventory.json" "$d/report.json" > "$HOME/receipt.json"
python3 -m review.composition.final_round "$d/final.jsonl" "$d/inventory.json" "$HOME/receipt.json" --issue grid --head grid-b
python3 -m unittest review.composition.test_final_round
)
```

The example reports `advisory_only` for the findings and `missing held
disposition` for the decision. **Keep the gate in place.** Even an empty
list needs the [held workflow](../README.md#finish-a-held-change). Exit 0
means the tool produced a report, including for a hold. Exit 2 means it
could not read or validate the inputs. Neither grants approval.

Read the three parts together.

* **Findings.** Inspect each canonical ID's severity, scope, category, reason
  and source event IDs. A pending in-scope `blocker` or `should-fix` requires
  `independent_review`, even if omitted or renamed with `same_as`. This
  includes new reports during verification. Conflicting ratings or an
  explicit dispute still need independent review even when the underlying
  disposition accepted a fix or dismissal. The local dispute field is
  invisible to that router. Check the source reports and resolve the rating
  independently before relying on the decision. Resolved rows distinguish
  `dismissed` from `verified_fix` and cite the accepted judgments.
  Only current nonblocking reports enter
  the follow-up list. Out-of-scope suggestions and acknowledged nits can
  yield `advisory_only`. With no outstanding findings or follow-ups,
  `no_open_findings` covers both an explicit absence and a history with
  only resolved rows. A held row or any top-level `problems` keep the
  overall classification `held`. Known blockers remain visible as
  `independent_review` rows while evidence or policy issues are addressed.
* **Composition.** The tool reruns the citation comparison in memory.
  A missing receipt produces empty observations. A failed test records
  `failed`. Either keeps the hold. Missing findings, a stale head, an
  incomplete or non-independent fifth review, or a verdict other than
  `complete` also prevent an advisory-only result. Unknown severity or
  scope and missing claims stop classification with `held` and null
  results. The tool lists all such input problems. Both downstream checks
  need valid reports, so correct the export and rerun for their diagnostics.
  No words in a claim can change a rating.
* **Disposition.** Follow the [held disposition rules](../disposition_state/README.md#route-a-verified-held-disposition).
  Pass the same independently trusted `--eligible`, `--human` and optional
  scoped `--policy` inputs. A missing or refused decision leaves the gate
  in place, even when the underlying assessment accepted a dismissal.
  A routed decision still has its own check, repair and escalation requirements.
  For a repair or landing history return to the held workflow.

Two optional finding fields are local to this report. Set `acknowledged`
to JSON `true` on the latest independent current report of an in-scope nit
only when that follow-up has been documented. Missing acknowledgment keeps
it held. Set `severity_disputed` to `true` for a contested rating. Omit it
or use `false` for no explicit dispute. Neither field can resolve a blocker.
The caller must verify these assertions, policy, identities, completeness
and revision pins. Keep all inputs and reports under the same permissions.
The recursive access checks above also apply to policy. This offline view
does not run evidence, start another review, update a queue or merge.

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
The review tests compare citations with synthetic receipts and replay the
fifth round with acknowledged nits, unresolved blockers, disputed ratings,
regressions, verified fixes and policy-controlled dismissals.
