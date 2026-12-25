# Accepted issues and seven-day regressions

As of 2026-01-19T09:00:00Z, from 38 log records. Definitions are in the README.

## Issues

| State | Issues |
| --- | --- |
| Accepted with evidence | 9 |
| Landed, not verified | 2 |
| Unclear | 1 |
| Not landed | 3 |

## Merged pull requests

| Evidence | Merged | On the default branch |
| --- | --- | --- |
| Named in a standing acceptance | 11 | 11 |
| Later fix or revert | 3 | 3 |
| Issue link, no standing acceptance | 3 | 2 |
| Uncertain issue link | 1 | 1 |
| No issue link | 1 | 1 |
| Total | 19 | 18 |

## Weekly cohorts

An issue stays in the week of its first acceptance. Regressed counts only complete windows with a known result.

| Week of | Repository | Landed pull requests | Accepted issues | Late evidence | Regressed | Unclear | Pending | Pending, already regressed | First check passed | Intervention minutes | Issues with all minutes |
| --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- |
| 2025-12-29 | `example/widgets` | 3 | 3 | 0 | 2 of 3 | 0 | 0 | 0 | 2 of 3 | 45 | 2 of 3 |
| 2026-01-05 | `example/gadgets` | 4 | 2 | 0 | 0 of 1 | 1 | 0 | 0 | 1 of 1 | 0 | 0 of 2 |
| 2026-01-05 | `example/widgets` | 5 | 2 | 1 | 1 of 2 | 0 | 0 | 0 | 1 of 2 | 25 | 1 of 2 |
| 2026-01-12 | `example/gadgets` | 6 | 2 | 0 | none observed | 0 | 2 | 1 | 1 of 1 | 12 | 1 of 2 |

## Totals for accepted issues

- Regressed within seven days: 3 of 6 complete windows. Unclear: 1. Pending: 2, of which 1 already regressed.
- Issues with a reopen: 2. With a revert: 1. With a follow-up fix: 1. These include pending windows and can overlap.
- Issues with a regression after the window: 1.
- First check passed: 5 of 7 observed issues. Missing: 2.
- Intervention minutes: 82 over 6 interventions, 1 of them without minutes. Issues with all minutes: 4. With incomplete minutes: 1. With no record: 4.

## Observation

| Repository | GitHub read at | Regressions watched through |
| --- | --- | --- |
| `example/gadgets` | 2026-01-19T05:00:00Z | 2026-01-19T05:00:00Z |
| `example/widgets` | 2026-01-19T06:00:00Z | 2026-01-19T06:00:00Z |

## Accepted issues

| Issue | Accepted | Pull requests | Window | Ends | Regressions | First check | Intervention minutes | On GitHub now |
| --- | --- | --- | --- | --- | --- | --- | --- | --- |
| `example/gadgets#1` | 2026-01-13T09:00:00Z | 11, 12 | pending | 2026-01-20T09:00:00Z | reverted 2026-01-15 | passed | 12 | landed |
| `example/gadgets#2` | 2026-01-05T12:00:00Z | 14 | clean | 2026-01-12T12:00:00Z | follow-up 2026-01-16 (later) | passed | missing | landed |
| `example/gadgets#4` | 2026-01-07T11:00:00Z | 17 | unclear | 2026-01-14T11:00:00Z | - | missing | missing | unknown |
| `example/gadgets#5` | 2026-01-17T12:00:00Z | 19 | pending | 2026-01-24T12:00:00Z | - | missing | missing | landed |
| `example/widgets#1` | 2026-01-03T04:00:00Z | 11 | clean | 2026-01-10T04:00:00Z | - | passed | 0 | landed |
| `example/widgets#3` | 2026-01-06T00:00:00Z | 13 | regressed | 2026-01-13T00:00:00Z | follow-up 2026-01-11 | passed | missing | landed |
| `example/widgets#5` | 2026-01-03T05:00:00Z | 15 | regressed | 2026-01-10T05:00:00Z | reopened 2026-01-08 | failed | 30 | reopened |
| `example/widgets#6` | 2026-01-03T06:00:00Z | 16, 17 | regressed | 2026-01-10T06:00:00Z | reopened 2026-01-08 | passed | 15 (incomplete) | landed |
| `example/widgets#7` | 2026-01-06T03:00:00Z | 19 | clean | 2026-01-13T03:00:00Z | - | failed | 25 | landed |

## Other issues

| Issue | State | Reason | On GitHub now | Intervention minutes |
| --- | --- | --- | --- | --- |
| `example/gadgets#3` | unverified | acceptance has no evidence | landed | 8 |
| `example/widgets#2` | unverified | no acceptance record | landed | missing |
| `example/widgets#4` | not landed | acceptance names a pull request not shown on the default branch | merged elsewhere | missing |
| `example/widgets#8` | not landed | no acceptance record | in progress | missing |
| `example/widgets#9` | not landed | no acceptance record | in progress | missing |
| `example/widgets#10` | unclear | GitHub evidence does not show whether work landed | unknown | missing |

## Gaps to resolve

- Pull request `example/gadgets#18` has no issue link.
- Pull request `example/gadgets#20` has only an uncertain issue link.
- `example/gadgets#4`: GitHub shows a reopen that the log does not date.
- Log record `r36` for `example/widgets`: issue not in the outcomes.
