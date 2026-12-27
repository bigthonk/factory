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

This describes differences after delivery. It cannot establish cause,
savings, correctness outside the review, or retention after acceptance.
The current release gate supports the registered retry investigation only.
Use one result per task and one reviewed snapshot per result. The trusted
caller must authenticate typed records, check continuing read permissions
and revocations, verify provenance, capture the true first action and supply
complete histories. The scorer cannot discover omitted tasks, hidden aliases
or prior exposure. Keep inputs and even small aggregate cells inside the
authorized audience. The replay exercises no live access controls or dispatch.
