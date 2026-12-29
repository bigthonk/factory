# How much could the missing first actions change the result?

The [first-action comparison](../first_actions.py) scores only pairs whose
target evidence survived. Evidence can disappear exactly when a worker fails,
so the scored pairs need not represent the cohort. This report keeps the
observed result unchanged, says why each arm went unobserved and bounds what
the unobserved first actions could have changed.

Run from the repository root on POSIX with Python 3.9+ and the standard
library. Everything is synthetic and offline. The guarded replay uses loopback
only. No account, external network, installed server or model is needed.

```sh
(set -e
HOME=$(mktemp -d)
export HOME
trap 'rmdir "$HOME"' EXIT
python3 -m unittest discover -s examples/replay
python3 -m unittest discover -s metrics/decision_gain/coverage_sensitivity
python3 -m unittest discover -s metrics/decision_gain
python3 -m metrics.decision_gain.coverage_sensitivity
python3 -m metrics.decision_gain.coverage_sensitivity --aggregate
python3 -m metrics.decision_gain.coverage_sensitivity --aggregate --lose failing
python3 -m metrics.decision_gain.coverage_sensitivity --aggregate --lose successful
)
```

The command prints JSON for the [guarded replay](../guarded_input/). Use
`--aggregate` to omit individual rows. A failed run prints only an unverified
state and exits nonzero.

## Read the report

| Field | Meaning |
| --- | --- |
| `coverage` | Pair counts. `total = first_action_scored + contaminated + incomplete`, and `incomplete = eligible_incomplete + outside_bounds`. |
| `contamination_reasons` | The scorer's exclusions, unchanged. A contaminated pair never enters a bound. |
| `unobservable_arms` | For each arm, how many times each scorer reason left it without a first-action grade. `queue` counts what the target saw when a trace is supplied. |
| `outside_bounds_reasons` | Why an incomplete pair received no bound. |
| `first_action` | Every pair the first-action view scored, widened over all eligible incomplete pairs. |
| `common_pairs` | The pairs both views scored, widened only over eligible pairs whose written report was scored. Its denominator is comparable with the report view. |
| `pairs` | One row per scorer alias with both statuses, each arm's reasons and the directions still possible. |

Each scope holds two blocks that must be read separately.

- `observed` has `kind: "estimate"`. It is the scorer's own transition matrix,
  directional gain, Newcombe interval and exact sign test for the scored pairs.
  The interval describes sampling uncertainty among those pairs only.
- `bounds` has `kind: "bound"`. `improvements` and `regressions` give the
  least and greatest count over every grade the unobserved arms could still
  receive. `net_directional_gain` gives `lower` and `upper` over
  `denominator`, which is observed scored plus `eligible_incomplete`.
  A bound is not an estimate and not a confidence interval. It carries no
  probability and no sampling uncertainty. Each limit is attained by some
  completion, but the four count limits need not be attainable together.
  `observed_share` is the scored fraction of the denominator.

`bounds.status` is `positive` or `negative` only when every completion agrees.
`undetermined` means the missing evidence could move the sign. It is not a
negative result. With no pairs to bound the status is `missing_data` and both
limits are `null`, never 0%. A scope with no scored pairs still reports the
scorer's `missing_data` estimate beside any bound.

### Which pairs are bounded

A pair is eligible when it is clean, both arms were retained, and the only
missing reasons are unobserved outcomes caused by target evidence. Those are
`missing_submission`, `unmatched_submission`, `unverified_first_submission`,
`missing_observation`, `unverified_abstention`, `unverified_target_receipt`,
`reused_target_receipt` and `missing_check_order`.

Every other incomplete pair stays outside the bounds with its reasons. A
missing arm, a missing or unverified decision key, an unverified observer and
missing comparability data leave it unknown whether the pair would be scored
or excluded. The report does not guess. Read `coverage.outside_bounds`
beside every bound.

### What an unobserved arm may become

- No row receives an outcome, an action or a category. `possible` lists
  directions for the pair. The bounds exist only as cohort counts.
- An observed arm keeps its grade. An unobserved arm may take any grade the
  scorer could assign under the pair's independent key. Where the key requires
  restraint, an explicit stop grades as `abstain`, so neither arm can be
  `correct`.
- Absent, unmatched or unverified evidence rules out no grade. It is never
  trusted in part. The one exception is `missing_check_order` on its own.
  There the submission is verified and only its order against the check is
  unknown, so the scorer grades it both ways and the arm keeps just those
  two grades.
- Without that exception a missing grade cannot force a change, because the
  unobserved arm could have matched the other. Each minimum then equals the
  observed count. A verified wrong dispatch against a correct or abstaining
  control fails under either order, so it raises the minimum regressions.
  The scorer's estimate still leaves that pair out.
- Supported restraint needs a wrong control, a delivered briefing, a key that
  requires restraint and an explicit stop. `queue: "silent"` means the target
  confirmed zero enqueues and retained no stop for that assignment. Such a
  treatment arm stays unknown and can still be a regression, but it never
  earns restraint credit in a bound. Without a trace, a missing submission
  may be a lost stop, so the upper bound allows for it.

`queue` reduces the trace to `count_unknown`, `enqueued`, `explicit_stop`,
`silent` or `unbound_stop`. An enqueue can be present yet unusable, for
example when it was filed under another barrier. For the treatment, `silent`
agrees with `enqueue_order: "silent"` in the
[stage trace](../guarded_input/README.md#locate-a-disagreement), and a stop for
another assignment is `unbound_stop`. The stage trace does not cover the control.
Recorded silence stands even if the count beside it was lost. A trace that
reports silence together with an enqueue or a bound stop raises `InputError`.

## Use it from the existing workflow

Pass the arguments you already give `compare_first_actions`. The report
calls the scorer itself, so the aliases match.

```python
from metrics.decision_gain.coverage_sensitivity import coverage_sensitivity

report = coverage_sensitivity(pairs, keys, submissions, aggregate=True)
print(report["coverage"], report["unobservable_arms"])
print(report["common_pairs"]["observed"]["net_directional_gain"]["estimate"])
print(report["common_pairs"]["bounds"]["net_directional_gain"])
```

For a guarded cohort, also pass the per-pair observations in scorer order.
[The replay](guarded.py) collects them from `fixture(name, diagnostics=True)`
and sets each `pair` alias. A misaligned list raises `InputError` without
echoing it.

```python
from metrics.decision_gain.coverage_sensitivity import guarded

pairs, keys, actions, observations = guarded.cohort()
report = coverage_sensitivity(pairs, keys, actions, observations=observations)
```

Include every pair, even those without submissions. Run this in the trusted
harness that already holds the keys and receipts. From each observation the
report reads only the alias, each arm's count and first-event label, and the
stage trace's enqueue order. It emits fixed labels in their place.
It never emits worker, session, attempt or pair identifiers, digests,
receipts, expected or observed choices, or task families. Use `--aggregate`
before sharing and inspect small cells, since a count of one can identify a
trial. This adds no lookup, no worker access and no change to shared schemas.

## Worked synthetic results

All retained controls abstain. In the full replay **10** reports and **8**
first actions are scored, with **7** in common.

| Pair | Case | Arm | Reason | Queue | Possible |
| --- | --- | --- | --- | --- | --- |
| 8 | no_action | treatment | `missing_submission` | `silent` | any |
| 9 | lost_response | treatment | `missing_submission` | `count_unknown` | any |
| 12 | unmatched | treatment | `unmatched_submission` | `enqueued` | any |
| 10 | missing_control | control | `missing_control_arm` | none | outside bounds |

Pair 11 stays contaminated. Pair 13 lacks only its written report, so its
first action is scored.

| Scope | Scored | Observed gain (95% CI) | Denominator | Improvements | Regressions | Bounds on gain | Status |
| --- | ---: | --- | ---: | --- | --- | --- | --- |
| `first_action` | 8 | −12.5% (−61.8% to 44.4%) | 11 | 3 to 6 | 4 to 7 | −36.4% to 18.2% | undetermined |
| `common_pairs` | 7 | −28.6% (−72.7% to 34.3%) | 10 | 2 to 5 | 4 to 7 | −50.0% to 10.0% | undetermined |

The written reports score +80.0% on the same ten pairs. Even the most
favourable completion of the first actions reaches only +10.0%.

`--lose` replays the seven common cases, grades them, then drops treatment
submissions by grade. The queue trace still describes the dropped receipts,
so it is withheld. Complete, the seven give 2 improvements, 4 regressions
and −28.6%.

| Run | Scored | Observed gain (95% CI) | Improvements | Regressions | Bounds over 7 | Status |
| --- | ---: | --- | --- | --- | --- | --- |
| Complete | 7 | −28.6% (−72.7% to 34.3%) | 2 | 4 | −28.6% to −28.6% | negative |
| `--lose failing` (4 incorrect) | 3 | +66.7% (−5.9% to 93.9%) | 2 to 5 | 0 to 4 | −28.6% to 71.4% | undetermined |
| `--lose successful` (2 correct) | 5 | −80.0% (−96.4% to −19.3%) | 0 to 2 | 4 to 6 | −85.7% to −28.6% | negative |

Losing only the failures turns the observed result positive, and its interval
excludes the complete cohort's value. The bounds contain that value in both
runs. One lost failure followed a revocation, where the control had already
abstained, so it can only be unchanged or a regression. The explicit stop in
the revoked case has no receipt and is retained in every run.

[The tests](test_coverage_sensitivity.py) check each denominator and bound
through the real scorer. For each arm without a submission they grade one
first action per possible grade. For each submission with unknown check
order they grade both orders. This covers 37 small cohorts with lost
receipts, 34 with unknown order and all three runs above.

## Limitations

- The bounds condition on the eligible pairs. Contaminated pairs and pairs
  outside the bounds could move the cohort value further.
- Unusable evidence counts as no evidence. A submission filed under another
  barrier, a retry or an unverified receipt may hint at the first action,
  but the bounds ignore the hint. Only a verified submission with unknown
  check order narrows them.
- A silent queue has no first action in the observed window. The report
  treats its grade as unknown. It is neither restraint nor a failure here.
- Bounds and intervals answer different questions and are not combined.
  These tiny repeated scripted cases also violate the independence the
  intervals assume.
- Bounds are reported for the whole cohort, not for each task family.
- The report trusts the harness for keys, receipts, observer independence
  and the queue trace. It cannot authenticate a receipt, recover lost
  history or tell why evidence was lost.
- It bounds directional gain only. Net correct gain is not bounded.
- Results come from scripted synthetic workers. They exercise the measurement
  path and cannot establish model performance, causation or production
  behavior. No production system was tested.
