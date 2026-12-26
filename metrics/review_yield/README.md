# Which review rounds found new defects?

Run from the repository root with Python 3.9+ and the standard library.
The first command replays a [fictional five-round change](events.jsonl).
The second reads the existing [review router](../../review/README.md) sample.

```sh
python3 -m metrics.review_yield.report
python3 -m metrics.review_yield.report review/events.jsonl
python3 -m unittest discover -s metrics/review_yield
python3 -m unittest discover -s review
python3 -m unittest discover -s examples/replay
```

## Hand-counted ledger

A table renderer gets a repair in revision `b` that still fails on empty
input. Revision `c` handles that input but introduces an extra column.
Revision `d` corrects the column count and breaks empty input again.

| Round | Reviewer minutes | What the reviewer found | New verified | Repeats | New verified/min |
| --- | ---: | --- | ---: | ---: | ---: |
| 1 | 5 | Empty input crashes. A style nit. | 1 | 0 | 0.2 |
| 2 | 4 | Renamed empty-input problem, now should-fix. Same nit. Possible lost cell, verdict missing. | 0 | 2 | unknown |
| 3 | unknown | Empty-input fix confirmed. New extra-column regression. Same nit. | 1 | 1 | unknown |
| 4 | 2 | Empty-input blocker recurs. Lost cell verified as a blocker. Extra-column fix confirmed. Same nit. | 0 | 3 | 0 |
| 5 | 8 | New large-table blocker. Empty-input and style repeats. | 1 | 2 | 0.125 |

The `feature` group has three new verified defects and one first verified
on a repeat. Eight repeats include four nits and one recurrence. Only the
large-table crash is a new late blocker. Four reviews account for 19 known
minutes. The pooled rate is unknown. The tests compare each row and totals
against these counts.

## Use with an existing review

1. Obtain an authorized, de-identified JSON Lines export of one review
   stream, including its revision history and decisions. Use one access
   boundary and one ID namespace per run. Keep separate experiments and
   reviewer arms in separate files. Only include data the audience may see.
2. Keep the router's ordered events and issue-local finding IDs. Add the
   optional fields below in a local copy. Have the exporter link aliases
   and record verdicts against the exact report and revision they graded.
3. Pass the file in place of `review/events.jsonl`. Inspect `by_task_type`
   for totals and the same round across issues, then `issues` for the
   observations behind each count. Follow the event ID and `reported_as`
   back to the original evidence within the authorized export.

This is an offline observer. It imports the router's change tracker with
the existing five-round limit. It never executes evidence, contacts a
service, changes routing, waives checks or authorizes a merge. The exporter
is responsible for authorization and redaction. Use opaque issue, event,
revision, finding and task labels of 1–80 ASCII letters, digits, underscores
or hyphens. These labels appear in output. Names, claims, commands, results
and reasons stay out of the report. Keep the report under the same access
controls as its source. Invalid input exits 2 without a partial report.

## Local export additions

| Where | Field | Meaning |
| --- | --- | --- |
| `started` | `task_type` | Category for the issue, or null for unclassified |
| `review` | `minutes` | Nonnegative integer active reviewer minutes as in the [quality experiment](../../experiments/review_quality/README.md), independent of event time |
| `review` | `verdict` | `clean` or `changes-requested` for the round |
| Finding | `same_as` | Earlier finding ID in this issue when changing IDs. Later reports, fixes and decisions can use either ID. |
| Finding | `verdict` | `verified` or `rejected` from an authorized assessment of this report |
| Finding | `reproducible` | True requires router evidence with command and observation. False means reproduction failed. |

Absent or null verdicts, times and reproduction results remain unknown.
A command alone cannot establish a verdict. The review verdict and the
assessment of each finding are independent. In the unextended router sample,
all 11 reviews lack times and verdicts. One new late blocker is reported
and its verification is unknown. The minimal starter replay lacks revision
and reviewer records and cannot supply this history.

## Counting rules and limits

- Each review contributes a round even across revisions. Identical event
  redeliveries count once. Conflicting IDs, unknown alias targets, alias
  reassignment and duplicate canonical findings in one round are errors.
  Wording never links findings. Missing links split a defect and incorrect
  links merge defects. First appearance means first observed in this export.
- A candidate is an open, in-scope blocker or should-fix reported on the
  current head by someone other than a known author. Verification needs both
  a positive finding verdict and successful reproduction. `new_verified`
  credits only first appearances verified in that round. `verified_on_repeat`
  records first verification later, without rewriting earlier rounds.
  `late_blockers_reported` counts new blocker candidates from round 3 onward
  (the last three rounds of the usual five). `late_blockers` counts the
  verified subset. A severity promotion alone earns no new discovery.
- Every later observation of a canonical ID is repeated feedback. Severity
  is the rating on each report, including decreases. A recurrence is the
  subset where the router transitions from fixed back to open. Omission
  leaves status alone. Decisions retain the round, revision, evidence
  presence and whether the router applied them. Adjudication belongs to
  the preceding round and grants no review credit.
- Rates divide new verified findings by pooled reviewer minutes, including
  time on stale reviews, author reviews and repeats. A missing duration,
  zero total time, omitted finding list or undecided new candidate leaves
  the rate null. Explicit `[]` records no findings. A rejected verdict or
  failed reproduction rules out credit even if the other field is absent.
  Missing review verdicts are counted separately. The counts describe
  observed reports only. Missing rounds cannot be reconstructed.
- Later rounds cover only issues still under review. Compare sample sizes
  before interpreting rates. Names, evidence and grades are taken as
  supplied. The report cannot authenticate reviewers, establish that a
  repair caused a regression or prove that an export is complete.
