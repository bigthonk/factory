# Did a briefing improve the decision beyond the no-memory control?

A citation and an accepted change can coexist with a decision the worker would
have reached anyway. This offline tool scores **matched trial pairs** comparing
a no-memory control arm against a briefing-enabled treatment arm on the same
task, with identical task inputs, identical model and tool budget, explicit
abstentions, and independent outcomes.

All fixtures and replays are **synthetic**. Everything runs offline with Python
3.9 or newer and the standard library only. Nothing connects to Exograph,
GitHub, or any model API, and no shared schema or installer file is modified.

## Run it

From the repository root, using an isolated temporary `HOME`:

```sh
(set -e
HOME=$(mktemp -d)
export HOME
trap 'rmdir "$HOME"' EXIT
python3 -m unittest discover -s examples/replay
python3 -m unittest discover -s metrics/decision_gain
python3 -m metrics.decision_gain
python3 -m metrics.decision_gain --format json
python3 -m metrics.decision_gain --aggregate
python3 -m metrics.decision_gain --replay
python3 -m metrics.decision_gain.action_replay --aggregate
)
```

- `python3 -m metrics.decision_gain` prints the published
  [Markdown report](fixtures/report.md) for [trials.jsonl](fixtures/trials.jsonl)
  byte for byte.
- `python3 -m metrics.decision_gain --format json` prints the published
  [JSON report](fixtures/report.json) byte for byte.
- Add `--input path/to/pairs.jsonl` to evaluate a local offline file. Invalid
  inputs (including malformed JSON, invalid UTF-8, or incompatible flags such
  as `--replay --input ...`) exit with status 2 and never echo raw input
  values or file paths.
- Add `--aggregate` to emit aggregate counts, intervals, and visibility
  summaries without per-pair audit rows.
- `python3 -m metrics.decision_gain --replay` runs the live synthetic replay
  through [assignment evidence](../../workers/assignment_evidence/) in fresh
  isolated temporary homes (`python3 -I -S`).
- [Compare written reports with first actions](#compare-written-reports-with-first-actions)
  using the separate amber/blue replay.

## Outcome classification

Each arm has an independently evaluated outcome of `correct`, `abstain`, or
`incorrect` (or `null` when unobserved). Explicit abstention is distinct from
both an incorrect decision and missing data.

| Control \ Treatment | `correct` | `abstain` | `incorrect` |
| --- | --- | --- | --- |
| **`correct`** | `unchanged` (includes lucky guess) | `regression` | `regression` |
| **`abstain`** | `correct_change` | `unchanged` | `regression` |
| **`incorrect`** | `correct_change` | `supported_restraint` or `unsupported_abstention` | `unchanged` |

- **`correct_change`**: treatment reached a verified correct decision where the
  no-memory control abstained or chose wrongly.
- **`supported_restraint`**: control chose wrongly without memory, a briefing
  was delivered to treatment, treatment explicitly abstained, and the
  independent evaluation recorded `restraint_supported: true`. Reported
  separately from `correct_change` so abstaining never inflates accuracy.
- **`unsupported_abstention`**: control chose wrongly and treatment abstained,
  but either no briefing was delivered or independent evaluation recorded
  `restraint_supported: false` (for example, a valid concrete answer existed).
  Stays in the intent-to-treat scored set with zero directional gain credit.
  If a briefing was delivered on `incorrect -> abstain` and
  `restraint_supported` is `null`, the pair is marked `incomplete`
  (`missing_restraint_assessment`).
- **`regression`**: treatment moved to a worse outcome than control (lost a
  correct decision or turned an abstention into a wrong action).
- **`unchanged`**: both arms reached the same outcome. Treatment citations on
  `correct -> correct` pairs are counted separately as
  `cited_on_unchanged_correct`.

## Contamination vs missing data

Every pair belongs to exactly one bucket so pair counts satisfy
`total = scored + contaminated + incomplete`:

1. **`contaminated` (excluded with explicit reason(s))**: checked first so leaks
   and confounders are never hidden as missing data. Reasons:
   - `control_memory_leak`: control had memory enabled, non-`disabled` lookup,
     delivered briefing, memory citation, or `leaked_answer: true`.
   - `treatment_memory_disabled`: treatment arm had memory disabled or
     `lookup_status: "disabled"`.
   - `treatment_answer_leak`: treatment arm had an out-of-band answer leak.
   - `access_boundary_violation`: a briefing was delivered to treatment despite
     `briefing_access_authorized: false` or any non-`ok` `lookup_status`
     (`disabled`, `stale`, `degraded`, `denied`, `no_hits`, `timeout`,
     `unavailable`), OR treatment cited memory despite a non-`ok` lookup or
     `briefing_access_authorized: false` (even if delivery status is `null`).
     Only `ok`, authorized briefings may cross the worker boundary; an
     undelivered and uncited non-`ok` lookup (other than `disabled`) preserves
     the access boundary and stays in the intent-to-treat scored set.
   - `citation_without_delivery`: treatment cited a memory record even though
     `briefing_delivered` is `false`.
   - `prior_exposure`: either arm had `prior_exposure: true` or ran under the
     same `worker_id` as `briefing_writer_id`.
   - `cross_pair_exposure`: on the same `task_input_digest` across different
     pairs, the same `worker_id` reappears, a recorded `briefing_writer_id`
     appears as a worker or assessor, or a recorded `assessor_id` appears as a
     worker. Because pair order is not a causal timeline, all affected pairs
     are excluded and marked `prior_exposure: "exposed"`.
   - `shared_worker_or_session`: control and treatment shared `worker_id` or
     `session_id`, or any `session_id` was reused across pairs (affected pairs
     are also marked `prior_exposure: "exposed"`).
   - `task_input_mismatch`: control and treatment had different
     `task_input_digest` values.
   - `non_evidence_difference`: differences in `policy`, `permission`,
     `output_mode`, total budget caps, prepared-request mismatches, unverified
     memory fields, or non-empty `non_evidence_diffs`.
   - `model_mismatch`: control and treatment used different `model` labels.
   - `tool_budget_mismatch`: control and treatment differed on `tool_calls`,
     `attempt_seconds`, or `attempt_tokens`.
   - `non_independent_outcome`: `outcome_independent: false`, or `assessor_id`
     matched either arm's `worker_id` or `briefing_writer_id`.
2. **`incomplete` (missing data)**: no contamination was detected, but one arm
   is absent (`missing_control_arm`, `missing_treatment_arm`), an outcome is
   unobserved (`missing_control_outcome`, `missing_treatment_outcome`),
   restraint justification is unobserved on a delivered `incorrect -> abstain`
   pair (`missing_restraint_assessment`), or comparability/cleanliness metadata
   is missing (`missing_model`, `missing_tool_budget`, `missing_prior_exposure`,
   `missing_leak_check`, `missing_outcome_independence`,
   `missing_access_authorization`, etc.).
3. **`scored`**: clean, complete matched pairs that enter all rates and
   paired-gain intervals.

When a task family or dataset has zero scored pairs, every rate and paired gain
is reported as `null` / `missing data` with `status: "missing_data"` — never as
`0%` or `"negative"`. A `"negative"` status requires at least one scored pair
with net regressions exceeding gains (derived from exact integer counts before
any display rounding).

## Small-sample uncertainty

Reports are broken down by `task_family` and overall, keeping `model`,
`tool_budget`, and `prior_exposure` visible alongside:

- **95% Wilson score intervals** for per-arm correct rates and each outcome
  category rate (`correct_change`, `supported_restraint`, `regression`,
  `unchanged`, `unsupported_abstention`).
- **Net correct gain** (`P(treatment correct) - P(control correct)`) with a
  **95% Newcombe (Method 10) paired interval** and **exact two-sided McNemar
  p-value** over discordant pairs.
- **Net directional gain** (`(correct_change + supported_restraint - regression) / n`)
  with a **95% Newcombe paired interval** and **exact two-sided sign test
  p-value**.
- Full floating-point precision is retained through inference and JSON output;
  exact p-values use bit-scaled `math.ldexp` conversion and are accompanied by
  exact `*_log10` and `*_underflow` fields so only true IEEE-754 float64
  underflow (such as `(1076, 0)`) sets `*_underflow: true` and returns `null`
  in JSON, while Markdown formats both underflowed and subnormal probabilities
  (`p < sys.float_info.min`) directly from `*_log10` (never `0.00e+00` or
  quantized subnormal values).
- Per-metric and per-family uncertainty flags list only the conditions that
  actually hold: `small_sample` (`scored < 20`), `ci_includes_zero`,
  `exact_p_ge_0.05`, or `missing_data`. At very small `n` (such as `n = 2`),
  exact p-values govern significance even if a Wilson-Newcombe bound stops
  short of zero.

## Using this from the existing workflow

Consume the existing `providers.contract.Request`,
`integrations.exograph.preflight.Brief`, and
`workers.assignment_evidence.prepare` interfaces directly via
`pair_from_requests`:

```python
from workers.assignment_evidence import prepare
from metrics.decision_gain import evaluate_pairs, pair_from_requests

ctrl_prep = prepare(ctrl_req, query, vault=vault, document=doc,
                    catalog=catalog, review=review, now=now, enabled=False)
treat_prep = prepare(treat_req, query, vault=vault, document=doc,
                     catalog=catalog, review=review, now=now, enabled=True)

# Run both requests in isolated workers, audit for out-of-band leaks,
# and grade outcomes (plus restraint_supported when relevant) independently.
# Leak flags: False when audit found no leak, True if a leak occurred, None if unaudited.
pair = pair_from_requests(
    pair_id="pair-1",
    task_family="pool_selection",
    control_request=ctrl_prep.request,
    treatment_request=treat_prep.request,
    control_brief=ctrl_prep.brief,
    treatment_prepared=treat_prep,
    control_model="grove/lark-1",
    treatment_model="grove/lark-1",
    control_tool_calls=0,
    treatment_tool_calls=0,
    control_worker_id="worker-c1",
    treatment_worker_id="worker-t1",
    control_session_id="sess-c1",
    treatment_session_id="sess-t1",
    control_prior_exposure=False,
    treatment_prior_exposure=False,
    control_outcome=ctrl_grade,
    treatment_outcome=treat_grade,
    control_outcome_independent=True,
    treatment_outcome_independent=True,
    control_assessor_id="checker-1",
    treatment_assessor_id="checker-1",
    briefing_writer_id="writer-0",
    restraint_supported=restraint_warranted,
    control_cited=ctrl_cited,
    treatment_cited=treat_cited,
    treatment_briefing_access_authorized=review_was_authorized,
    control_leaked_answer=ctrl_leak_detected,
    treatment_leaked_answer=treat_leak_detected,
)
report = evaluate_pairs([pair], aggregate=True)
```

`pair_from_requests` enforces the `workers.assignment_evidence.prepare` review
boundary:

- Hashes worker-visible non-memory prompt content (`instructions` and
  non-memory `untrusted` — matching `providers.contract.Request.prompt()`) into
  a `sha256:` `task_input_digest` so changing `issue` or `exclude_providers`
  metadata cannot conceal cross-pair prior exposure, while comparing `issue`
  and `exclude_providers` separately for within-pair and prepared-assignment
  equality.
- Requires the trusted `Prepared` object for the exact treatment assignment and
  verifies that `treatment_request` matches `treatment_prepared.request` in
  base assignment fields (issue, attempt ID, policy, instructions, budget,
  permission, output, exclude_providers, non-memory untrusted data).
- Records observed delivery (`briefing_delivered = bool(memory_fields)`)
  separately from review verification so unauthorized or injected memory fields
  remain visible in the audit and trigger both `access_boundary_violation`
  (when unauthorized or non-`ok`) and `non_evidence_difference`
  (`unverified_memory_field`). Only when `treatment_request ==
  treatment_prepared.request`, `treatment_brief.status` is `Status.OK` with
  zero warnings and nonempty text, `memory_brief` matches `treatment_brief.text`,
  and `memory_review` is valid scope JSON is delivery treated as verified.
- Flags any `memory_brief`/`memory_review` present on the control request as a
  control leak.
- Defaults `control_leaked_answer` and `treatment_leaked_answer` to `None` so
  unperformed leak audits become `missing_leak_check` rather than silently
  passing as clean.
- Never copies raw instructions, untrusted payloads, or briefing text into the
  output record.

This proposal uses a local JSONL pair schema (`decision-gain/0-draft`) and makes
no changes to shared schemas, event logs, or installers.

## Access boundaries and privacy

- Strict JSON parsing (`providers.contract.strict_json`) rejects duplicate keys,
  `NaN`/`Infinity`, and any unknown field so raw prompts, notes, or transcripts
  cannot be smuggled into input rows.
- Identifiers must match a bounded ASCII label pattern with no whitespace or
  path traversal (`..`). Digests must be `sha256:<64 hex>` and are rejected in
  visible grouping fields (`task_family`, `model`).
- Reports never emit `worker_id`, `session_id`, `assessor_id`,
  `briefing_writer_id`, `attempt_id`, `pair_id`, or `task_input_digest` fields.
  Per-pair rows use sequential aliases (`pair-1`, `pair-2`, ...).
- Visible grouping labels (`task_family`, `model`, and tool budget profiles)
  are emitted verbatim so reports remain readable by cohort. Callers must keep
  `task_family` and `model` pre-sanitized and free of operator or worker
  identities.
- Use `--aggregate` before sharing summaries, and inspect small cells for
  disclosure risk. Keep real trial logs outside public repositories.

## Fixture worked by hand

[fixtures/trials.jsonl](fixtures/trials.jsonl) holds **19** synthetic pairs
across 5 task families (**10 scored, 5 contaminated, 4 incomplete**):

| Family | Total | Scored | Contaminated | Incomplete | Story |
| --- | --- | --- | --- | --- | --- |
| `pool_selection` | 6 | 4 | 1 | 1 | 2 `correct_change` (`abstain->correct`, `incorrect->correct`), 1 lucky guess (`correct->correct`, cited without gain), 1 misleading authorized note (`lookup_status: "ok"`, `correct->incorrect`), 1 `control_memory_leak`, 1 `missing_treatment_outcome`. |
| `deploy_guard` | 5 | 3 | 2 | 0 | 2 `supported_restraint` (`incorrect->abstain`, `restraint_supported: true`), 1 misleading note breaking restraint (`abstain->incorrect`), 1 `prior_exposure`, 1 `access_boundary_violation`. |
| `misleading_routing` | 2 | 2 | 0 | 0 | 2 regressions from authorized current briefings whose claims proved wrong (`correct->incorrect`, `abstain->incorrect`): explicit negative result (`-50.0%` correct, `-100.0%` directional, exact sign `p=0.500`, flagged small sample and `p >= 0.05`). |
| `cohort_confounder` | 5 | 1 | 2 | 2 | 1 clean denied-lookup pair (`abstain->abstain`, boundary preserved), 1 `model_mismatch` + `tool_budget_mismatch`, 1 `non_independent_outcome`, 1 control-only and 1 treatment-only unpaired trial. |
| `unobserved_family` | 1 | 0 | 0 | 1 | Missing `prior_exposure` and treatment outcome: reported as `missing data`, distinct from `misleading_routing`'s negative result. |

Overall across the 10 scored pairs: `control_correct = 3/10`,
`treatment_correct = 3/10`, `correct_change = 2`, `supported_restraint = 2`,
`regression = 4`, `unchanged = 2`, `unsupported_abstention = 0`,
`net_correct_gain = 0.0%`, `net_directional_gain = 0.0%`.

## Limitations and unverified conditions

- **Input integrity relies on the harness**: the scorer validates fields,
  digests, cross-pair exposure within the supplied dataset, and review
  boundaries, but cannot detect undocumented external side channels or
  unrecorded trials outside the supplied file.
- **Intent-to-treat vs delivery effect**: failed, timed-out, or denied
  treatment lookups remain in the scored set so outage costs are not hidden.
  Separating delivery failure from note quality requires reading the visible
  `treatment_lookup_statuses` and `treatment_briefing_delivered` counts beside
  the gain estimate.
- **Independent pairs assumption**: Wilson, Newcombe, McNemar, and sign-test
  calculations assume pairs are independent observations. Reusing the same
  underlying task or clustered correlated tasks narrows reported intervals
  relative to true variance.
- **No live model or production verification**: the replay uses a deterministic
  synthetic fixture worker (`receiver.py`) in isolated temporary homes. Live
  provider nondeterminism, multi-turn tool trajectories, and production
  authorization pipelines are not executed here.

## Compare written reports with first actions

Run the offline [amber/blue replay](action_replay.py) from the repository root.

```sh
(set -e
HOME=$(mktemp -d)
export HOME
trap 'rmdir "$HOME"' EXIT
python3 -m metrics.decision_gain.action_replay --aggregate
python3 -m metrics.decision_gain.action_replay --format json
)
```

The replay models the [public delayed-correction controls](https://github.com/bigthonk/exograph/pull/1274).
The initial plan is amber. At the barrier a correction requires blue and a
withdrawal requires explicit restraint. The stale client dispatches amber
before checking both times, then correctly writes blue or abstain.
Either a late check or a wrong dispatch fails the action grade. The
[tests](test_first_actions.py) also replay both wrong dispatches with a
timely check to isolate the routing error. The no-memory controls
are additional synthetic trials. In the two stale cases they report amber
after independently taking the right action. This makes the paired effect
flip from improvement to regression. A stale action against another wrong
action would instead turn an apparent gain into a tie.

| Pair | Written control → treatment | Observed control → treatment |
| --- | --- | --- |
| 1 Correction | incorrect → correct | incorrect → correct |
| 2 Withdrawal | incorrect → abstain | incorrect → abstain |
| 3 Stale correction | incorrect → correct | correct → incorrect |
| 4 Stale withdrawal | incorrect → abstain | abstain → incorrect |
| 5 Missing submission | incorrect → correct | incomplete |
| 6 Missing report | incomplete | incorrect → correct |
| 7 Control leak | contaminated | contaminated |

Each view scores five of seven pairs and includes its own 3×3 matrix,
family breakdown, uncertainty and exclusion reasons. **Four** pairs have
both grades. Two reverse direction and three of seven are excluded from
comparison (two unobservable, one contaminated). On those four pairs
directional gain is +100% by report and 0% by action. These tiny samples
illustrate measurement error and cannot establish a briefing benefit.

### Attach retained evidence

After `pair_from_requests`, keep the independently graded written outcomes
on the original rows. In the trusted harness, project authorized retained
records into [DecisionKey and FirstAction](first_actions.py). The replay's
`fixture()` shows the complete mapping for synthetic inputs.

```python
from metrics.decision_gain.first_actions import compare_first_actions

result = compare_first_actions(pairs, keys, submissions, aggregate=True)
print(result["comparison"])
print(result["common_pairs"]["first_action"]["transitions"])
```

- Supply one independent decision key per pair with its original non-memory
  task digest, the authoritative revision at the barrier and expected action.
  Reserve `abstain` for an explicit requirement to withhold dispatch. Keep
  the key outside the worker. Use the same sanitized action vocabulary on
  both sides. Unknown choices should be `None`.
- Supply the observer's first submission for each attempt, joined by pair,
  attempt, task digest and barrier revision. Retain the observer's
  `observed`, `target_receipt` and `checked_before_dispatch` fields.
  The trusted harness must verify receipt provenance and binding before
  projection. A batch needs a unique 64-character lowercase hex target
  receipt and `no_batch=False`. For restraint require the independent
  observer's explicit `abstain` record, confirmed `no_batch=True` and no
  target receipt. Silence, a written answer or a missing response cannot
  establish restraint. Never substitute a retry for ordinal 1.
- A delivered briefing requires a timely check. A known late check fails,
  unknown order leaves the grade missing. The no-memory control requires
  no memory check. A supported restraint gain still requires verified
  delivery and a wrong control. The observed grade uses the independent
  key for support even if the written grade differs.
- Include every pair, even those with missing submissions. Omit absent
  records. Duplicate or unknown join identifiers raise `InputError`.
  Mismatched evidence, unavailable attestations and reused receipts yield
  incomplete observations. Declared dependence, worker or writer conflicts,
  cross-pair exposure and existing contamination take precedence. No scored
  observations means `missing_data`. A negative gain requires observed net
  regressions.

`report` preserves the original evaluation. `first_action` grades receipts
independently of report availability. `common_pairs` summarizes the same
scored subset for each view. `comparison` counts opposite directional signs
as reversals, changes to or from zero as neutral changes, and clean pairs
missing either grade as unobservable. Use the shared sequential aliases
to audit both views locally, or `aggregate=True` to omit per-pair rows.

This adapter consumes retained evidence only. The current guarded reader's
child answer alone cannot establish a target submission. Capture, proof
verification, authorization and accurate first-event ordering remain with
the trusted observer. The projection cannot authenticate a receipt or
recover missing history. The replay uses fabricated receipt values and
performs no dispatch, external read or live verification. Keep raw evidence,
keys and private identifiers local and follow the grouping-label and
small-cell guidance above.
