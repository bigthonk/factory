# Repeated friction to triage

For a person to read. It opens no ticket and proposes no fix.

11 closed issues: 10 accepted, 1 abandoned. Open issues left out of the ranking: 1.

| Rank | Stage / capability | Evidence | Affected | Clear | Incomplete | Use unknown |
| --- | --- | --- | --- | --- | --- | --- |
| 1 | handoff / write | Recurring, product evidence cited | 3 | 2 | 1 | 5 |
| 2 | check / build | Recurring, cause open | 2 | 2 | 1 | 6 |
| 3 | lookup / search | Recurring, other or mixed causes | 3 | 2 | 5 | 1 |
| 4 | prepare / access | Recurring, other or mixed causes | 2 | 0 | 0 | 9 |
| 5 | work / other | Not recurring | 1 | 0 | 0 | 10 |

**Evidence** describes the strongest single failure in the group. The counts cover all of them, so several issues can share a group in which nothing recurred.

Each row splits the same closed issues. **Clear** issues used the capability, have complete records and did not meet the failure. The last two columns are missing data, not good news.

## 1. handoff / write

**failure-1** · Recurring, product evidence cited. Issues affected: 3 (3 of 5 known results). Attempts identified: 3. Clients recorded: 2, with 0 attempts missing one.

Rework on these issues, whatever the reason: retries 1 (3 recorded), revisions requested in review 1 (3 recorded, 1 missing), failed checks 1, reviews 1, reopened 0.

Counterexamples, clear of this failure: issue-4, issue-5.

| Issue | Outcome | Cause | Local rows |
| --- | --- | --- | --- |
| issue-1 | accepted | product (reproduced) | memory 9, 13; cause labels 13 |
| issue-2 | accepted | product (compared) | memory 12; cause labels 14 |
| issue-3 | accepted | unknown (nobody assessed it) | reviews 3; labels 6 |

Open issues with a failure in this group: 1.

## 2. check / build

**failure-5** · Recurring, cause open. Issues affected: 2 (2 of 4 known results). Attempts identified: 2. Clients recorded: 2, with 0 attempts missing one.

Rework on these issues, whatever the reason: retries 2 (2 recorded), revisions requested in review missing, failed checks 2, reviews 0, reopened 0.

Counterexamples, clear of this failure: issue-4, issue-5.

| Issue | Outcome | Cause | Local rows |
| --- | --- | --- | --- |
| issue-9 | accepted | unknown (only symptoms cited) | memory 34; set aside labels 17 |
| issue-10 | accepted | unknown (assessed by its own worker) | memory 38; set aside labels 18 |

## 3. lookup / search

**failure-2** · Recurring, other or mixed causes. Issues affected: 3 (3 of 5 known results). Attempts identified: 3. Clients recorded: 2, with 0 attempts missing one.

Issues where every attempt that met it also met a lookup outage: 3.

Rework on these issues, whatever the reason: retries 0 (3 recorded), revisions requested in review missing, failed checks 0, reviews 0, reopened 0.

Counterexamples, clear of this failure: issue-2, issue-4.

| Issue | Outcome | Cause | Local rows |
| --- | --- | --- | --- |
| issue-5 | accepted | unknown (nobody assessed it) | memory 17 |
| issue-6 | accepted | unknown (nobody assessed it) | memory 19 |
| issue-7 | accepted | unknown (nobody assessed it) | memory 21 |

## 4. prepare / access

**failure-3** · Recurring, other or mixed causes. Issues affected: 2 (no clear issue to compare with). Attempts identified: 2. Clients recorded: 2, with 0 attempts missing one.

Issues where every attempt that met it also met a lookup outage: 2.

Rework on these issues, whatever the reason: retries 0 (2 recorded), revisions requested in review missing, failed checks 0, reviews 0, reopened 0.

| Issue | Outcome | Cause | Local rows |
| --- | --- | --- | --- |
| issue-6 | accepted | setup (fixed) | memory 23; cause labels 15 |
| issue-7 | accepted | setup (fixed) | memory 24; cause labels 16 |

## 5. work / other

**failure-4** · Not recurring. Issues affected: 1 (no clear issue to compare with). Attempts identified: 5. Clients recorded: 1, with 0 attempts missing one.

Rework on these issues, whatever the reason: retries 4 (1 recorded), revisions requested in review missing, failed checks 5, reviews 0, reopened 0.

| Issue | Outcome | Cause | Local rows |
| --- | --- | --- | --- |
| issue-8 | abandoned | unknown (nobody assessed it) | memory 31, 37, 44, 49, 52 |

## What is missing

- Closed issues with no named failure: 1 with complete records, 1 without. Only the first group is a negative result.
- Closed issues with a failed check or attempt, a review finding, a requested revision or a reopen that no record ties to a named failure: 6.
- Open issues with a named failure, not ranked yet: 1.
