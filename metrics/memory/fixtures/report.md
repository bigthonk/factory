# Memory reuse report

Observed through minute 52. 8 issues, 10 attempts. Memory was on for 5, off for 4 and not recorded for 1. Another 0 were assigned and never ran. Definitions are in the README.

## Verified reuse between workers

Verified uses: 2. Distinct evidence: 1. Uses in accepted issues: 2. Observed in 2 of 4 issues with memory on. Checks set aside because the checker was not independent: 1.

## Stages

Each piece of evidence counts once per issue. The last three columns follow evidence from another worker, over issues where both stages were observed. Issues still running, whose later stages can change: 1.

| Stage | Issues observed | Evidence | Other worker | Own | Unknown author | Kept from previous | Issues with both | Skipped previous |
| --- | --- | --- | --- | --- | --- | --- | --- | --- |
| Available | 4 of 4 | 7 | 6 | 0 | 1 | - | - | - |
| Retrieved | 4 of 4 | 5 | 4 | 0 | 1 | 4 of 6 | 4 | 0 |
| Read | 4 of 4 | 4 | 3 | 0 | 1 | 3 of 4 | 4 | 0 |
| Cited | 2 of 4 | 2 | 2 | 0 | 0 | 2 of 3 | 2 | 0 |
| Verified | 2 of 4 | 2 | 2 | 0 | 0 | 2 of 2 | 2 | 0 |

## Missed handoffs

Evidence from another worker that was available and never read: 3 of 6, 2 of them in issues still running. Observed in 4 of 4 issues.

| Issue | Evidence | Reason | Still running |
| --- | --- | --- | --- |
| issue-4 | evidence-2 | retrieved, not read | no |
| issue-7 | evidence-1 | not retrieved, lookup degraded | yes |
| issue-7 | evidence-2 | not retrieved, lookup degraded | yes |

## Lookups

Degraded attempts: 3 of 5 with a recorded lookup. No lookup recorded: 0.

Lookups: 5. ok 2, stale 0, degraded 1, no hits 0, timeout 1, denied 0, unavailable 1.

| Measure | Total | Median | Lookups recorded | Lookups missing |
| --- | --- | --- | --- | --- |
| Milliseconds | 2620 | 260 | 4 | 1 |
| Tokens returned | 450 | 75 | 4 | 1 |

## Repeat failures

A failure repeats when another attempt recorded it earlier. Each counts once per attempt.

| Memory | Attempts observed | Failures | Repeats |
| --- | --- | --- | --- |
| on | 3 of 5 | 1 | 1 |
| off | 4 of 4 | 3 | 1 |
| not recorded | 0 of 1 | 0 | 0 |

## Writes

4 records hold 2 distinct pieces of evidence. This is volume. It is not a measure of value and does not rate workers.

## Memory on and off

Compared: 4 of 8 issues. Issues left out:

| Reason | Issues | Which |
| --- | --- | --- |
| Not started | 1 | issue-8 |
| Arm not recorded | 1 | issue-6 |
| Mixed arms | 1 | issue-5 |
| Mixed models | 0 | - |
| No counterpart | 1 | issue-7 |

### fix / small / low / model-1

| Measure | Memory on | Memory off |
| --- | --- | --- |
| Issues | 2 | 2 |
| Attempts | 3 | 3 |
| Accepted issues | 2 of 2 | 2 of 2 |
| Issues still running | 0 | 0 |
| First check passed | 1 of 2 | 0 of 2 |
| Retries | 1 over 2 | 1 over 2 |
| Reopened issues | 0 | 0 |
| Issues with a repeat failure | 1 of 2 | 1 of 2 |
| Median active minutes | 12 over 2 | 12.5 over 2 |
| Median tokens | 950 over 2 | 1300 over 2 |
| Median actual USD | 0.080000 over 1 (1 missing) | 0.130000 over 2 |
| Degraded attempts | 1 of 3 | not applicable |
| Workers | 3 | 2 |
| Start minutes | 22 to 31 | 1 to 14 |

Workers on both sides: 1.

These differences are descriptive. Assignment was not checked for randomness. Start order, worker skill, unfinished work, evidence that existed only for some issues and what a worker remembers from earlier issues can each explain a gap.
