# CI runner time per delivered change

Run from the repository root with Python 3.9 or newer. These commands use only the standard library and a fictional [local export](sample.json).

```sh
python3 metrics/ci_usage/ci_usage.py
python3 metrics/ci_usage/ci_usage.py --json
python3 -m unittest discover -s metrics/ci_usage
```

Pass a JSON file as the positional argument to replace the sample. The short report ranks workflows and lists PRs. The JSON report also breaks down seconds by repository, workflow and job name, commit and run attempt. Each attempt row includes its PR and commit. Keep local exports and their output private. The report includes labels from the input.

## Read the sample

The window covers the first hour of 2025 UTC. Nine distinct jobs appear, including one confirmed cancellation before start and one job with unknown duration. One additional expected job is missing. The following observations are **synthetic and partial**.

| PR | Work | Observed runner minutes |
| --- | --- | ---: |
| 1, landed | Two matrix jobs took 10 and 8 minutes. Only the failed job ran again, for 4 minutes. | 22 |
| 2, landed | A replacement commit superseded a 15-minute build. Its own build took 5 minutes. | 20 |
| 3, open | One job waited 2 minutes before cancellation. Another has no finish time. | 0 observed |
| 4, closed unmerged | Cancellation after 3 minutes with no evidence of cause. One job missing. | 3 |
| Unmatched | One minute of execution with no creation timestamp. | 1 |

The jobs consumed 46 observed runner minutes. The shorter matrix job ran entirely within the longer one, leaving 46 − 8 = 38 minutes with a job active. Known queue waits total 1 + 2 + 1 + 1 + 1 + 2 + 1 + 1 = 10 minutes. Across two landings, the overall ratio is 46 / 2 = 23 runner minutes per landing. Restricting the numerator to those two PRs gives (22 + 20) / 2 = 21.

**Try an earlier check in build first.** Its package job accounts for 15 of the 19 repeated runner minutes, compared with 4 minutes of test retries. Check whether the revision is still current before expensive packaging stages. The replacement arrived only a minute before cancellation, so a check at launch would have missed it. Only part of those 15 minutes might be avoidable. Measure replacement timing across more builds before changing concurrency.

## Local export format

This is a directory-local input convention. Assemble one JSON object like the sample from a frozen export. Use consistent repository, workflow and commit labels across pages. All timestamps must include an offset and have whole-second precision.

* `start` is inclusive and `end` exclusive. Include all attempts **requested** in the window and count their full observed durations, even if they finish later. A retry can fall into a different window from its initial attempt. Boundary selection needs an attempt-specific `requested_at`, so a missing or invalid value rejects the export.
* `complete` should be true only if the attempt inventory and PR inventory are complete. Otherwise the report warns. This flag says nothing about coverage of individual job pages.
* `pull_requests` includes every PR merged in the window, even those without CI, and any other linked PRs. Each entry has `repository`, positive integer `number`, snapshot `state` (open or closed) and `merged_at` (timestamp or explicit null). Merge time determines landing, with a warning if the PR is not marked closed. An absent `merged_at` field leaves merge status unknown. Merges outside the window stay separate. Both ratios use distinct landed repository/PR pairs as the denominator and return null for no landings.
* `attempts` contains `repository`, stable `workflow`, positive integer `run_id` and `run_attempt`, `head_sha`, `requested_at`, `pr` (one established PR number or null) and `pages`. Leave ambiguous associations unmatched. Keep attempts with no job data. Include prior attempts for context where available.
* Put **every page** of the [GitHub Actions jobs for a run attempt](https://docs.github.com/en/rest/actions/workflow-jobs#list-jobs-for-a-workflow-run-attempt) in `pages`, each with `total_count` and `jobs`. Use attempt-specific pages so a partial retry includes only the jobs that ran again. Identical PRs, attempts and jobs can recur. Pages combine by repository/run/attempt and jobs deduplicate by repository/job `id`. Conflicting records reject the export. Missing pages show up as a shortfall against the largest reported total. Absent totals, inconsistent totals, empty attempts and gaps before retries raise warnings. Entirely omitted runs cannot be detected from job pages alone.
* Each job needs a positive integer `id` and `name`. Keep `created_at`, `started_at`, `completed_at` and `conclusion` when available. Job creation to start approximates queue delay and can include scheduling or dependency waits. Start to completion measures execution. Missing, invalid or reversed endpoints leave the affected metric unknown. Counts and warnings accompany the observed sums. A missing start alone cannot establish zero execution.
* Two optional local annotations require independent evidence. Set `never_started: true` only for a confirmed pre-start cancellation with no start timestamp. Its execution is zero and its wait ends at cancellation. Set `superseded_by` on a cancelled job only when evidence explicitly links the cancellation to a replacement run ID. The report checks the replacement's first attempt for a later request on the same repository, workflow and PR with a different SHA, no later than the known cancellation time. Other cancellations retain unknown cause. A changed SHA by itself proves nothing.

## Accounting

`runner_s` sums measured job seconds. `active_s` is the length of the union of execution intervals within each group. `overlap_s` counts excess concurrent runner seconds (runner minus active), recomputed for each group. Three simultaneous jobs add two excess seconds per second. These measures exclude idle gaps and say nothing about end-to-end latency or billed spend.

`retry_s` counts observed execution in attempts above one, including partial reruns. An independent first attempt on the same commit does not establish a retry. `superseded_s` includes only confirmed cancelled jobs. A retry can itself be superseded. Rankings use `repeated_s`, the union of those two sets of jobs, counting each job once. A cancellation of unknown cause contributes to repeated work only if it was itself a retry. Matrix overlap is a separate observation and never sufficient evidence of repetition.
