# Accepted issues and seven-day regressions

A merged pull request is not yet a delivered issue. This report extends the [scorecard](../scorecard/README.md) with [GitHub outcomes](../../integrations/github/README.md) to answer three questions. Which issues were accepted, with evidence? How does that compare with merge volume? What went wrong in the seven days after?

All fixture data is **synthetic**. The tool runs offline, uses only the Python standard library (3.9 or newer) and takes no external actions.

## Run it

From the repository root:

```sh
python3 -m metrics.verified.report
python3 -m metrics.verified.report --format json
python3 -m metrics.verified.report --as-of 2026-01-19T08:00:00Z
python3 -m unittest discover -s metrics/verified
python3 -m unittest discover -s examples/replay
```

The first two commands print the published [Markdown](fixtures/report.md) and [JSON](fixtures/report.json). The third shows what was known an hour earlier, before the evidence for `example/widgets#7` was recorded. Both test suites should print `OK`. Use `--outcomes` and `--log` to read other files. Invalid input exits with status 2 and prints no report.

## Check a proposed acceptance after landing

Before recording an acceptance in the log, run `post_merge` on a saved
[GitHub reader](../../integrations/github/README.md) checkpoint. The historical
report above trusts the log. This separate command checks whether the
required default-branch jobs and later validation support the claim.
It only reads local files and prints JSON. It cannot merge, waive checks,
rerun jobs, update the log or close an issue.

Run the synthetic example from the repository root in an isolated home.

```sh
(set -eu
export HOME="$(mktemp -d)" PYTHONNOUSERSITE=1 PYTHONDONTWRITEBYTECODE=1
trap 'if test -f "$HOME/state.json"; then unlink "$HOME/state.json"; fi; rmdir "$HOME"' EXIT
python3 -m unittest discover -s examples/replay
python3 -m unittest discover -s metrics/verified
python3 -m unittest discover -s integrations/github
python3 -m unittest discover -s integrations/github/failure_ownership
d=metrics/verified/fixtures
python3 integrations/github/run.py --fixture "$d/landing.json" --state "$HOME/state.json"
python3 -m metrics.verified.post_merge "$HOME/state.json" "$d/claims.json" "$d/post_merge.json"
)
```

The example was checked with 4 replay, 60 verification, 56 GitHub and 30
ownership tests. Each suite should print `OK`.

The branch check passed. Pull 31 landed at midnight. The replay test
follows issue 1 through these observations.

| Evidence so far | State | Verified issues |
| --- | --- | ---: |
| Landing only | `landed` | 0 |
| Required browser job queued | `awaiting_verification` | 0 |
| Job 11 failed at 00:04 UTC, with the same owner as job 12 | `failed` | 0 |
| Validation recorded at 00:09 and job 22 passed on a descendant at 00:10 | `failed` | 0 |
| Job 20 passed on the landed commit at 00:12:15 | `verified` | 1 |

The last command shows the final state. Confirmation took **735 seconds**.
Job 11 remains in `checks[].attempts`. Compare its workflow, run, attempt,
job and revision with the [shared failure example](../../integrations/github/failure_ownership/README.md).
Routing to issue 1072 has no effect on acceptance.

### Supply evidence

1. Use the completed checkpoint saved with `--state`. The printed outcomes
   omit the merge SHA. The adapter reconstructs the association and follows
   `landing.via` to the carrier's `merge_commit` on the recorded default branch.
   It ignores pull-head verdicts. Use one repository and one access boundary
   per invocation. Keep authorized exports and results outside the checkout
   under their original permissions. Identifiers and name digests can be sensitive.
2. Prepare a local [selection](fixtures/claims.json) with one claim per
   issue and one selected pull per claim. From trusted requirements and run
   metadata, bind every required job by workflow ID, run ID, kind and exact
   case-sensitive name including shard. Mark `complete` true only for an
   exhaustive set. Never choose runs by their results.
3. In `validations`, supply proposed `accepted` log records with the extra
   field `revision` for the exact commit validated. Each must name the same
   repository, issue, single pull and evidence, with `at` strictly after
   landing. Use UTC timestamps to the second. Omit unavailable records.
   Keep proposals separate from the historical log. For a verified result,
   use `verified_at` as the earliest supported acceptance time when preparing
   the ordinary log record and retain the actual recording time.
4. Supply one [workflow inventory](fixtures/post_merge.json) per workflow,
   using the attempts format described below. Include all attempts. Add
   the triggering `event`, `branch` and finished jobs' `completed_at` from
   trusted metadata. Only `push` jobs on the default branch with the exact
   landed `revision` qualify. A browser job must also show that exact
   `tested_revision`. Use full lowercase 40-hex IDs. Omit inaccessible
   inventories or set `complete` false for partial ones. No logs are needed.
   For unfinished jobs, omit `completed_at`, leave `conclusion` absent or
   null and include `status` (`queued`, `in_progress`, `pending`, `waiting`
   or `requested`). Without that status the outcome is unknown. These
   additions are local to this command.

### Read the result

An uncertain link, absent landing or subsequent reopen leaves the claim
`unknown`. A confirmed landing without a usable commit, time or selection
stays `landed`. After selection, missing validation, absent jobs and
inconclusive attempts leave it `awaiting_verification`. Check each job's
state, gaps and attempt reasons to distinguish missing data from observed
work in progress. An unresolved exact failure takes priority. Pending,
skipped, cancelled or mismatched jobs cannot clear it.

Verification requires success in the latest numeric attempt of **each**
selected run, complete inventories and matching validation. Missing run
attempts, conflicting metadata or a selective retry omitting the required
job in the latest attempt prevent verification. For each required job,
take the completion time of the first success in its current sequence
of successes. Include the earliest `recorded_at` among matching validations
regardless of file order. Confirmation runs from landing until the latest
of these times.
Another success in that sequence adds no time or issue. A later failure
can change the current result. Archive earlier reports separately.

The exporter vouches for freshness, scope, check selection, checkout,
clock accuracy and completeness. The command cannot detect silent omissions,
prove that an assertion ran, infer policy, identify reverts or assess
multi-pull claims. A report exits 0 even with gaps. Unreadable files,
duplicate JSON keys, conflicting validation IDs, repeated selections for
an issue or ambiguous workflow inventories for the same scope exit 2.

## Recheck a delivery after a rerun

Keep the original JSON report. The supplemental command reads it alongside
the required jobs recorded at verification and a newer workflow inventory.
Replay the synthetic example from the repository root in an isolated home.

```sh
(set -eu
export HOME="$(mktemp -d)" PYTHONNOUSERSITE=1 PYTHONDONTWRITEBYTECODE=1
trap 'if test -f "$HOME/history.json"; then unlink "$HOME/history.json"; fi; rmdir "$HOME"' EXIT
python3 -m unittest discover -s examples/replay
python3 -m unittest discover -s metrics/verified
python3 -m unittest discover -s integrations/github/failure_ownership
python3 -m metrics.verified.report --format json > "$HOME/history.json"
d=metrics/verified/fixtures
cmp "$HOME/history.json" "$d/report.json"
python3 -m metrics.verified.revalidate "$HOME/history.json" "$d/proofs.json" "$d/workflow.json"
)
```

Expect 4 replay, 60 verification and 30 ownership tests to pass.
All **9** historical acceptances remain. Four have recorded jobs. Before
the reruns all four pass. The current counts are as follows.

| State | Issues | What changed |
| --- | ---: | --- |
| `reopened` | 1 | For widgets #1, job 1001 passed. Job 81 failed on attempt 2 of run 101. The successful repair in run 102 tested another revision. |
| `pending` | 1 | For widgets #3, job 83 is in progress. |
| `still_verified` | 1 | For widgets #5, only the optional large shard failed. |
| `insufficient_coverage` | 6 | Job 87 has no known outcome or active status. Five acceptances lack a proof binding. |

### Prepare the inputs

1. Use a saved `metrics.verified.report --format json` from the time of
   verification. For each accepted issue, match its first standing
   `repository`, `issue`, `accepted_at` and `evidence` exactly. The published
   report does not identify the individual required jobs.
2. Record those jobs separately as in [proofs.json](fixtures/proofs.json).
   Take the required set from the trusted verification record, including
   all relevant revisions for a multi-pull delivery. Each entry in
   `required` is the original successful job with its numeric `workflow_id`.
   Set `complete` to true only when the list is exhaustive. Omit the binding
   if the original evidence is unavailable. An empty file of bindings is
   represented by `[]`. Never infer requirements from current job results.
3. Supply one [workflow inventory](fixtures/workflow.json) per repository
   and workflow, using the [attempts export](../../integrations/github/failure_ownership/README.md)
   before log processing. Include all attempts, including the original
   success. Mark only a full current export `complete: true`. Omit unavailable
   inventories. For unfinished jobs add `status` (`queued`, `in_progress`,
   `pending`, `waiting` or `requested`) with null or absent `conclusion`.
   Finished jobs have `status: completed` or no status. These proof and
   status conventions are local to this command.
4. Substitute those paths in the last command. Inspect each check's
   `original` and `current` attempt and job IDs. If either job fails
   the head, kind or checkout comparison, `unmatched_job` identifies it
   for investigation and `current` stays null. For browser jobs the
   `name_digest` also matches the attempts chronology. Keep files and
   output within one authorized access boundary, outside the checkout.
   Repository, evidence, commit, run and issue identifiers and guessable
   name digests can be sensitive. The command never opens job logs, follows
   links, contacts GitHub, publishes checks or changes an issue.

### Interpret the result

The highest numeric attempt **within the recorded run** is authoritative.
Both jobs must match the repository, workflow, checked head (`revision`),
kind and exact job name including shard. Browser jobs also require the same
actual checkout (`tested_revision`). Use full lowercase 40-hex IDs. Aggregate
gates have no inferred checkout. Only a matching explicit `failure` reopens
a claim. Another run cannot supersede this one, even on the same head.

Each accepted issue counts once. A confirmed required failure takes priority,
then insufficient coverage, then pending. All required checks must succeed
for `still_verified`. Optional conclusions do not count. Missing run numbers,
a selective rerun without the required job in the latest attempt, an
unconfirmed original, incompatible checkouts, unsupported conclusions and
contradictory statuses leave gaps. Rejected job metadata can obscure the
run identity, so the whole workflow inventory becomes inconclusive.
Check individual rows for simultaneous problems.

The report trusts the supplied snapshots, bindings, access, completeness
and freshness. It cannot detect silent omissions, determine branch policy,
verify individual assertions or establish a new acceptance. Only the
original and current jobs are compared. Historical windows and cohorts
stay in the archived report. A report exits 0 even with gaps. Malformed
inputs, duplicate JSON keys, ambiguous bindings or duplicate inventories
for the same scope exit 2 without a report.

## Input

**[Outcomes](fixtures/outcomes.jsonl)** hold one JSON object per line with a `repository`, a `read_at` time and the `outcomes` that `integrations/github/run.py` prints. `read_at` is when that read started. For each repository the report uses the latest read at or before `--as-of`.

**[The log](fixtures/log.jsonl)** is a local proposal, and no shared file changes. It takes its kinds from the scorecard where they exist, but uses UTC times and GitHub numbers so that it can be joined with outcomes. Each record has `id`, `repository`, `kind`, `at` (when it happened) and `recorded_at` (when it was first written down).

| Kind | Extra fields | Meaning |
| --- | --- | --- |
| `accepted` | `issue`, `pulls`, `evidence` | Someone verified the acceptance criteria against these pull requests. `evidence` names the record. Without it, nothing is accepted. |
| `passed`, `failed` | `issue`, `pull` | The combined check result for one revision |
| `intervention` | `issue`, optional `minutes` | A person stepped in. `0` minutes records that nobody had to. |
| `reopened` | `issue` | GitHub outcomes count reopens but do not date them, so the log does |
| `reverted` | `pull`, optional `by` | A landed pull request was reverted, `by` another one if known |
| `follow_up` | `issue`, `pull` | `pull` fixes a problem left by the earlier `issue`, even if it closes another one |
| `watched` | none | Someone looked for reopens, reverts and follow-up fixes up to `at` |

```json
{"id":"r29","repository":"example/gadgets","kind":"accepted","at":"2026-01-12T12:00:00Z","recorded_at":"2026-01-12T12:00:00Z","issue":1,"pulls":[11,12],"evidence":"acceptance/gadgets-1"}
```

Records can arrive in any order. Keep `id` and `recorded_at` on a redelivery. An exact repeat is ignored, and the same ID with other content stops the run. The same regression recorded under two IDs counts once. `evidence` is a short name. Links are refused, because they could be private.

## Definitions

The unit is one issue in one repository, however many pull requests, retries or acceptances it took.

| Issue state | Meaning |
| --- | --- |
| Accepted | An `accepted` record with evidence, and every pull request it names has reached the default branch. The later of the two sets the time. |
| Landed, not verified | Linked work landed, but no acceptance stands. The reason is given. |
| Unclear | GitHub evidence does not show whether work landed, or an accepted change has no landing time |
| Not landed | Everything else, including accepted work that is only on another branch |

An acceptance does not stand if the issue is reopened before the named work lands, or if a named pull request was reverted before that point.

**Merge volume.** Each merged pull request appears once, under the best evidence for it: named in a standing acceptance, a later fix or revert, linked to an issue without a standing acceptance, only an uncertain link, or no link. An acceptance record also counts as a link. Missing links are listed by number under "Gaps to resolve".

**Cohort.** An issue belongs to the UTC week, starting on Monday, of its first standing acceptance. It stays there after a regression, a second acceptance or a repair. Landed pull requests are counted in the week they landed. "Late evidence" counts issues whose acceptance was recorded after their week had ended. Such evidence changes a past week, so quote the as-of time with any figure.

**Seven-day window.** It starts at acceptance and ends 168 hours later. A regression at the exact end falls outside. Regressions are reopens, reverts of a linked pull request or of the one that carried it to the default branch, and follow-up fixes. A fix or revert takes its landing time from GitHub when that is known, otherwise from the log. One named in the first acceptance is part of the delivery and does not count.

| Window | Meaning |
| --- | --- |
| Pending | The GitHub read or the `watched` record does not reach the end. A regression already seen is shown separately. |
| Regressed | At least one regression in a complete window |
| Clean | A complete window with none |
| Unclear | A complete window with none known, but GitHub shows a reopen the log does not date, or another linked pull request that may have landed after the acceptance and within the window. Record it as a `follow_up`, or name it in an `accepted` record if it was part of the delivery. |

The regression rate is regressed out of regressed and clean. Pending and unclear windows stay out and are printed beside it. Later regressions are listed, but do not change it.

**First-pass rate.** As in the scorecard, this is accepted issues whose first check passed, out of those whose first check is known. A replacement pull request does not reset it. The first check is missing if none was recorded, a linked pull request landed before it, results conflict at the same second, or an earlier linked pull request has checks on GitHub but none in the log.

**Intervention minutes.** People's minutes add up for the whole issue, including work after acceptance. Coverage separates issues with all minutes, with incomplete minutes, and with no record. No record is not zero.

## Fixture worked by hand

The report is as of 19 January 2026, 09:00 UTC. Tests compare the output with these figures.

| Issue | Story | Accepted | Window |
| --- | --- | --- | --- |
| `widgets#1` | Lands cleanly | 3 Jan | clean |
| `widgets#3` | Accepted on 5 Jan, reaches the default branch through #12 on 6 Jan, fixed by #22 on 11 Jan | 6 Jan | regressed |
| `widgets#5` | Reopened on 8 Jan and still open | 3 Jan | regressed |
| `widgets#6` | Reopened on 8 Jan, delivered again by #17 and accepted twice | 3 Jan | regressed |
| `widgets#7` | #19 replaces #18. Evidence from 6 Jan is recorded on 19 Jan. | 6 Jan | clean |
| `gadgets#1` | Needs #11 and #12. #13 reverts #11 on 15 Jan. | 13 Jan | pending, already regressed |
| `gadgets#2` | Follow-up fix on 16 Jan, after the window | 5 Jan | clean |
| `gadgets#4` | GitHub shows a reopen, the log does not | 7 Jan | unclear |
| `gadgets#5` | Accepted two days ago | 17 Jan | pending |

- 9 of 15 issues are accepted, against 18 landed pull requests. `widgets#2` and `gadgets#3` landed without evidence. `widgets#10` is unclear. `widgets#4`, `#8` and `#9` have not landed.
- Of 19 merged pull requests, 11 are named in an acceptance (widgets 11, 13, 15, 16, 17, 19 and gadgets 11, 12, 14, 17, 19) and 3 are later work (widgets 22, gadgets 13, 15). Another 3 have only an issue link (widgets 12, 14 and gadgets 16), 1 has an uncertain link (gadgets 20) and 1 has none (gadgets 18). All but widgets 14 are on the default branch.
- Complete windows with a known result are 3 regressed and 3 clean, so 3 of 6. With 1 unclear and 2 pending, that makes 9.
- First checks passed on 5 of 7. `widgets#5` and `#7` failed theirs. `gadgets#4` has none, and `gadgets#5` landed before its first one.
- Intervention minutes are 0 + (20+10) + 15 + 25 + 12 = 82 over 2+2+1+1 = 6 interventions. One on `widgets#6` has no minutes. 4 issues have all minutes, 1 is incomplete and 4 have no record.

## Limits

- The report trusts the log. It checks that evidence is named, not that the evidence is sound.
- A `watched` record claims everything up to its time, without gaps.
- Reverting a middle layer of a stack needs a `reverted` record for each pull request it took out.
- A log record about an issue or pull request missing from the outcomes is listed and otherwise has little effect. Read GitHub again to resolve it.
- An issue opened for a follow-up fix counts as its own delivery if it is accepted.
