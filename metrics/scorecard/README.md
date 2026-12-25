# Delivery and rework scorecard

This tool reads a finished event log and reports what happened to each issue across its attempts and changes. It runs offline, uses only the Python standard library (3.9 or newer) and takes no external actions. All fixture data is fictional.

From the repository root, run

```sh
python3 metrics/scorecard/scorecard.py
python3 metrics/scorecard/scorecard.py --format json
python3 metrics/scorecard/scorecard.py examples/replay/events.jsonl --as-of 20
python3 -m unittest discover -s metrics/scorecard
```

The first two commands print the published [Markdown](fixtures/scorecard.md) and [JSON](fixtures/scorecard.json) for the [fixture](fixtures/events.jsonl). The third reads the starter replay, which has no queue, stop, acceptance or cost events, so most of its measures come out open or missing.

## Definitions

The unit is the issue. Replacing a worker or a pull request never creates a second issue. The observation window ends at `--as-of`, or at the last event.

Each measure has a status for each issue.

| Status | Meaning |
| --- | --- |
| observed | The log holds everything the measure needs. |
| open | An interval has started and the log has not closed it. The value is the minutes so far. |
| missing | Other events show that this happened, but the log lacks a needed event. There is no value. |
| not applicable | Nothing in the log suggests this has happened yet. |

Applicable issues are the observed, open and missing ones together. Totals and medians use observed issues only, and the counts of open and missing issues are printed beside them. Slow work tends to stay open, so a low median with many open issues is not good news.

| Measure | Definition | Missing when |
| --- | --- | --- |
| Queue time | From `queued` to the first `started`. | An attempt ran with no `queued`, an attempt that ran has no start, or the issue named a change before any of its own attempts ran. |
| Active time | Minutes with at least one attempt running. Overlapping workers count once. | An attempt that ran has no start, or the issue named a change before any of its own attempts ran. |
| Worker minutes | The same intervals added up, so overlapping workers each count. | As for active time. |
| Review delay | Minutes with at least one review request waiting for its first `review`. Asking again while waiting does not restart the clock. | A `review` has no waiting request. |
| First check | The first `passed` or `failed` on the issue, across all its changes. A replacement change does not reset it. The denominator is issues with an observed first check. | A change exists but the issue has no check, or any of the issue's changes landed before its first check. |
| Retries | Attempts started when an earlier attempt exists and none is running. One started while another runs is a parallel attempt. | As for active time. |
| Interventions | Recorded `intervention` events. The denominator is all issues. | Never detected. Zero means none recorded. |
| Landed | At least one of the issue's changes has reached the default branch. The denominator is all issues. | Never detected. |
| Accepted | An `accepted` event names changes that met the acceptance criteria, and all of them have reached the default branch. The later of the two sets the minute. The denominator is all issues. | Never detected. |
| Cost | The sum of `cost` events, kept apart by basis. Coverage is attempts with a cost of that basis out of all attempts named in the log. | No attempt has a cost of that basis. A recorded zero is observed. |

An attempt ran if the log has its start, its stop or an actual cost. One with only an estimate is a plan. It counts toward cost coverage but not toward time or retries.

"All issues" means every issue named in the log, including one that is only queued or only has an estimate. Attempts belong to one issue. If a change recorded under one issue later serves another, the second issue's queue and active time still come from its own attempts.

Every accepted issue has landed, so "landed, not accepted" is the difference between the two. Repeated acceptances count once. `reopened` cancels earlier acceptances until a new one arrives.

Active time and review delay can overlap, so do not add them. Active time is added up across issues, so two issues worked on at once both count.

Estimated and actual cost are never combined, and neither fills a gap in the other. They may cover different attempts, so their difference means little unless both cover all of them.

## Stacked changes

`landed` puts a change on the default branch unless `into` names another change. A change landed into a parent reaches the default branch when that parent does, through any number of levels. If the parent had already landed, the child has not reached the default branch and is reported as landed only on another branch. Change counts include parents that appear only in `into`.

## Proposed event extension

This is a local proposal. It keeps the `id`, `issue`, `minute` and `kind` fields and ordering rules of the [starter replay](../../docs/architecture.md), and no shared file changes. Names must be plain strings that start with a letter or digit and continue with letters, digits or `. _ / # : -`.

| Kind | Extra fields |
| --- | --- |
| `queued`, `reopened`, `intervention` | none |
| `started`, `stopped` | `attempt` |
| `passed`, `failed`, `review_requested`, `review` | `change` |
| `landed` | `change`, optional `into` |
| `accepted` | `changes`, a list |
| `cost` | `attempt`, `basis` (`estimated` or `actual`), `usd` (a decimal string with at most 6 places) |

```json
{"id":"s1","minute":25,"issue":"C","kind":"landed","change":"c1","into":"b2"}
{"id":"s2","minute":27,"issue":"C","kind":"accepted","changes":["c1"]}
{"id":"s3","minute":34,"issue":"B","kind":"landed","change":"b2"}
```

Here `C` is accepted at minute 34, when `b2` carries `c1` to the default branch.

- An issue with one attempt or one change may leave out its name, as the replay does. Mixing named and unnamed ones on an issue is an error. An unnamed change belongs to its issue alone, so no other event can refer to it.
- Attempt names are local to an issue. Change names are shared, so one change can serve two issues. Record its landing once.
- A `passed` or `failed` event is the combined result for one revision, not one job.
- `cost` events add up. Send increments, not running totals. Refunds are not supported.
- An exact repeat of an event is ignored. A reused ID with different content, an unknown field, an event out of order or a contradiction such as a second landing or a start after an actual cost stops the run with an error.

Escaped defects, and any cost not tied to an attempt, are outside this version.

## Fixture worked by hand

The window ends at minute 40. Tests compare the output with these figures.

| Issue | Story | Queue | Active | Worker | Review |
| --- | --- | --- | --- | --- | --- |
| A | Lands cleanly | 2-0 = 2 | 12-2 = 10 | 10 | 12-9 = 3 |
| B | Two workers overlap, then a retry replaces the change | 3-0 = 3 | (15-3)+(26-20) = 18 | 7+10+6 = 23 | (16-11)+(28-22) = 11 |
| C | Stacked on B's second change | 16-4 = 12 | 24-16 = 8 | 8 | 23-21 = 2 |
| D | Never queued or stopped in the log, reviewed without a request | missing | 40-10 = 30 so far | 30 so far | missing |
| E | Still queued | 40-30 = 10 so far | not applicable | | not applicable |
| F | Accepted, then reopened and retried | 6-1 = 5 | (14-6)+(40-38) = 10 so far | 10 so far | not applicable |
| G | Lands into B's change after that change has landed | 25-5 = 20 | 33-25 = 8 | 8 | 40-33 = 7 so far |

- Queue time is 2+3+12+5+20 = 42 over five issues, with a median of 5.
- Active time is 10+18+8+8 = 44 over four issues, with a median of 9. Worker minutes are 10+23+8+8 = 49.
- Review delay is 3+11+2 = 16 over three issues, with a median of 3.
- First checks passed on A, C, F and G and failed on B and D, so 4 of 6.
- B and F each have one retry. B has one parallel attempt. B and D each have one intervention.
- A, B, C, D and F landed, so 5 of 7. A, B and C are accepted at minutes 14, 35 and 34, so 3 of 7. B is accepted twice in the log and counts once.
- Estimated cost is 0.40+0.50+0.70+0.30+0.20+0.10+0.15 = 2.35 over 7 of 9 attempts. Actual cost is 0.38+0.45+0.35+0.10+0.15 = 1.43 over 5 of 9.
