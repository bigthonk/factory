# What happened while completed builds waited for review?

Run from the repository root with Python 3.9 or newer. The first two commands
read the same [synthetic export](sample.json). The next two run the
[matched comparison](#compare-waiting-with-starting-another-build).
For a held queue, [compare one extra turn, reviewer or worker](#which-held-cases-would-gain-a-reviewer).
The report uses only the standard library and Factory.

```sh
python3 -m metrics.review_capacity_cost
python3 -m metrics.review_capacity_cost metrics/review_capacity_cost/sample.json
python3 -m metrics.review_capacity_cost --compare
python3 -m metrics.review_capacity_cost --compare metrics/review_capacity_cost/cohorts.json
python3 -m unittest discover -s metrics/review_capacity_cost
```

## Read the example

Four builds finish by minute 12. Three spend time waiting. Of the three
with known status at 12, one still waits. Two reach independent review in
6 and 9 minutes from completion, or 6 and 0 minutes from readiness.

| Attempt | Observed review wait | New base while waiting | Repeated checks |
| --- | --- | --- | --- |
| Grove 1 | 2–8 | Blue at 5 | 1, job 2 repeats job 1 |
| Orchard 1 | 4–12, still waiting | Amber at 7 | 0 |
| Grove 2 | 10–10, after nine minutes of CI | None | 0 |
| Orchard 2 | 5–7, log ends early | Unknown | Unknown |

These intervals sum to **16 build-minutes**. The shared reviewer has at
least one build waiting from 2 to 12, or **10 reviewer-minutes**. The
union after the first matching refusal on each attempt covers 3 to 12,
or 9 minutes. Further refusals add no overlapping time. Two of three
assessable builds face possible revalidation. Only one of three with
complete evidence actually repeats a check. The repeated job appears
twice in the export and counts once.

## Prepare a frozen export

Use one common minute clock and inclusive `through` horizon. Only combine
projects, attempts, review routes and job evidence the reader is authorized
to see together. Keep private inputs and reports outside this checkout
under the same access controls. The report includes identifiers. It
cannot establish permissions, verify identities, infer missing attempts,
fetch data, schedule work, approve changes or call a provider.

1. From actual admissions, put each **completed** build once in `builds`,
   keyed by the [Reserve audit](../../scheduling/reviewer_reserve/README.md#check-reservations-against-later-service)
   `repo#key`. Use a unique key per attempt and revision. Record its
   `completed` minute, `head_sha`, `builder` provider, selected independent
   `reviewer` provider and stable subscription `route` from the authorized
   review handoff. The builder cannot be the reviewer. Use null for both
   reviewer and route when unknown. Exclude hypothetical admissions from
   scheduler comparisons.
2. Copy the corresponding `observations` from the [refusal replay](../../scheduling/refusal_replay/README.md)
   passes. Use actual `ready` after any prerequisite CI and ordered
   `events` with minute, provider and kind. Preserve `reason` on refusals.
   Only the first matching `started` ends the wait. Self-review and other
   providers cannot qualify. Bind same-provider events to the selected
   route upstream. The trace alone lacks that identity. Supply null or
   omit the observation if uncertain. An empty event list confirms no
   service. For a partial log add `observed_through` and include only
   the contiguous prefix through that minute. Stop before the first gap.
   A completion without a matching start cannot establish the wait.
3. Pin `base` to the base tip at readiness. For each attempt supply
   `changes` on that repository and target branch through the full horizon,
   even if review observations end early. Give each minute and new base
   tip, `[]` for no changes or null for incomplete history. Use one
   immutable head throughout. Start a separate attempt if the head moves.
   A distinct tip other than the original counts once, strictly after
   readiness and before first start, or through the last observed minute
   for an open wait. Resolve ties consistently with this convention.
4. Assemble `checks` from the [CI usage export](../ci_usage/README.md#local-export-format).
   Bind jobs to exactly one attempt using trusted PR and revision evidence.
   Keep repository-local positive job `id`, `workflow`, exact job `name`
   including matrix variants and `head_sha`. Add the independently verified
   tested `base` tip to each job. Convert execution start and finish to
   `started` and `completed` minutes on the same clock, with null for
   missing endpoints. Use executed jobs only. Include all relevant pages
   and attempts through the horizon. Set `complete` to false for gaps or
   unresolved bindings and omit ambiguous jobs. Use null for unavailable
   checks. A job on another head is excluded and marks coverage partial.
   Conflicting job IDs or reuse across attempts in a repository
   reject the input. These additions are local to this report.

## Accounting and limits

- `observed` is the denominator for each sum or build count. Null means
  unavailable. A partial positive wait proves the build waited but cannot
  establish its final status. Without a start, a log ending at readiness
  before the horizon leaves the wait null. If readiness is at the horizon,
  the build is still waiting with zero elapsed minutes. First-review sums
  cover only observed starts.
  Review waits use half-open intervals grouped by provider and route for
  each union. Reported minutes include observed prefixes only. Time after
  refusal describes the queue and cannot establish outage duration or
  causation. There is no conversion to tokens or billed cost.
- `predicted_exposure` counts builds with a new base during the observed
  wait, assuming validation may be base-sensitive. Even for a partial
  wait, complete base history can rule out exposure. If a new tip appears
  only after the review log cuts off, exposure stays unknown. A change
  alone proves no rerun.
- `measured` pairs a job finished by readiness on the original base with
  the first execution of the same workflow and name on each exposed tip
  for that head, starting at or after the change and by the horizon.
  A run may start after review begins. Same-tip retries and unrelated
  jobs add nothing. A start proves execution even without a finish.
  Inspect `reruns` for the paired IDs. The primary totals use only
  `reruns_complete` builds. Incomplete inventories, missing starts or
  uncertain original completions, and new tips in a review log gap
  give separate partial counts when comparable evidence exists. Zero
  partial pairs cannot rule out reruns. This measures repeated validation,
  regardless of outcome. It cannot show which checks policy required or
  what earlier review would have saved.

## Compare waiting with starting another build

`--compare` follows the issues already waiting in one project **and** the
next eligible issue, even if its build never finishes. In the [synthetic
example](cohorts.json) two tooling decisions have two issues waiting each.
Over the next eight minutes the matched observations are

| Action | Window | Accepted issues | Of which candidates | Repeated checks | Reviewer-minutes |
| --- | --- | --- | --- | --- | --- |
| Wait | [3, 11) | 1 of 3 | 0 of 1 | 1 | 5 |
| Start | [13, 21) | 2 of 3 | 1 of 1 | 0 | 8 |

The first two waits overlap from minute 3 to 6. Together they cover 3 to 8.
Job 2 appears twice and counts once. Issue 2 reaches acceptance at 11,
outside the window. Issue 5 lands without verification. Candidate 8 lacks
a match at queue depth one. The observation for candidate 10 ends at 37
and would need to reach 41.

### Assemble the comparison

Use one authorized export under the access restrictions above. The envelope
is local to this directory. Never pool projects to fill gaps.

1. Choose a positive integer `window_minutes` before examining outcomes.
   Set `epoch` to the UTC time of minute zero. Put the frozen input described
   above in `capacity`. Map every build key to its positive issue number in
   `attempts`, including retries. Keep all completed attempts through the
   horizon, including later builds of initially deferred issues.
2. From actual admission records and the pre-admission Reserve queue,
   supply `decisions`. Record the `repository`, `minute`, distinct `waiting`
   issue numbers and one new `candidate` with its prior `task_class`.
   Use `action: "start"` for a confirmed build start at that minute and
   `"wait"` for an explicit deferral for review. Use null for unknown
   action or class. A preview, a missing start or a completed build alone
   cannot establish the decision. Select disjoint sets of issues by a
   rule fixed in advance, for example the first eligible decision for
   each fresh queue. Reusing an issue across decisions is an error.
3. Put the JSON output of the [verified report](../verified/README.md)
   in `verified`, or null if unavailable. The fixture retains just the
   consumed fields. Supply independent acceptance evidence and a
   `watched` record through each window in that workflow. Set each
   decision's `complete` to true only when the queue, admissions, completed
   attempts and independent acceptance log are known to be exhaustive for
   its issues and window. A watch for regressions alone cannot establish
   that. The reader trusts these bindings, independence and coverage.
4. Run the second `--compare` command with your file. Check `incomplete`
   and its `gaps` first. The observed queue must equal the supplied queue,
   using readiness through just before first independent start. Both the
   capacity horizon and verified repository coverage must reach the end.
   Missing or unclear outcomes, prior acceptances, incomplete check evidence
   or open review logs cut short exclude the whole decision. The existing
   full-export check completeness rule can exclude a window even when the
   gap comes later.

Within each repository, candidate class and starting number of waiting
issues, pair complete decisions one to one in minute order, breaking ties
by candidate number. Excess decisions appear in `unmatched`. Without a
pair, `comparison` is null. Otherwise each arm reports decisions and distinct
issues as denominators. `accepted_candidates` is a subset of `accepted`.
Count the first standing `accepted_at` and measured repeat starts from the
decision minute up to, excluding, the end. Late evidence can revise prior
figures, so retain `as_of`. A known unverified landing or unlanded issue
contributes zero verified acceptances. Attempts completed at or after the
end cannot add a repeat because the base must change after readiness.
The table's `reviewer_minutes` come from each decision in `pairs`. They
union clipped waits by reviewer and route. Summing across decisions
could double count shared reviewer time, so `comparison` omits that sum.

These are descriptive counts. Matching leaves differences in difficulty,
other projects' demand and available reviewers. Missing observations can
also bias the sample. The comparison estimates no causal savings and
changes no scheduling decisions.

## Which held cases would gain a reviewer?

Run the synthetic two-case example from the repository root. The first
command uses the built-in pair. The following commands save that pair as
a snapshot and compare both reports on the same input.

```sh
(
  set -eu
  export HOME="$(mktemp -d)" PYTHONNOUSERSITE=1 PYTHONDONTWRITEBYTECODE=1
  trap 'if test -f "$HOME/batch.json"; then unlink "$HOME/batch.json"; fi; rmdir "$HOME"' EXIT
  python3 -m metrics.review_capacity_cost --marginal
  python3 -c 'import json; from scheduling.reviewer_reserve.replay import contention_fixture; print(json.dumps(contention_fixture()))' > "$HOME/batch.json"
  python3 -m scheduling.reviewer_reserve.outstanding --explain "$HOME/batch.json"
  python3 -m metrics.review_capacity_cost --marginal "$HOME/batch.json"
  python3 -m unittest discover -s metrics/review_capacity_cost -p test_marginal.py
)
```

In the [two-case example](../../scheduling/reviewer_reserve/README.md#explain-why-an-outstanding-case-is-waiting),
Grid gets the only eligible human, `arbiter`. Width requires a human.
The other available human, `reader`, already reviewed both changes.
The one remaining included turn is reserved for ordinary reviews.

| Single change | Covered | Effect |
| --- | --- | --- |
| Current | 1 of 2 | Grid gets `arbiter` |
| Included turns from 1 to 2 | 2 of 2 | Grid moves to `cedar`, Width gets `arbiter` |
| Idle workers from 2 to 3 | 1 of 2 | Width still waits |
| One eligible busy reviewer returns | Untested | No such reviewer in this snapshot |

The tests add a busy human `elm` to Width's approved list. Releasing Elm
alone also covers Width, with Grid staying put. Width counts once even
when two distinct changes would help. Another test caps the batch at one
and makes Grid eligible only for Cedar. The extra turn then replaces Width
with Grid for zero net gain.

### Read an authorized batch

Pass the **input snapshot** used by
[outstanding](../../scheduling/reviewer_reserve/README.md#export-one-authorized-json-object)
to `--marginal`. The report consumes `preview(snapshot, explain=True)` in
memory so every run checks the full export, including deferred records.
An explicit denial or unknown authorization anywhere stops the command
with exit 2 and no report. The exporter must authenticate the snapshot,
eligibility, identities, included balances and permission to see all cases
together. Keep inputs and results under the same access controls.

- `current` maps each covered issue to its proposed reviewer. `pending`
  counts distinct admitted cases, including those still `waiting`. Check
  `deferred` reasons and `closed` separately. Missing or stale batches
  have null counts. An observed empty batch has zero.
- Each entry in `scenarios` starts from that same plan. Add one included
  turn or idle worker to one provider, or make one eligible busy reviewer
  available. `value` is the resulting balance or state. The planner retains
  human requirements, exclusions, ordinary reserves, priority and batch
  limit. There is no new identity, combined change or limit increase.
  An empty scenario means no trial ran. A tested `net` of zero means
  unchanged total coverage. Check `newly_covered`, `moved` and `displaced`.
- Find an issue in `waiting` for all changes that cover it. `more_coverage`
  means at least one also increases total coverage. With `replacement`
  every gain costs another case its slot. Never sum alternative trials.
  `policy_blocked` means the approved list is empty or all listed options
  face role, human, refusal or reservation restrictions. Otherwise
  `no_gain` applies only to the tested changes and `untested` means none ran.
- Inspect `incomplete_cases`, `unknown_pools` and each wait's `evidence`
  even for positive results. An incumbent's missing option could free a
  reviewer for someone else. With gaps anywhere in the admitted batch,
  the report conservatively labels unresolved capacity questions
  `incomplete`. Use `--explain` on the original snapshot for details.

Coverage means a proposed review start. This simulation cannot predict a
refill, dispatch work, decide findings or establish acceptance.
