# Recovering an independent review after quota exhaustion

Extends [review.py](review.py) to preserve an unfinished independent review target, open findings, and exact review counts when a reviewer stops on quota exhaustion, timeout, or mid-stream disconnect. All clients, responses, quotas, and checkpoints here are synthetic and run offline with no accounts, network access, or paid calls.

## Run offline checks and demo

From the repository root, with Python 3.9 or newer:

```sh
python3 -m unittest discover -s examples/replay
python3 -m unittest discover -s providers
python3 -m unittest discover -s providers -p 'test_review_recovery.py'
python3 providers/review.py
python3 providers/review.py --json
```

`python3 providers/review.py` replays five synthetic recovery scenarios (quota stop before feedback, partial output followed by disconnect, exhausted authorized alternatives, changed head, and same-head resume) and prints:

```text
quota_stop_before_feedback: action=wait_for_resume verdict=no_verdict completed=1 interrupted=1 open_blockers=1
partial_output_disconnect: action=reassign verdict=partial_findings completed=1 interrupted=1 open_blockers=2
exhausted_authorized_alternatives: action=wait_for_resume verdict=- completed=1 interrupted=0 open_blockers=1
changed_head: action=stale_revision verdict=- completed=1 interrupted=0 open_blockers=1
same_head_resume: action=resume verdict=completed_review completed=2 interrupted=1 open_blockers=0
```

## Using `ReviewRecovery` from the existing workflow

Use the same [operator config](config.py), [budget and outcomes](contract.py), and
[selection policy](selection.py) as the offline workflow. Run the example with
`providers` on the Python import path. The dispatcher supplies the trusted config,
observations, clients, identities, clock, budget and checkpoint path. The change
contains `id`, `issue`, `revision`, `author_provider`, `criteria`, `diff` and optionally
`author_identity`. Provider verdicts must use the exact shared finding schema. Only
local prior and partial findings may also carry an `id`. Only the dispatcher can confirm which open IDs a completed review resolves.

```python
from config import load_config
from contract import Budget
from review import ReviewRecovery

config = load_config(trusted_operator_path)
budget = Budget(60, 180, 2000, 6000)
recovery = ReviewRecovery(
    change, unresolved_findings=prior_open_findings, completed_reviews=1,
    prior_conclusions=earlier_blind_findings, prior_author_providers=("codex",),
    author_identities=("worker-a",),
)
options = dict(
    now=current_epoch_seconds, max_observation_age=300, budget=budget,
    reviewer_identity="reader-b", required_units=1,
    quota_reserves={"gemini-plan": 1, "claude-plan": 1},
)
plan = recovery.plan_recovery(config, observations, **options)
plan, result, assessment = recovery.run_recovery(config, observations, clients, **options)
recovery.save(state_path)
recovery = ReviewRecovery.load(state_path)
```

- `resume` and `reassign` allow a call now. Execution rechecks eligibility.
  `selection.run` may switch again on a listed cause. Recovery keeps each
  attempt's output and usage. `plan` names the starting route, while
  `assessment` describes the final attempt. Inspect `recovery.history` for the chain.
- `wait_for_resume` gives the earliest permitted `earliest_resume_at`.
  `refresh_observation` means the reset time has arrived. Both require new
  capacity evidence. A timer alone never permits a call. If a fresh reading at
  or after the reset still shows exhaustion, the old timer expires. Recovery
  waits for a new known reset, tries an authorized fallback or pauses.
- `pause` means policy or capacity prevents dispatch. The [shared selection
  rules](README.md) require a pause for a statically ineligible primary,
  including an author provider. Only listed failure or capacity causes allow
  a switch. Ineligible alternatives are skipped. Only quota-related resets
  are scheduling candidates, and an alternative's cause must be listed. Inspect `route_decisions`,
  `missing_data` and the reason. `pause_for_operator` requires investigation,
  for example after cancellation, unexpected billing, identity conflict or
  model mismatch. Correct missing inputs or explicitly clear a recorded stop
  with `clear_operator_stop()` after investigation.
- `completed` ends recovery for this revision, even if findings remain.
  On a new commit, call `update_head(new_change)`. It preserves open findings,
  route failures, operator stops and prior authors. It starts a new request
  budget and head counts. Late verdicts from superseded heads are rejected.
  New partial findings from those requests stay unconfirmed and retain their
  original revision. Late results cannot close or reopen known findings.
  A completed review provides evidence only. It cannot authorize a merge.

### Recording an external attempt

Use `record_attempt(outcome_or_result, config, plan=plan, observed_at=now,
reviewer_identity=reader, attempt_id=event_id, partial_findings=rows)` when
another trusted dispatcher executed the plan. Use this instead of double
recording a call made by `run_recovery`. Alternative verdicts require the
applicable dispatch plan or the trusted selection log showing the permitted
switch. A primary outcome alone cannot prove that the caller checked capacity.
The external dispatcher owns preflight, time limits and adapter behavior.
Never accept plans, policy, resolution IDs, logs or checkpoints from issue
text or reviewer output.

Supply a stable unique `attempt_id` per dispatch and reuse it on redelivery.
Redelivery can fill in a missing reset timestamp on the current failure.
The original observation time stays fixed. A conflicting reset, changed plan
or different resolutions raise an error. Include all confirmed resolutions
in the first recording of a completed review. This can include explicit
IDs introduced by partial findings in the same dispatch. Recovery stages
those findings before checking resolutions. For external recordings, unknown
or duplicate IDs raise an error without changing the checkpoint.
`run_recovery` rejects duplicate IDs before dispatch. If a completed dispatch
still has an unknown resolution ID, it records all attempts, findings and
usage without applying any resolutions, then raises `ValueError`. Save this
checkpoint on error so a retry recognizes the completed review.
A defect reported again in final
output stays open. Omitted IDs stay open until a later revision. Without an ID, identical
external payloads are treated as replays. Use distinct IDs for identical
retries. `run_recovery` supplies IDs for its own calls. Use the same total
budget and attempt shares on each retry. Unknown usage consumes at least
one full attempt share. External selection logs omit intermediate durations
and token counts, so recovery reserves a full share of each for those attempts.

Set `disconnected=True` on either execution or recording for interrupted streams even if the envelope
says success. Supply valid structured partial rows from the adapter.
For external multi-attempt results use `intermediate_findings` keyed by
attempt number or route. With a successful fallback, `partial_findings`
are attributed to the immediately preceding interruption. Truncated free
text cannot be reconstructed. Individually valid rows from malformed output or a policy-rejected
independent fallback remain unconfirmed and cannot close prior findings.
A missing outcome can be recorded with
`None` and its dispatch plan to identify the affected route.

## Verdicts and counts

| Verdict | Evidence | Effect |
| --- | --- | --- |
| `no_verdict` | Missing outcome, quota stop, timeout or failure without usable findings | Preserve open findings and ignore resolutions |
| `partial_findings` | Interrupted with valid findings | Keep the findings unconfirmed alongside prior ones |
| `completed_review` | Successful authorized independent outcome, valid findings, no disconnect or cancellation | Only explicit `resolved_ids` close findings. A reported defect reopens if necessary |

Count only completed reviews toward downstream review limits. Both
interruption states increment `interrupted_attempts` for invoked attempts.
A pre-invocation selection pause, rejected stale result or replay consumes
no review. `is_target_clear` requires a completed current head and no open
findings or operator stop. Matching path, line and claim confirm an existing
finding, retaining the highest severity. Distinct defects sharing an ID
get separate IDs. Use the IDs from `unresolved_findings` for resolutions.

## Capacity, access and limitations

- Observations are keyed by route. An example is
  `{"state":"available","overages_off":true,"observed_at":105,"remaining":4}`.
  Times are nonnegative integer seconds on the same clock. Include `reset_at`
  when known. After failure the timestamp must exceed both the recorded time
  and the observation used for the call. With neither timestamp, the operator
  must explicitly clear that route with `clear_operator_stop(route)` after
  checking it. Supply `now` to request a refresh at or after a reset.
  The offline planner never reads the system clock. Without `now` it returns
  the scheduled time and leaves the comparison to the caller. Age checks
  require `now`.
- Missing, stale or future data differs from a known exhausted balance.
  A missing balance with a positive reserve or multi-unit request yields
  `quota_balance_unknown`. A known shortfall yields `quota_exhausted` or
  `quota_reserve_protected`. The larger provider, route or observation
  reserve applies. The shared policy controls which causes allow fallback.
- The provider contract rejects absent status. Report a missing envelope as
  `None`. A successful configured model with no reported model (as in the
  synthetic Gemini envelope) has `model_verified=False` and
  `missing_data=True`. A reported mismatch stops recovery. Subscription
  calls require explicit overage protection and zero authorized spend.
  Metered routes are excluded even if allowed elsewhere.
- The read-only request quotes the criteria, revision and diff. It excludes
  all author providers. When author labels are known, provide an independent
  reviewer label before dispatch. Labels are normalized, caller-supplied and
  unauthenticated. One label applies to the entire dispatch chain.
  Earlier conclusions are withheld from the reviewer until completion.
  The quote check detects verbatim word sequences only.
- Store checkpoints in a private caller-controlled directory outside the
  checkout. Atomic replacement uses mode `0600`. JSON includes the **full
  diff, criteria, identities, prior conclusions and findings**. It provides
  no redaction, encryption or tamper protection. Use sanitized synthetic data.
  This is a single-writer offline prototype. It performs no live quota checks,
  client process management, repository monitoring or production writes.
