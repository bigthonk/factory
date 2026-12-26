# CI runner time per delivered change

Run from the repository root with Python 3.9 or newer. These commands use only the standard library and a fictional [local export](sample.json).

```sh
python3 metrics/ci_usage/ci_usage.py
python3 metrics/ci_usage/ci_usage.py --json
python3 -m unittest discover -s metrics/ci_usage
```

Pass a JSON file as the positional argument to replace the sample. The short report ranks workflows and lists PRs. The JSON report also breaks down seconds by repository, workflow and job name, commit and run attempt. Each attempt row includes its PR and commit. Keep local exports and their output private. The report includes labels from the input.

## Compare selective routing

Use two ordered, non-overlapping exports. Try the public synthetic [before](before.json) and [after](after.json) files offline.

```sh
python3 metrics/ci_usage/ci_usage.py --compare metrics/ci_usage/before.json metrics/ci_usage/after.json
python3 metrics/ci_usage/ci_usage.py --compare metrics/ci_usage/before.json metrics/ci_usage/after.json --json
```

Each completed row below has one eligible run on each side. Times are seconds.

| Route / change | Observed runner before → after | Observed time to required checks before → after | Modeled gross | Added classifier | Modeled net |
| --- | ---: | ---: | ---: | ---: | ---: |
| editorial / docs | 1860 → 90 | 1870 → 90 | 1790 | 20 | 1770 |
| Inspector / ui | 960 → 380 | 670 → 390 | 600 | 20 | 580 |
| full / mixed | 660 → 680 | 670 → 690 | 0 | 20 | −20 |
| editorial / copy | queued → queued | unknown | unavailable | unknown | unavailable |

The editorial run used 20 seconds for classification, 60 for the gate and 10 for a cancelled preview running alongside it. Inspector's baseline checks ran in parallel. Full fallback kept the whole suite and added classification. The workflow display name changed between files.

### Prepare authorized exports

Use the existing [local format](#local-export-format) for each window. Run the ordinary report on each file to inspect retries, queueing and coverage. Then use `--compare` on the same files with these additional attempt fields. No shared format changes are required.

* Copy attempt-specific `status` and `conclusion` from the Actions run export. Keep queued attempts even when there are no job pages. Use a stable `workflow` such as the string form of the workflow ID. Display `name` is ignored. Keep replacements with different IDs separate.
* Supply trusted, nonempty `route`, `workflow_version` and `change_class` labels. Use the route actually taken after rollout, including full fallback. For the baseline, apply the same frozen routing rules to the recorded changes to identify the equivalent route. Use a version of the comparable job suite and check policy, independent of the routing switch. Change it if the underlying work or policy changes. Leave uncertain labels absent. Matching is exact within repository and workflow.
* List all required job names in `required_checks` and all classifier job names in `classifier_jobs` from the applicable policy. Use explicit `[]` for a known absence of classifiers. Include matrix variants by exact name. All jobs sharing a listed name must succeed. Only use this comparison when the required checks and classification are covered by the same run. External checks, separate classifier workflows and unknown routing decisions require additional evidence.

For a public workflow where read access and annotations are available, an optional read-only example for one known first attempt follows. Set `repo` and `run` to an authorized public repository and run ID. These GETs require a configured CLI and network access, and are outside the offline example and tests.

```sh
gh api "repos/$repo/actions/runs/$run/attempts/1" --jq '{id,workflow_id,head_sha,created_at,run_attempt,status,conclusion}'
gh api --paginate "repos/$repo/actions/runs/$run/attempts/1/jobs" --jq '{total_count,jobs:[.jobs[] | {id,name,status,conclusion,created_at,started_at,completed_at}]}'
```

Set `repository` to the repository label and `workflow` to the string form of `workflow_id`. Map `id` to `run_id` and first-attempt `created_at` to `requested_at`. Collect each jobs response as one page. Repeat for the authorized inventory, including attempts that never started. Keep exports outside the repository. The CLI only reads local files. It cannot establish authorization, detect entirely omitted runs or recover annotations from a workflow title.

### Interpret the comparison

* Observed totals sum known execution from **all** in-window attempts, including cancellations and retries. A partial sum of zero can mean no timing evidence. JSON includes each attempt, its classifier and cancellation contributions, and exclusion reasons. An explicit skipped job without a start contributes zero. A cancelled job without a start needs the existing `never_started` evidence.
* Means use successful, completed **first attempts** with complete inventories and job pages, known execution, matching labels and successful required checks and classifiers. Partial retries could otherwise resemble cheaper full runs. Pending, cancelled and failed runs remain visible outside the means. `required_s` measures request to last required completion, including waits. Unrelated work finishing later only adds runner time.
* Within each group, model the baseline mean as the cost each eligible after run would have incurred. Gross savings equal the before minus after means of non-classifier execution. Subtract the increase in mean classifier cost once to get net savings, equivalently before minus after total runner means. `net_total_s` scales net by the eligible after count only. Required time saved is the difference of required means. Negative values indicate regressions. Without eligible observations on **both** sides, `modeled` is null.
* These are observational comparisons. Small samples, different queue conditions, cache state, changes within a class and excluding failed or pending work can bias them. They do not establish causality, total rollout savings or billed spend.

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
