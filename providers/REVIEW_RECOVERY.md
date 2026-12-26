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

`ReviewRecovery` consumes the existing trusted operator [config](config.py), [contract](contract.py) (`Budget`, `Request`, `Outcome`, `FINDINGS_SCHEMA`), [selection](selection.py) (`run`, `eligible_routes`), and [BlindReview](review.py) interfaces without modifying shared schemas.

```python
from pathlib import Path
from config import load_config
from contract import Budget
from review import ReviewRecovery

config = load_config(trusted_operator_path)  # outside the checkout
budget = Budget(attempt_seconds=60, total_seconds=180, attempt_tokens=2000, total_tokens=6000)

recovery = ReviewRecovery(
    change,
    unresolved_findings=prior_open_blockers,
    policy="review",
    prior_conclusions=earlier_blind_findings,      # optional; withheld until completed_review
    prior_author_providers=("codex",),             # unioned with change["author_provider"]
    author_identities=("worker-a",),               # optional normalized author labels
    completed_reviews=1,                           # exact completed count from earlier rounds
)

plan = recovery.plan_recovery(
    config,
    observations,
    now=current_epoch_seconds,
    quota_reserves={"gemini-plan": 1, "claude-plan": 1},
    required_units=1,
    max_observation_age=300,
)
```

1. **Plan before calling a client.** Inspect `plan.action`:
   - `resume`: the primary (or previously interrupted permitted route) is freshly eligible and available now.
   - `reassign`: an eligible independent alternative listed in `policy.alternatives` is available now and authorized by `policy.fallback_on`.
   - `wait_for_resume`: no permitted route is available now; wait until `plan.earliest_resume_at` and refresh observations for `plan.route`.
   - `refresh_observation`: a permitted route's `reset_at` boundary has arrived (`reset_at <= now`), so a fresh observation is required before resuming. A timer alone never authorizes a call.
   - `pause`: no route is authorized or available and no reset time is known; inspect `plan.missing_data` and `plan.route_decisions`.
   - `pause_for_operator`: stopped by an operator cause (`approval_required`, `model_mismatch`, `unexpected_billing`, `budget_exceeded`, `paid_calls_not_permitted`, `unapproved_route`, `provider_excluded`, `author_identity_excluded`, or `cancelled`). Requires explicit `recovery.clear_operator_stop()` after investigation.
   - `completed`: the current head already has a completed independent review.
2. **Execute and record.** Call `recovery.run_recovery(config, observations, clients, budget=budget, now=now, ...)` (which delegates execution to `selection.run` with `allow_metered_api=False` and `spend_cents=0`) or record an externally observed `Outcome`/`Result` via `recovery.record_attempt(...)`.
3. **Checkpoint across restarts.** Persist with `recovery.save(state_path)` and restore with `ReviewRecovery.load(state_path)`. Files are written atomically with mode `0600` in the caller's state directory.
4. **Handle head changes.** When a new commit arrives while a review is unfinished, call `recovery.update_head(new_change)`. All unresolved and partial blockers stay open, prior author providers and identities accumulate, late outcomes for the superseded revision are rejected as `stale_revision`, and `head_completed_reviews` resets to `0` while `completed_reviews` keeps the exact historical total.

## Verdict states and exact review counts

`classify_attempt` and `ReviewRecovery.record_attempt` separate three observable states:

| `verdict_state` | When produced | Counts updated | Unresolved findings |
| --- | --- | --- | --- |
| `no_verdict` | Quota stop before feedback, timeout, missing outcome/status, malformed response, disconnect with no findings, or policy/operator stop | `interrupted_attempts += 1`, `no_verdict_attempts += 1`; `completed_reviews` unchanged | All existing findings preserved; `resolved_ids` ignored |
| `partial_findings` | Interrupted/failed/timed-out/disconnected attempt that emitted valid structured findings before stopping | `interrupted_attempts += 1`, `partial_findings_attempts += 1`; `completed_reviews` unchanged | Existing findings preserved **and** partial findings retained (`confirmed=False`); `resolved_ids` ignored |
| `completed_review` | Observable `status == "succeeded"`, valid `FINDINGS_SCHEMA` output, not disconnected, matching head revision, approved route/model, subscription access with zero unexpected cost, independent reviewer | `completed_reviews += 1`, `head_completed_reviews += 1` | Only explicitly named `resolved_ids` close; omitted prior or partial blockers remain open; `is_clean` is `False` whenever any finding remains open |

Feed only `completed_review` events into downstream review-round limits (such as [review/route.py](../review/route.py)). Interrupted `no_verdict` and `partial_findings` attempts are tracked separately so quota stops never consume substantive review verdicts or silently drop blockers.

## Missing data vs negative results

| Dimension | Missing / unknown data (`missing_data=True`) | Confirmed negative result (`missing_data=False`) |
| --- | --- | --- |
| Review outcome | `outcome=None` (`missing_outcome`) or `status=None` (`missing_status`) -> `no_verdict` | `quota_exhausted`, `timeout`, `failed`, or `completed_review` with findings |
| Route observation | Route absent (`observation_missing`), `state=None` (`status_missing`), stale (`observation_stale`), future (`observation_in_future`), or missing `observed_at` when age-checked -> `quota_unavailable` | `quota_exhausted`, `auth_required`, `unexpected_billing` |
| Quota reserve | `reserve > 0` with `remaining=None` -> `quota_balance_unknown` | Known `remaining` where `remaining - required_units < reserve` -> `quota_reserve_protected` |
| Resume timing | `earliest_resume_at=None` when no permitted route reports `reset_at` | Known integer `earliest_resume_at` from permitted routes (fresh observation still required at or after `reset_at`) |
| Overage protection | Subscription observation omits `overages_off` (`overages_status_unknown`) | Subscription observation explicitly sets `overages_off: false` (`overages_enabled`; also excluded from resume candidates) |
| Model identity | `reported_model=None` (client envelope does not report model) | `reported_model != route.model` -> `model_mismatch` (`operator_stop=True`) |
| Prior blockers | Finding omitted from a completed review -> stays open in `unresolved_findings` | Finding explicitly confirmed in `resolved_ids` by a completed independent review -> moves to `resolved_findings` |

## Access boundaries and safety invariants

- **Trusted configuration only:** Load operator config outside the checked-out branch. Only routes named in `config.policies[policy]` are ever considered; unapproved routes and models trigger `operator_stop`.
- **No paid calls:** `ReviewRecovery.request` rejects `budget.spend_cents > 0`, `plan_recovery`/`run_recovery` force `allow_metered_api=False`, `metered_api` routes are always blocked, subscription routes require `overages_off: true`, and any non-zero or non-integer `cost_cents` triggers `unexpected_billing`.
- **Read-only and blind:** Every review request uses `permission="read-only"` and `output="findings"`. Untrusted criteria and diffs stay quoted in `Request.untrusted` and are never inspected during routing. Optional `prior_conclusions` stay withheld (`PermissionError`) across interruptions, checkpoints, and head changes until a `completed_review` is recorded.
- **No silent restarts:** A route that failed or exhausted quota is blocked from re-invocation until a newer observation (`observed_at > recorded_at`, or `refreshed=True` when timestamps are unused) confirms capacity.
- **Checkpoint hygiene:** Store checkpoints only in an isolated caller-owned directory outside the repository. Checkpoints never store tokens, credentials, or deployment secrets, and `ReviewRecovery.load` validates strict JSON without duplicate keys.

## Limitations

- **Offline prototype:** Does not connect to live providers, read real quota APIs, inspect Git repositories, or kill live client processes; all observations, reset times, and head updates come from the caller.
- **Timers do not grant capacity:** `earliest_resume_at` identifies the earliest permitted time to re-observe a route, not a guarantee that quota has refilled.
- **Unauthenticated identity labels:** `author_identities` and `reviewer_identity` compare normalized caller-supplied labels and cannot detect one actor using two different labels.
- **Partial stream extraction:** Structured partial findings must be supplied by the streaming adapter or attached to the `Outcome`; unparseable truncated text cannot be turned into findings and falls back to `no_verdict` while preserving prior blockers.
- **No landing authority:** Even `is_target_clear == True` is review evidence only, never permission to approve or merge a change.
- **Quote detection:** Like `BlindReview`, word-sequence quote checking catches verbatim copies of prior conclusions in change text, not paraphrases.
