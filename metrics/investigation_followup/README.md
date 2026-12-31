# Did the later task take a different action?

Run this synthetic replay from the repository root with Python 3.9 or newer.
It uses the standard library and local Factory modules. No accounts, model
calls or external services are needed.

```sh
(
  set -eu
  scratch="$(mktemp -d)"
  trap 'rmdir "$scratch"' EXIT
  export HOME="$scratch" PYTHONDONTWRITEBYTECODE=1
  python3 -m unittest discover -s examples/replay
  python3 -m unittest discover -s metrics/investigation_followup -v
  python3 -m metrics.investigation_followup.replay
  python3 -m metrics.investigation_followup.replay --history
)
```

The empty-directory check on exit surfaces unexpected writes to the
temporary home. Inspect any leftovers before removing them.

One completed exclusive-file experiment has five later eligible tasks.
The [fixture](replay.py) repeats the first handoff. Its two copies count once.

| Case | Plan before completion | First action | Classification |
| --- | --- | --- | --- |
| Changed | Read first | Retry | Confirmed change |
| Cited but ignored | Read first | Read first | Unchanged |
| Early | Read first | Retry at 103, evidence at 105 | Missing usable observation |
| Held | Retry | Explicitly abstain, independently warranted | Warranted abstention |
| Unknown | Missing | Retry | Missing pre-result decision |

Expect delivery **5/5**, timely first actions **4/5**, independent reviews
**4/4**, acceptances **4/4**, comparable concrete choices **2/4** and changes
**1/2**. The gaps account for **2/5** eligible tasks. The one investigation
has an eligible task and at least one change. All actions, actors, acceptance
decisions, times and measurements are simulated.

## Inside the existing workflow

Use the local [Python records](followup.py) with a trusted, frozen inventory.
The replay is also a complete calling example.
Steps 1–6 describe the original report. For [history](#does-the-accepted-choice-still-stand),
use `snapshot_at` as the cutoff for eligibility, observation and acceptance.
Keep `now` at the actual time of the access check.

```python
from metrics.investigation_followup.followup import assess
from metrics.investigation_followup.replay import fixture

snapshot = fixture()
print(assess(**snapshot)["confirmed_change"])
# {'count': 1, 'denominator': 2, 'rate': 0.5}
```

1. Freeze one authorized project, recipient, repository and vault. Supply
   `now`, the receipt age limit `max_age` and all times in integer seconds
   on one clock. Include each approved investigation even if nobody followed
   up. Use the retained [Approval, Result and current Access](../../experiments/proposal_intake/README.md#before-returning-a-measurement)
   from the private dispatcher, a verified completion time, the writer and
   the evidence digest pinned independently to the released result. Keep
   request IDs, approval IDs, result refs and snapshots unique. The scorer
   rechecks `release` at report time. A withheld result, inconsistent audience
   or ambiguous inventory withholds the entire report without details.
2. Register one `Task` per later eligible issue, including undelivered ones.
   Preselect the relevant result ref, recipient as worker, first attempt,
   eligibility time, observation deadline, [non-memory input digest](../decision_gain/workflow.py)
   and decision revision before examining outcomes. Keep stable IDs across
   handoffs. Only tasks eligible strictly after completion through `now` enter.
   Conflicting tasks or shared attempts are excluded. Exclude the investigation
   itself, its input refs, result refs and self-handoffs. Use canonical opaque
   IDs, unify actor aliases and align task IDs with source IDs for these checks.
   The worker must match the authorized recipient exactly. Case variants
   cannot grant access and count as conflicts when checking independence.
3. Retain the prospective `Baseline` for that task, digest and revision from
   **before investigation completion**. This can be a planned choice for a
   future task or an explicit plan to abstain. Use the same normalized labels
   throughout. Omit unknown plans. Never derive one from a later explanation.
4. At selection, pin the assignment digest on the task. At receiver entry,
   capture the [selected spec and actual entry](../../integrations/exograph/delivery_receipts/)
   with issue equal to task ID and the registered attempt. Supply the exact
   result ref, fresh release access at entry and optional observed citation
   ref in `Delivery`. Only a confirmed, fresh receipt for the pinned scope,
   assignment and evidence counts. Duplicate matching handoffs collapse.
   Citation is descriptive and cannot establish delivery or action.
5. Supply an independent observer's [FirstAction](../decision_gain/first_actions.py)
   using task ID as `pair_id`. Attach a unique action ID, actual action
   time and verification time. Require ordinal one, the same attempt,
   digest and revision, evidence checked before dispatch, action strictly
   after entry, and verification by the task deadline inclusive. Use a unique
   target receipt for a dispatch. For explicit `abstain`, require confirmed
   no batch and no receipt. Omit absent observations. Never substitute a
   report, silence, a retry or a late recovery.
6. Join the independent decision by action ID, attempt, result ref, revision
   and observed choice. Review may follow verification through `now`.
   `accepted=True` on an abstention must explicitly certify that withholding
   action was warranted. Both observer and reviewer must be independent of
   the worker and all writers. One independent checker may do both.
   Explicit rejection has its own count. Omit unresolved decisions.

## Reading the counts

The first stage counts results with any eligible task over approved results.
`results_with_change` counts distinct results with a change over results with
at least one comparable choice. Other stages count tasks. Each fraction
includes its denominator and a null rate when empty. The change rate is
conditional on accepted, comparable concrete actions. An accepted action
different from the recorded plan counts once. A match counts as unchanged,
even with a citation. Warranted abstentions stand alone without a comparison.
Missing or ambiguous evidence stops the task at its first gap. The eligible
count equals changes + unchanged + warranted abstentions + rejections +
missing evidence. No comparable choices yields `missing_data`. A measured
zero requires an observed comparison. Read `status` as the availability of
the change rate only. For example, a rejected action with complete evidence
gives one rejection, zero gaps and no comparison.

The original report describes differences after delivery. It cannot
establish cause, savings or correctness outside the review. For evidence
about standing after acceptance, add the history below.
The current release gate supports the registered retry investigation only.
Use one result per task and one reviewed snapshot per result. The trusted
caller must authenticate typed records, check continuing read permissions
and revocations, verify provenance, capture the true first action and supply
complete histories. The scorer cannot discover omitted tasks, hidden aliases
or prior exposure. Keep inputs and even small aggregate cells inside the
authorized audience. The replay exercises no live access controls or dispatch.

## Does the accepted choice still stand?

The `--history` example freezes three accepted choices at second 120.
Two tasks used the same result. A withdrawal at 125 arrives twice. An
independent reviewer reverses one of those choices at 145. A separate
replication and review support the third task, which used another result.
The original accepted count stays **3/3** and the change rate stays **1/3**.

| Through second | Still supported | Reopened | Reversed | Missing follow-up | Review coverage | Reversals among resolved |
| --- | ---: | ---: | ---: | ---: | ---: | ---: |
| 120 | 0 | 0 | 0 | 3 | 0/3 | Unknown |
| 130 | 1 | 2 | 0 | 0 | 1/3 | 0/1 |
| 145 | 1 | 1 | 1 | 0 | 2/3 | 1/2 |

Use the same scorer with the optional local [History records](followup.py).
The [example](replay.py) reads the same simulated history at each cutoff.

```python
from metrics.investigation_followup.followup import assess
from metrics.investigation_followup.replay import history_fixture

for cutoff in (120, 130, 145):
    report = assess(**history_fixture(as_of=cutoff))
    print(report)
```

1. Retain the **exact original inventory** from steps 1–6 above. Set
   `History.snapshot_at` to that report's time. Keep later records in
   `History` only. Refresh each investigation's `current` access and pass
   the actual check time as `now`, even for an older view. Independently
   verify permission to read and join the **entire** export, including
   revisions and reviews, for the same project, recipient, repository and
   vault. Supply that scope and check time as `History.readable_at` only
   on success. A stale check, unknown result ref or failed release withholds
   the whole report. A withdrawal of evidence can be studied only while
   access remains authorized. Never backdate grants to replay a snapshot.
2. Choose an inclusive `as_of` between `snapshot_at` and `now`. Use integer
   seconds on the original clock. In both history tuples, `recorded_at` is
   when the record first became known. Preserve it on redelivery. Supply a
   `Revision` for each `replication`, `withdrawal` or substantive `correction`,
   with a globally unique revision ID, the exact original `result_ref` and
   author. Label copies `report_copy`. Copies have no effect. Exact repeats
   collapse. Conflicting revision IDs or simultaneous material revisions
   of one result withhold the report. Every record must reference a result
   in the authorized inventory, even beyond the cutoff. Only revisions
   through the cutoff are checked for kind and ID conflicts, so a later
   error in those fields cannot change an earlier view.
3. For each accepted action, the latest material revision through the
   cutoff must be strictly later than acceptance. Without one the action
   has **missing follow-up**. With one it is **reopened** until a valid
   `Reassessment` explicitly says `supported` or `reversed`. Bind that
   review to the exact result ref, revision ID and original action ID.
   Require a strictly later record through the cutoff, `independent=True`
   and a reviewer distinct from the worker, all original writers, the
   revision author and the original accepting reviewer. Conflicting valid
   verdicts leave the action reopened. A newer material revision requires
   fresh review. Replay earlier cutoffs to see superseded verdicts.

The four counts partition **all** accepted actions, including warranted
abstentions and choices without a baseline. `review_coverage` counts
supported plus reversed over accepted. `reversal_rate` uses only those
resolved actions. No resolutions give a null rate and `history.status`
of `missing_data`. A measured zero applies only to the reviewed subset.
This reports standing at the cutoff. It cannot authenticate the export,
detect missing notices or backdating, establish causality, or show that a
reversal led to a rollback. Keep all records and aggregates restricted.
