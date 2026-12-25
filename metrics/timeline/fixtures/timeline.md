# Stage timeline

Observed through minute 95. All times are in minutes. Definitions are in the timeline README.

Issues accepted: 5. Open: 1. Claim missing: 0. Not claimed: 0.

## Accepted issues

Claim to acceptance: p50 65, p90 85.

Of 283 minutes in total, critical-path waits took 172 (60.8%) and critical-path work took 89.
Another 0 were recorded but ambiguous, and 22 were not recorded. Coverage is 92.2%.

| Stage | Type | p50 | p90 | On critical path | Share of elapsed | Observed | Missing | Not recorded |
| --- | --- | --- | --- | --- | --- | --- | --- | --- |
| Quota wait | wait | 25 | 25 | 25 | 8.8% | 1 | 0 | 4 |
| Inference | work | 8 | 20 | 55 | 19.4% | 4 | 1 | 0 |
| Local build | work | 4 | 6 | 5 | 1.8% | 3 | 1 | 1 |
| CI queue | wait | 1 | 4 | 7 | 2.5% | 4 | 1 | 0 |
| CI execution | work | 3 | 21 | 29 | 10.2% | 4 | 1 | 0 |
| Review | wait | 17 | 55 | 123 | 43.5% | 5 | 0 | 0 |
| Merge | wait | 2 | 4 | 9 | 3.2% | 4 | 1 | 0 |
| Human intervention | wait | 8 | 8 | 8 | 2.8% | 1 | 1 | 3 |

## Issues

| Issue | State | Elapsed | Critical waits | Critical work | Ambiguous | Unrecorded | Wait share | Coverage |
| --- | --- | --- | --- | --- | --- | --- | --- | --- |
| `fast` | accepted | 65 | 58 | 6 | 0 | 1 | 89.2% | 98.5% |
| `parallel` | accepted | 36 | 6 | 30 | 0 | 0 | 16.7% | 100.0% |
| `restart` | accepted | 67 | 41 | 15 | 0 | 11 | 61.2% | 83.6% |
| `slow` | accepted | 85 | 54 | 30 | 0 | 1 | 63.5% | 98.8% |
| `unclear` | accepted | 30 | 13 | 8 | 0 | 9 | 43.3% | 70.0% |
| `waiting` | open | 35 | 27 | 6 | 0 | 2 | 77.1% | 94.3% |

## Stages by issue

Each cell is elapsed / on the critical path.

| Issue | Quota wait | Inference | Local build | CI queue | CI execution | Review | Merge | Human intervention |
| --- | --- | --- | --- | --- | --- | --- | --- | --- |
| `fast` | - | 3 / 3 | 1 / 1 | 1 / 1 | 2 / 2 | 55 / 55 | 2 / 2 | - |
| `parallel` | - | 12 / 12 | 6 / 0 | 4 / 4 | 21 / 18 | 17 / 0 | 2 / 2 | - |
| `restart` | 25 / 25 | >=12 / 12 | - | 1 / 1 | 3 / 3 | 6 / 6 | 1 / 1 | 8 / 8 |
| `slow` | - | 20 / 20 | 4 / 4 | 1 / 1 | 6 / 6 | 49 / 49 | 4 / 4 | - |
| `unclear` | - | 8 / 8 | ? | ? | ? | 13 / 13 | ? | ? |
| `waiting` | - | 6 / 6 | - | - | - | 27 so far / 27 | - | - |

## Waits that delayed delivery

Longest first. An open issue is still being delayed.

| Issue | State | Wait | Minutes | From | To | Span |
| --- | --- | --- | --- | --- | --- | --- |
| `fast` | accepted | review | 55 | 37 | 92 | `(events)` |
| `slow` | accepted | review | 49 | 31 | 80 | `(events)` |
| `waiting` | open | review | 27 | 68 | 95 | `(events)` |
| `restart` | accepted | quota wait | 25 | 15 | 40 | `r-quota` |
| `unclear` | accepted | review | 13 | 62 | 75 | `(events)` |
| `restart` | accepted | human intervention | 8 | 52 | 60 | `r-human` |
| `restart` | accepted | review | 6 | 64 | 70 | `(events)` |
| `parallel` | accepted | CI queue | 4 | 22 | 26 | `p-e2e-queue` |
| `slow` | accepted | merge | 4 | 80 | 84 | `s-merge` |
| `fast` | accepted | merge | 2 | 92 | 94 | `f-merge` |
| `parallel` | accepted | merge | 2 | 44 | 46 | `p-merge` |
| `fast` | accepted | CI queue | 1 | 34 | 35 | `f-queue` |
| `restart` | accepted | CI queue | 1 | 60 | 61 | `r-queue` |
| `restart` | accepted | merge | 1 | 70 | 71 | `r-merge` |
| `slow` | accepted | CI queue | 1 | 24 | 25 | `s-queue` |

## Spans left out

| Issue | Span | Stage | Reason |
| --- | --- | --- | --- |
| `restart` | `r-lost` | inference | missing end |
| `unclear` | `u-build` | local build | reversed |
| `unclear` | `u-ci` | CI execution | unaligned |
| `unclear` | `u-merge` | merge | missing start |
