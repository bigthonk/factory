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
| `common_pairs` | The pairs both views scored, widened only over eligible pairs whose written report was scored. Its denominator equals the report view's scored count only when every report-scored pair is first-action scored or eligible. |
| `pairs` | One row per scorer alias with both statuses, each arm's reasons and the directions still possible. |

Each scope holds two blocks that must be read separately.

- `observed` has `kind: "estimate"`. It is the scorer's own transition matrix,
  directional gain, Newcombe interval and exact sign test for the scored pairs.
  The interval describes sampling uncertainty among those pairs only.
- `bounds` has `kind: "bound"`. `improvements` and `regressions` give outer
  limits on each count over every grade the ungraded arms could receive.
  `net_directional_gain` gives `lower` and `upper` over `denominator`,
  which is observed scored plus `eligible_incomplete`. A bound is not an
  estimate and not a confidence interval. It carries no probability and no
  sampling uncertainty. When the ungraded arms have neither a retained
  submission nor a queue trace, each limit is attained by some completion.
  Otherwise a limit can be wider than the surviving fields require. The
  four count limits need not be attainable together. `observed_share` is
  the scored fraction of the denominator.

`bounds.status` is `positive` or `negative` only when every completion agrees.
That requires observed grades, so missing evidence alone never yields a
signed result. `undetermined` means only that these outer limits do not
establish a strictly positive or negative result. A closer reading of
surviving fields might. It is not a negative result. With no pairs to bound
the status is `missing_data` and both limits are `null`, never 0%. A scope
with no scored pairs still reports the scorer's `missing_data` estimate
beside any bound.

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
- The report never grades what the scorer declined to grade. An arm with a
  retry, an unmatched or unverified submission, a missing choice or an
  unknown check order is as unknown as an arm with no submission, even if
  the surviving fields or the queue trace would settle its grade. A missing
  grade therefore never forces a change, because the ungraded arm could
  have matched the other. Each minimum equals the observed count, and
  `possible` always includes `unchanged`.
- Supported restraint needs a wrong control, a delivered briefing, a key that
  requires restraint and an explicit stop bound to the assignment. An
  ungraded treatment arm earns that credit in a bound while its trace and
  its bound submission, read together, still leave such a stop possible.
  With a trace that means the label `count_unknown` or `explicit_stop`.
  `silent`, `zero_unresolved` and `enqueued` hold no stop to credit, and
  neither does a bound record that claims a batch. Such an arm stays
  unknown and can still be a regression. A record that lost only its choice
  may have been a stop, and so may a missing submission, so the upper bound
  allows for both. Losing one field never gives a tighter bound than losing
  the whole record.
- A retained submission counts here only when the scorer bound it to the
  assignment. A record with reason `unmatched_submission`, or one beside a
  missing or unmatched decision key, names another pair, task or revision
  as far as the scorer can tell. It neither shows a stop for this
  assignment nor rules one out. A bound record whose own fields disagree,
  such as a stop with a receipt, settles nothing either.
- The trace is used for nothing else. A recorded stop under a key that
  requires a dispatch still leaves `improvement` possible.

`queue` reduces the trace to one label for each unobserved arm.

| Label | Meaning |
| --- | --- |
| `silent` | Zero enqueues and no stop bound to the assignment. |
| `zero_unresolved` | The same audit, but the stage trace could not join the record. It may sit under another barrier, or the only stop could not be bound to this assignment. The trace cannot tell these apart and asserts neither. |
| `explicit_stop` | A stop bound to the assignment. |
| `enqueued` | At least one batch. It can be present yet unusable, for example when filed under another barrier. |
| `count_unknown` | The count or the first label was lost and nothing else settles the state. |

The control has no stage trace and uses its audit. For the treatment the
`enqueue_order` in the
[stage trace](../guarded_input/README.md#locate-a-disagreement) must agree with
the audit, and a recorded stop, enqueue or silence stands when the audit lost
its count. `silent` therefore matches `enqueue_order: "silent"`, or a zero
count with a null first label when no stage trace is supplied.

Every observation is checked for every pair, scored or not. The count, the
first label, the stage order and the bound submission must leave one queue
state in common. A stop always carries its label, so a zero count whose
`first` is recorded as null bound no stop and cannot sit beside a bound
stop. An audit without the `first` key lost its label, which narrows
nothing, so `{"deliveries": 0}` agrees with a recorded stop. A counted
batch may lack its label, for example when its pool was not recognized. A
stop cannot sit beside an enqueue, nor a single enqueue beside a retry. A
malformed field or an unknown order is rejected too. Each case raises
`InputError` without echoing the input, so a bound record can never earn
restraint for a queue that recorded silence. A submission whose own fields
disagree is not an error, and neither is one the scorer could not bind.
The scorer already leaves both ungraded and they settle nothing about the
queue, so the trace alone decides the label.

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

`--lose` replays the seven common cases, grades them, then drops complete
treatment submissions by grade. The queue trace still describes the dropped receipts,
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
the revoked case has no receipt and is retained in every run. Removing only
the receipt hash, with each record and trace kept, gives the same scopes for
both the four failing and the two successful dispatches. The reason is then
`unverified_target_receipt` and the queue label `enqueued`.

[The tests](test_coverage_sensitivity.py) check each denominator and bound
through the real scorer. For each arm without a submission they grade one
first action per possible grade and require equality with every limit. This
covers 37 small cohorts and all three runs above, with no queue trace
supplied. For 33 more cohorts with an unknown check order they grade both
orders and require every result to fall inside the limits. They also
restore the stop to a record that lost its choice, and to one the scorer
could not bind, and require the scorer's result to fall inside the limits.

## Limitations

- The bounds condition on the eligible pairs. Contaminated pairs and pairs
  outside the bounds could move the cohort value further.
- The limits are outer bounds. Where a submission survives in part, or a
  queue trace is supplied, they can be wider than those fields require. A late dispatch with a lost choice
  is a regression against a correct control under every choice, yet the
  bound still allows `unchanged`. Narrowing would assign a direction to one
  ungraded pair, which this report never does.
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
