# What happened while completed builds waited for review?

Run from the repository root with Python 3.9 or newer. Both invocations
read the same [synthetic export](sample.json). Substitute a local JSON file
for the second run. The report uses only the standard library and Factory.

```sh
python3 -m metrics.review_capacity_cost
python3 -m metrics.review_capacity_cost metrics/review_capacity_cost/sample.json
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
