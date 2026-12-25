# Handoff reuse report

**Simulated.** Two synthetic workers, observed through minute 60. Labels stand for names. Definitions are in the README.

Issues landed: 2 of 2. Reopened after that: 1. Accepted at the end: 1.

## Origin of each handoff

Compared with what a separate client read back from memory. A reconciliation is no attempt of a worker. It saves a correction after reading what landed.

| Handoff | Issue | Made in | Kind | Recorded by | Stored as approved | Author kept | Evidence kept | Corrects | Link kept |
| --- | --- | --- | --- | --- | --- | --- | --- | --- | --- |
| evidence-1 | issue-1 | attempt-1 | decision | worker-1 | yes | yes | 2 of 2 | - | - |
| evidence-2 | issue-1 | attempt-2 | observation | worker-2 | yes | yes | 1 of 1 | - | - |
| evidence-3 | issue-1 | reconciliation | observation | worker-1 | yes | yes | 3 of 3 | evidence-2 | yes |
| evidence-4 | issue-2 | attempt-4 | observation | worker-2 | yes | yes | 1 of 1 | - | - |
| evidence-5 | issue-1 | reconciliation | observation | worker-2 | yes | yes | 3 of 3 | evidence-1 | yes |
| evidence-6 | issue-1 | reconciliation | observation | worker-1 | yes | yes | 3 of 3 | evidence-2 | yes |

## Handoffs actually used

How many **other** workers got how far with each one, then what became of the work it came from.

| Handoff | Retrieved | Read | Cited | Verified | Review | Landing |
| --- | --- | --- | --- | --- | --- | --- |
| evidence-1 | 1 | 1 | 1 | 1 | accepted | replaced, landed, reversed |
| evidence-2 | 1 | 1 | 0 | 0 | rejected | replaced, landed, reversed |
| evidence-3 | 0 | 0 | 0 | 0 | - | - |
| evidence-4 | 0 | 0 | 0 | 0 | accepted | landed |
| evidence-5 | 0 | 0 | 0 | 0 | - | - |
| evidence-6 | 0 | 0 | 0 | 0 | - | - |

Verified uses between workers: 1, in 0 accepted issues. Observed in 2 of 2 issues.

Missed: 2 of 4 handoffs from another worker were available and never read. evidence-1 on issue-2 (not retrieved, lookup degraded). evidence-3 on issue-2 (not retrieved, lookup degraded).

## Memory failures and job failures

A memory failure is a lookup or a save that did not work. A job failure is a failed check or a rejection of the last revision, or no landing. Neither is counted as the other.

| Attempt | Issue | Worker | Lookup | Save | Memory failed | Checks | Review | Landed | Job failed |
| --- | --- | --- | --- | --- | --- | --- | --- | --- | --- |
| attempt-1 | issue-1 | worker-1 | no hits | saved | no | failed | accepted | no | yes |
| attempt-2 | issue-1 | worker-2 | ok | saved | no | passed | rejected | no | yes |
| attempt-3 | issue-1 | worker-1 | ok | no record | no | passed | accepted | yes | no |
| attempt-4 | issue-2 | worker-2 | unavailable | saved | yes | failed, passed | accepted | yes | no |

Only memory failed: 1. Only the job failed: 2. Both: 0. Neither: 1. Not known: 0.

Repeat failures: 1 of 3 recorded failures had already happened in an earlier attempt.

## Costs

| Issue | Attempts | Tokens | Actual USD |
| --- | --- | --- | --- |
| issue-1 | 3 | 3200 (3 of 3) | 0.550000 (2 of 3) |
| issue-2 | 1 | 1500 (1 of 1) | 0.400000 (1 of 1) |

The brackets show how many attempts have a figure. The 3 lookups with a figure returned at most 475 tokens together.

## Unavailable measurements

| Measure | Missing |
| --- | --- |
| Lookup latency | 4 of 4 lookups |
| Lookup tokens | 1 of 4 lookups |
| Actual cost | 1 of 4 attempts |
| Landed outcomes | 1 of 6 reads of GitHub |
| Comparison with memory off | 2 of 2 issues |

## Writes to memory

6 approved records were written. A reader found 6, and 6 of the approved ones unchanged and once. 3 results and outcomes held nothing new and were not saved. All 83 telemetry events stayed in local files.

Evidence available on 2 of 2 issues with memory. This is one invented story. It shows that the measures work and says nothing about how much memory helps.
