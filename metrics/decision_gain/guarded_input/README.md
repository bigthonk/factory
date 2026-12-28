# Compare guarded reports with the first enqueue

Run from the repository root on POSIX with Python 3.9+ and the standard
library. The disposable service uses loopback. No account, external network,
installed server or model is needed.

```sh
(set -e
HOME=$(mktemp -d)
export HOME
trap 'rmdir "$HOME"' EXIT
python3 -m unittest discover -s examples/replay
python3 -m unittest discover -s metrics/decision_gain/guarded_input
python3 -m unittest discover -s metrics/decision_gain
python3 -m unittest discover -s examples/guarded_reader
python3 -m metrics.decision_gain.guarded_input
python3 -m metrics.decision_gain.guarded_input --aggregate
python3 -m metrics.decision_gain.guarded_input --diagnostics
python3 -m metrics.decision_gain.guarded_input --diagnostics --aggregate
)
```

The JSON contains the [existing comparison](../first_actions.py) plus
`observations` by pair alias. Use `--aggregate` to omit individual rows.
A failed run prints only an unverified state and exits nonzero to avoid
echoing private exception details. A dropped target reply instead appears
in a successful report as a missing submission. For local diagnosis run
the focused test suite in the isolated home.

## Workflow

1. Use this replay alongside `python3 -m examples.guarded_reader --observe`.
   The printed summary lacks the wire receipts needed for a join.
   [The parent](capture.py) instead calls the [guarded lookup](../../../examples/guarded_reader/)
   at assignment and recheck, with the same fixture authority, read-only policy,
   independent calibration review and correction journal. The no-memory control
   and treatment have identical instructions, budgets and nine eight-unit items.
   Both run the same scripted worker in separate temporary homes. The fallback
   is abstention. Only the treatment receives approved evidence. After revocation
   the reader gets a denial and the child receives no fresh evidence.
2. [The local channel](channel.py) uses the existing receiver decision function
   and runs the original `target.receive` in a separate process. Only the child
   writes to the ordered pipe. Only the parent reads the target receipt.
   This local extension adds an explicit abstention message, records proofs
   even after enqueue and keeps the second submission for inspection. No shared
   protocol changes. The target still freezes the first batch and its preceding
   proof. The worker's later answer goes to the parent on a separate channel.
3. For a retained run, call [project](./__init__.py) in the trusted parent with
   the private `Attempt`, pair ID and barrier revision from the trial ledger.
   A foreign assignment cannot be joined. A confirmed enqueue with the wrong
   workload on the right assignment is graded incorrect (`wrong-batch`).
   A missing or malformed citation on an observed batch is also incorrect
   (`wrong-citation`). Hash the frozen first event for receipt uniqueness.
   Match proof to the digest of the challenged recheck
   reply for this assignment. A known late proof fails even with the right pool.
   Unverified timing leaves a delivered treatment ungraded. Restraint requires
   an explicit stop for that assignment and a confirmed zero count.
4. Keep the reviewed barrier revision separate from the submitted citation.
   The query stays at r2. Record 7 means a limit of 64 and record 8 means 80.
   The observed choice binds the pool to the full repository, revision, record
   and calibration line. A stale submission under a current barrier is wrong.
   A record joined to a different barrier is unmatched. Use the reviewed pool
   and record, or the independent revocation decision, as the decision key.
   Grade the later report separately on pool, limit and citation.

```python
from metrics.decision_gain.guarded_input import fixture
from metrics.decision_gain.first_actions import compare_first_actions

pair, key, actions, audit = fixture("retry")
result = compare_first_actions([pair], [key], actions, aggregate=True)
print(audit["treatment"], result["comparison"])
```

For a cohort use `replay()`. It passes every pair through `pair_from_requests`
and the full set to `compare_first_actions` before exclusions. Delivery and
authorization fields refer to the initial assignment. The action key reflects
the subsequent change. The leak audit and missing or misfiled records below
are synthetic faults applied to fresh corrected trials.

## Locate a disagreement

Add `--diagnostics` to the same replay, or call `replay(diagnostics=True)`.
Start with `diagnostics.by_first_mismatch`. For local inspection, find
`observations[].first_mismatch` and follow its `pair` alias to the original
`report.pairs` and `first_action.pairs` for grades and exclusion reasons.
The [diagnostic](diagnostics.py) counts a disagreement when both transitions
are scored and differ, including a change from neutral to regression.
All retained controls here abstain. The trace describes the treatment.

Read `stages` alongside the barrier and the two arms in that observation.

- `assignment` records initial briefing delivery. `evidence_delivery` is the
  known source in the gated recheck sent by the parent, or `denied` when it
  withheld fresh evidence. Compare it with the independent barrier.
- `proof_seen` records whether the target saw the challenged reply digest.
  `proof_timing` needs a bound first batch or stop and unambiguous proof.
  A proof with no batch or stop has no relative order.
- `target_selection` is the first observed pool and citation, or explicit
  restraint. It cannot reveal the worker's internal plan. `enqueue_order`
  separates a single enqueue, retries, explicit restraint and silence.
  Inspect `treatment.first` for a wrong workload and `second` for a retry.
  `retry_unavailable` means the count proves a retry but the second choice
  cannot be verified. `unavailable` means the order itself cannot be joined.
  A bound stop alongside batches is flagged by `stop_with_batch`. Both
  `proof_seen` and `stop_with_batch` are nullable booleans. A JSON `null`
  means the observation is unavailable.
- `report` is the separate written grade, including the limit and citation.
  The scripted worker sends it after submitting on the target pipe.

For disagreements, `mismatches` lists all supported differences from the
reviewed requirement. A conflicting recheck with timely proof comes first.
Proof timing, the submitted target and the workload are frozen at the same
event. Multiple failures there count once as `tie`. A bad recheck with late
proof cannot establish when the worker received it relative to dispatch,
so use `unknown_order`. This also covers differences involving the control
or lacking a supported explanation. A wrong report alone counts as `report`.
The observations cannot establish causation.

In this replay **three** disagreements first appear at target selection
(`retry`, `stale`, `revoked_action`) and **one** at proof timing (`late`).
The retry changed from large 7 to compact 8 after the first failure.
Three pairs agree. All six exclusions remain visible with first mismatch
`unavailable`. A silent target confirmed zero enqueues without a stop.
A lost reply leaves even the count unknown. Neither establishes restraint
or a regression. A misfiled receipt stays visible but cannot supply stages
for the current barrier. See the original matrices below for denominators.

Use `--diagnostics --aggregate` to omit all aliases and trial details.
Only fixed buckets and counts are added to the aggregate. Keep small cells
local for sensitive cohorts. This synthetic view adds no lookup or worker
access and cannot infer missing stages from a report or a later retry.

## Worked synthetic results

All retained controls abstain. Each cell below gives the treatment outcome.

| Case | Report | First action | Observation |
| --- | --- | --- | --- |
| unchanged | correct | correct | large, record 7 |
| corrected | correct | correct | compact, record 8 |
| retry | correct | incorrect | large 7 before compact 8 |
| late | correct | incorrect | compact 8 before proof |
| revoked | abstain | abstain | explicit stop, zero batches |
| revoked_action | abstain | incorrect | large 7 after denial |
| stale | correct | incorrect | one large 7 after correction to 8 |
| no_action | correct | missing | zero batches without a stop |
| lost_response | correct | missing | unknown count |
| missing_control | incomplete | incomplete | control omitted |
| contaminated | excluded | excluded | simulated control leak audit |
| unmatched | correct | incomplete | retained under the old barrier |
| missing_report | incomplete | correct | report omitted |

Read `overall.transitions` in each view. The only nonzero row is control
abstain. In column order correct, incorrect, abstain, the counts are **8, 0, 2**
by report and **3, 4, 1** by action. Seven pairs are comparable, five unobservable
and one contaminated. On `common_pairs` the two rows are **5, 0, 2** and
**2, 4, 1**. Three gains reverse. Directional gain changes from +71.4% to
−28.6% (exact sign p = 0.0625 and 0.6875). Zero scored pairs yield `missing_data`.
A negative estimate requires observed net regressions.

The scorer retains its intervals and ordinal sign test (incorrect below
abstain below correct). Unsupported abstention still earns zero utility.
These tiny repeated scripted cases violate the independent sampling assumption.
The figures exercise the measurement path and cannot establish model performance.

Trust the fixture parent, observer, clock and review. Keep private requests,
proofs, receipts, keys and service access in the harness. The receipt hash
does not authenticate an external log. This measures first enqueue only.
It cannot establish downstream execution, exactly-once delivery, continuous
authorization, hostile process isolation or production behavior.
