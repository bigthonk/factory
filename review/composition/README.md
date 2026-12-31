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

## Summarize closure readiness across held cases

After reconciling held cases with [held case reconciliation](../held_case_check/README.md#reconcile-a-referral-after-round-five)
and assembling [landing checks](../landing_order/README.md), use `closure.py`
to see why each held case remains open even after blocking findings are
dismissed or fixed. From the Factory root with Python 3.9+ and no accounts,
replay the synthetic six-case [export](fixtures/closure.json):

```sh
(set -eu
export HOME="$(mktemp -d)" PYTHONNOUSERSITE=1 PYTHONDONTWRITEBYTECODE=1
export TMPDIR="$HOME"
trap 'rmdir "$HOME"' EXIT
python3 -m review.composition.closure review/composition/fixtures/closure.json
python3 -m unittest discover -s review/composition
)
```

Or pass an existing landing export separately with `--landing`:

```sh
python3 -m review.composition.closure cases.json --landing landing.json
```

The synthetic export compares six cases side by side:

| Branch | Readiness | Earliest unmet condition |
| --- | --- | --- |
| `grid-missing-check` | `unavailable_evidence` | Authorized dismissal on `h1`, missing required check `lint` |
| `grid-complete` | `ready_for_independent_consideration` | None (prior dismissals of `empty` and `width` preserved) |
| `grid-stale-approval` | `blocked` | Cleared disposition on `h3-old`, current branch tip is `h3` |
| `grid-human-required` | `waiting_on_policy` | Agent candidate refused under `human_only` policy |
| `grid-advisory-empty` | `waiting_on_policy` | Empty finding list with no explicit disposition |
| `grid-rejected` | `blocked` | Independent disposition rejected the change (`width` upheld) |

1. Run `review.held_case_check.reconcile` per held case to produce each
   unmodified reconciliation record, and obtain a fresh pinned export in the
   `review.landing_order` format (`snapshot`, `current`, `heads`, `reports`).
2. Bundle one `access_boundary` (`public-synthetic` unredacted or `local`
   redacted) with `cases` (each giving a unique `branch` and its
   `reconciliation` object, or `null` if unavailable) and `landing` (embedded
   or passed via `--landing`, never both). Supplying `landing: null` records
   missing landing checks without masking earlier reconciliation gaps.
3. Inspect each case's `readiness`, `unmet_condition` (stage, category,
   condition, reason and evidence), `tested_revision`, `disposition`,
   `required_checks`, `outstanding_ids` and `prior_dissent`.

Four readiness states stay strictly separate:

- `ready_for_independent_consideration`: explicit `cleared` disposition on
  the current branch tip with all landing checks passing and no composition
  failures or open dependencies. Grants no approval and performs no merge.
- `waiting_on_policy`: human-only authority gate (`human required`), missing
  human confirmation or scoped policy, or an advisory-only case with zero
  outstanding findings awaiting an explicit disposition. An empty finding
  list never grants automatic clearance.
- `blocked`: verified negative result or mismatch — stale revision, stale
  snapshot or checks, export identity or metadata conflict, rejected or repair
  disposition, unresolved findings awaiting disposition, disputed rating,
  unacknowledged nit, failed receipt, refused authority/ownership,
  failed/flaky/pending required check, composition failure or conflict,
  unmergeable branch or unmet dependency.
- `unavailable_evidence`: missing or incomplete data that cannot establish a
  pass or a negative result — missing reconciliation, missing landing checks,
  missing/absent receipt or proof field, missing policy metadata, missing
  required check (`null` or omitted) or unrecognized check status. Known
  failed checks are never masked by a missing sibling check.

Prior dissent stays visible in `prior_dissent` (dismissed, fixed, upheld,
pending, disputed, unacknowledged and rejected objections with whatever report
and source IDs the reconciliation export supplies),
even on `ready_for_independent_consideration` cases. When a case's
`reconciliation` is `null`, `disposition`, `outstanding_ids` and
`prior_dissent` are all `null` rather than `[]` or `false`, keeping missing
evidence distinct from verified empty findings. Exit 0 means the
read-only summary was produced; exit 2 means invalid, inconsistent, duplicate,
non-finite or inaccessible input with no partial stdout and no leaked
identifiers on stderr. The Python API accepts only JSON-compatible containers
and finite numbers, and nested `authorized` values other than `true`,
`authenticated` values other than `true` or mixed `access_boundary`
declarations reject the entire input. Keep inputs and reports inside the
original access boundary.

**Limitations:** This read-only join trusts the supplied `#461` outputs,
landing snapshot, check results and access labels. It checks structural
invariants of each reconciliation record (such as disposition requirements,
event-ID ordering, alias ownership and partial-field vocabulary) and runs
`review.landing_order` validation, but cannot authenticate upstream producers,
replay raw event histories, detect omitted cases, verify check execution or
run git, tests, approvals or merges. Refresh and rerun whenever a tip, policy,
disposition or check changes.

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
The review tests compare citations with synthetic receipts, replay the
fifth round with acknowledged nits, unresolved blockers, disputed ratings,
regressions, verified fixes and policy-controlled dismissals, and join `#461`
reconciliation outputs with landing checks across multi-case exports.
