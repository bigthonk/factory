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
* Means use successful, completed **first attempts** with complete inventories and job pages, known execution, matching labels and successful required checks and classifiers. Partial retries could otherwise resemble cheaper full runs. Pending, cancelled and failed runs remain visible outside the means. `required_s` measures request to last required completion (**end-to-end wait to required checks**, including queue waits). Unrelated work finishing later only adds runner time.
* Within each group, model the baseline mean as the cost each eligible after run would have incurred. Gross runner savings equal the before minus after means of non-classifier execution. Subtract the increase in mean classifier cost once to get net runner savings, equivalently before minus after total runner means. `net_total_s` scales net runner savings by the eligible after count only. End-to-end wait savings (`required_saved_per_run_s`) is the difference of required-check wait means and is labeled separately from gross runner savings—queue contention can worsen end-to-end wait even when gross runner savings are large.
* Distinguish **missing data** from a **negative result**: negative modeled values indicate measured regressions (for example, added classifier overhead on a full run), whereas missing, incomplete, held-out, or insufficient comparable runs (`--min-samples N`, default `1`) leave `modeled` null and print `Savings unavailable`.
* These are observational comparisons. Small samples, different queue conditions, cache state, changes within a class and excluding failed or pending work can bias them. They do not establish causality, total rollout savings or billed spend.

## Collect `bigthonk/exograph#924` route annotations

[collect.py](collect.py) derives route annotations for the selective-routing workflow shipped in `bigthonk/exograph#924` (`workflow_version: "exograph-924-v1"`) from observed jobs, skip reasons and revision diffs—never from PR titles—and emits the merged `#180` comparison format consumed directly by `ci_usage.py --compare`.

### Offline synthetic walkthrough

Run from the repository root with Python 3.9 or newer. The [synthetic raw fixtures](fixtures/raw_before.json) (`fixtures/raw_before.json` and `fixtures/raw_after.json`) run completely offline with no accounts or network calls.

```sh
python3 metrics/ci_usage/collect.py --saved-compare \
  metrics/ci_usage/fixtures/raw_before.json \
  metrics/ci_usage/fixtures/raw_after.json
python3 metrics/ci_usage/collect.py --saved-compare \
  metrics/ci_usage/fixtures/raw_before.json \
  metrics/ci_usage/fixtures/raw_after.json --min-samples 2
```

To emit standalone `#180` annotated files and feed them into `ci_usage.py --compare`:

```sh
OUT="$(mktemp -d)"
python3 metrics/ci_usage/collect.py --saved metrics/ci_usage/fixtures/raw_before.json -o "$OUT/before.json"
python3 metrics/ci_usage/collect.py --saved metrics/ci_usage/fixtures/raw_after.json -o "$OUT/after.json"
python3 metrics/ci_usage/ci_usage.py --compare "$OUT/before.json" "$OUT/after.json"
```

**Synthetic fixture output only — never present these fixture numbers as observed production savings.** Each modeled row below has 1 synthetic eligible run per side (in seconds):

| Route / change class | Gross runner savings | Added classifier | Net runner savings | End-to-end wait savings to required checks | Notes |
| --- | ---: | ---: | ---: | ---: | --- |
| `editorial / editorial` | +2790 | +15 | +2775 | −60 | 5 scoped skips; queued `Required checks` worsens end-to-end wait despite runner savings |
| `ui / ui` | +1610 | +15 | +1595 | +415 | 5 scoped skips; cancelled matrix run (3/5 shards cancelled, 150 s) stays visible outside means |
| `full / full` | −10 | +15 | −25 | −25 | Measured negative result (added `CI scope` + `Required checks` overhead); baseline rename `src/old.rs -> site/moved.html` stays `full` |
| `full / editorial_fallback` | unavailable | unavailable | unavailable | unavailable | `workflow_dispatch` classifier fallback on `README.md`; isolated with 0 baseline matches |

Held-out synthetic runs remain visible in observed runner totals while excluded from modeled means: an unpaired baseline CI run (`missing_companion_web_run`), a cancelled Web matrix (`3/5` shards cancelled, including a never-started shard backed by `runner_id: null, steps: []`), a renamed job (`rust workspace checks` -> `renamed_or_unknown_jobs`), and an un-rebased pre-`#924` run inside the routed window (`mixed_regime_in_window`). Passing `--min-samples 2` withholds the 1-vs-1 rows as insufficient comparable samples.

### From workflow evidence to a comparison

Use the same repository and CI workflow ID on both sides. The collector assumes the job suite and policy shipped in `bigthonk/exograph#924`. Confirm those assumptions against the workflow at the tested revisions. Unchanged job names alone cannot rule out changes to what the jobs do.

For a saved export, follow the raw fixtures or start with `--gh --save-raw` below. Supply the time bounds, repository, regime, workflow IDs, `ci_runs` and `web_runs` (an explicit empty array when there were none). Record one entry per attempt with the request time, event, head SHA, status, conclusion and job pages with totals. Mark `complete: true` only for a verified inventory. Missing Web inventory or a supplied `web_inventory_status` other than `resolved` prevents estimation. Supply revision evidence from the event and the actual tested trees as described below. The offline path trusts the producer's evidence and completeness assertions.

* **Baseline.** Before #924, `ci.yml` ran seven jobs and `web.yml` ran five. The collector checks workflow IDs and job ownership, deduplicates attempts and rejects conflicting records. Both first attempts must fall inside the window within 60 seconds of each other and match the event, head SHA and branch. Pushes must target main. PR numbers must match for pull requests. Manual runs cannot pair. Each job inventory and its timing are checked against its own workflow before combining. Wait starts with the earlier request. Unpaired or retried Web attempts stay in the observed totals outside the means.
* **Routed.** After #924, `CI scope` selects work, including a reusable Web matrix (`web / web (...)`) or a skipped `web` on editorial changes. `Required checks` aggregates the results. The collector checks the job and skip pattern against the revision diff, including both names of renamed files. It checks execution order from scope to selected work, Rust to demo, and all executed jobs to the aggregate. A skipped job with positive execution time is contradictory. The common checks can run alongside scope.
* **Audit.** Inspect `collector.runs` for `observed_route`, `revision_route`, `skip_reasons`, `classifier_fallback`, `cancelled_matrix` and `holdouts`. Skip reasons distinguish `scoped_skip`, `dependency_failed_or_cancelled`, `classifier_not_successful` and `unexpected_skip`. These are inferences from job outcomes and dependencies. The collector never reads classifier logs.
* **Fallbacks.** Full execution on editorial or UI paths, a manual dispatch, a non-main push, a stale PR base or an empty diff can indicate fallback. With complete revision evidence, these use `route: "full"` and a separate `<path_route>_fallback` change class. Missing evidence blocks estimation. A reduced route inconsistent with the revision is held out.
* **Partial observations.** In auto mode, a mixed window excludes all runs. Explicit regimes exclude opposite or mixed runs. Retries containing only shared jobs inherit their first attempt's regime when available. Missing checks, renamed jobs, partial matrices, incomplete pages and unverifiable revisions prevent estimation. Observed times, including classifier time, remain visible. Standalone Web attempts are also collected in routed windows. If the Web filename returns HTTP 404, the collector tries the workflow inventory and marks unresolved inventory incomplete.
* **Timing.** Some skipped jobs have a start one second after completion. The collector clears an impossible skip start only with explicit `runner_id: null` and `steps: []`. The same evidence supports `never_started: true` on cancelled jobs with an absent start or a start at or after completion. A missing field provides no such proof.
* **Synthetic data.** Keep `synthetic: true` on fixtures. The collector and standalone comparison propagate the marker.

### Reproduce a public window (opt-in read-only `gh`)

Network access is strictly opt-in via `--gh`. Keep raw and annotated exports **outside the repository** (for example, in a temporary directory). Use ordered, non-overlapping UTC windows before and after `bigthonk/exograph#924` merged (`2026-12-26T10:07:14Z`):

```sh
OUT="$(mktemp -d)"
python3 metrics/ci_usage/collect.py --gh \
  --repo bigthonk/exograph \
  --start 2026-12-26T08:25:00Z --end 2026-12-26T10:07:00Z \
  --regime baseline --event push --branch main \
  --save-raw "$OUT/before_raw.json" -o "$OUT/before.json"

python3 metrics/ci_usage/collect.py --gh \
  --repo bigthonk/exograph \
  --start 2026-12-26T12:50:00Z --end 2026-12-26T14:30:00Z \
  --regime routed --event push --branch main \
  --save-raw "$OUT/after_raw.json" -o "$OUT/after.json"

python3 metrics/ci_usage/collect.py --saved-compare "$OUT/before_raw.json" "$OUT/after_raw.json"
python3 metrics/ci_usage/ci_usage.py --compare "$OUT/before.json" "$OUT/after.json" --min-samples 2
```

The public events feed changes over time. Rerunning the same window can yield fewer verified ranges or no comparable samples at all. Preserve the two raw files locally to reproduce a particular comparison offline. Inspect coverage before drawing conclusions. Runner seconds and elapsed wait do not measure billed spend or isolate the effect of other queue changes.

### Access boundaries and limitations

* **Read-only access boundaries**: `--gh` invokes only `gh api -X GET` under `repos/<owner>/<name>/...`, validates `<owner>/<name>` against path traversal or query injection, requires affirmative public repository visibility unless `--allow-private` is explicitly passed, and never requests workflow logs or artifacts. Standard GitHub REST responses transiently include fields such as `display_title`, commit messages, authors, `actor` logins, and `runner_name` in memory; `collect.py` never inspects PR titles or commit messages and retains only accounting identifiers, timestamps, statuses, conclusions, step-status summaries, and changed file paths in serialized exports. HTTP status detection parses explicit `HTTP <status>` diagnostics (never bare digit substrings such as `404 ms`), and API/transport failures fail closed with a missing-data diagnostic rather than reporting zero runs or zero savings, without echoing tokens, auth errors, or local file paths.
* **Push range verification**: GitHub's workflow runs API does not expose `github.event.before`. For `push` runs on `main`, `--gh` reads `repos/<owner>/<name>/events` (up to 300 recent public events) plus surrounding main-push runs up to 240 seconds beyond each window boundary (two 120-second matching intervals) and requires a bidirectional 1:1 unique match between first-attempt main push runs and `PushEvent`s on `refs/heads/main` matching `head_sha` within 120 seconds of `run.created_at`, then calls `compare/<before>...<head>` and verifies `status == "ahead"`, `merge_base_commit.sha == before`, and an explicit `files` list under 300 entries. Pushes without unique matching `PushEvent` evidence (whether expired, not yet emitted, rewound, or matching multiple runs/events across window boundaries) are held out (`unverified_push_range`) rather than inferred from earlier runs. Saved exports for `push` runs on `main` must supply `push_range_verified: true` alongside a valid nonzero `base_sha` consistent with `head_sha` and `files`.
* **PR snapshot limitation**: Because GitHub's Actions runs REST API does not expose the historical `refs/pull/<n>/merge` commit or base SHA tested at invocation time, live `--gh` `pull_request` runs are held out (`unverified_pr_merge_snapshot`) rather than trusting mutable current PR file lists (which can drift when the base branch advances or race between metadata and file fetches). To include `pull_request` runs in modeled means, supply a saved export with matching `ref: "refs/pull/<pr>/merge"`, valid nonzero `base_sha`, valid nonzero `merge_parents: [base_sha, head_sha]`, `head_sha`, explicit matching `revision.pr`, and verified `files` from git or CI artifacts.
* **API pagination and conservative file cutoff**: `--gh` verifies consistent `total_count` and distinct record IDs across paginated object endpoints (rejecting conflicting payloads for the same ID while deduplicating identical replays) and flags inventories over GitHub's 1,000-run search cap as incomplete (`complete: false`). For compare diffs, `--gh` applies a conservative `< 300`-file cutoff without further pagination (marking responses with `>= 300` files or absent `files` as incomplete). Split wide time windows into smaller non-overlapping windows if a window approaches 1,000 runs.
* **Non-push/non-PR events**: For events such as `workflow_dispatch`, `--gh` records the event fallback trigger without fabricating an empty file diff (`files_complete: false`), holding the run out of modeled means unless a saved export supplies verified revision files.
* **Retry window boundaries and inventory scope**: The first attempt uses the workflow listing's `created_at` for both window membership and elapsed wait. GitHub's `created=START..END` filter selects runs by first-attempt creation time, so `--gh` explicitly records `inventory_scope` (`created_in_window_only` by default, or `created_in_window_plus_<N>h_retry_lookback` with `--retry-lookback-hours N` to scan recent pre-window runs updated in-window for retries). Retries of runs created before the lookback boundary are outside GitHub's `created=` filter; `complete: true` certifies the declared scope (including resolved Web workflow inventory), not exhaustive all-time retry discovery. For retries where GitHub keeps prior-attempt `created_at` unchanged, `--gh` compares timestamps strictly after the prior attempt's start and latest job timestamp, distinguishes job-creation timestamps from execution-start timestamps, and sets `complete: false` whenever only execution-start evidence is available or timestamps conflict/cannot distinguish attempts.
* **Workflow evolution**: Job renames or new matrix shards outside `exograph-924-v1` are detected and held out rather than guessed; comparing across a workflow schema change requires a new frozen version profile.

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
