# Does better ordering or better model choice help more?

This experiment compares four policies on the same work and the same quota:

| Policy | Order of equal tasks | Model for each kind of work |
| --- | --- | --- |
| baseline | [Dispatcher](../../dispatcher/README.md), by name | The operator's first choice |
| critical-path | [Unlock score](../../scheduling/unlock/README.md), most blocked work first | The operator's first choice |
| model | Dispatcher, by name | Learned from recorded outcomes |
| combined | Unlock score | Learned from recorded outcomes |

**All records, tapes and rates here are invented.** The results say nothing about real models. Nothing starts a worker, calls a provider or changes a setting.

## Run it

From the repository root, with Python 3.9 or newer and only the standard library:

```sh
python3 -m unittest discover -s examples/replay
python3 -m unittest discover -s experiments/routing
python3 -m experiments.routing.compare
python3 -m experiments.routing.compare --scenario drift --json
```

Expect 4 and 74 passing tests. The third command prints [expected.txt](expected.txt) exactly, in about 10 seconds on 16 cores. The last one prints one scenario with every comparison and setting as data. Bad input exits with status 2 and prints no report.

## Results

Each scenario plays 40 variations. Every policy gets the same 40, so each is compared with the baseline run by run. These are the average differences, and **bold** marks those whose 95% interval excludes zero.

| Scenario | Policy | Minutes to release | Verified per hour | Defects landed | Longest wait | Recommended |
| --- | --- | ---: | ---: | ---: | ---: | --- |
| `release`: one model is better at one class | critical-path | **-6.45** | -0.01 | +0.07 | **+5.85** | |
| | model | -2.62 | **+0.53** | **-2.08** | +0.65 | |
| | combined | **-9.20** | **+0.54** | **-2.08** | **+4.95** | yes |
| `drift`: that model has got worse since | critical-path | **-6.45** | +0.01 | +0.05 | **+5.85** | yes |
| | model | **+10.78** | **-0.11** | **+0.45** | **+4.47** | |
| | combined | +4.40 | **-0.10** | **+0.45** | **+10.55** | |
| `scarce`: that model has 30% of its allowance | critical-path | **-5.88** | -0.01 | +0.07 | **+5.85** | |
| | model | -3.00 | **+0.16** | **-0.75** | +1.80 | |
| | combined | **-14.75** | **+0.20** | **-0.68** | +4.42 | yes |
| `thin`: 8 calibration records per model and class | critical-path | **-6.45** | -0.01 | +0.07 | **+5.85** | yes |
| | model | 0 | 0 | 0 | 0 | |
| | combined | **-6.45** | -0.01 | +0.07 | **+5.85** | |
| `control`: no prerequisites, equal models | all | 0 | 0 | 0 | 0 | |

The baseline releases after 182 minutes, or 189 in `scarce` and 67 in `control`. It verifies 5.5 to 6.2 changes an hour.

- **The two changes help different goals.** Better ordering shortens the release, with no clear change in quality. Better model choice lands fewer defects and does not clearly shorten the release.
- **The gain from ordering is small, and other work pays for it.** The longest wait grows by about 6 minutes. The unlock score only breaks ties among tasks that have waited equally long, and only for their first four passes, which are four minutes here.
- **Old evidence can mislead.** In `drift`, the choice learned from the calibration sample no longer holds. The held-out sample shows that, and the report rules out both policies that use it.
- **Quota limits what a better model can do.** In `scarce`, its allowance runs out and the work falls back to the usual model.

## How it stays fair

**Two samples.** The policy for each task class and review risk is learned from the `calibration` sample. The runs draw their outcomes only from the `holdout` sample. A change found in both, as an issue or as a review case, stops the comparison. So does a shared attempt. The tapes hold task classes and no outcomes.

**Choosing a model.** A choice moves away from the operator's default only if both have at least 20 calibration records in that class and their 95% intervals do not overlap. For reviewers it compares the share of defective changes they held up, and catching any defect holds a change. Only cases that every reviewer saw with the same defects count, both here and in the runs. A reviewer who also stops clearly more clean changes is not chosen. Records of another model version do not count.

**Same work and quota.** Every policy gets the same tasks, durations, outside use, allowances and luck. A variation scales durations by 80% to 120%, rounded down to whole minutes, and shuffles issue names, because names decide ties in the dispatcher.

**Rules that hold for every policy.** An audit rebuilds each run from its log. It works out the permitted policy from the settings and the authors in the log, and the permitted route from the [capacity replay](../capacity_shadow/README.md)'s own restatement of the provider rules. Neither uses the code that made the choice. It also checks each start, charge, refusal, quota report and review result against the log and the tape. Last, it repeats the run and compares the whole log. It found no violation in the 640 runs. A policy with a violation cannot be recommended, and a violation in the baseline rules out every policy.

- **Provider authorization.** `choices` in [trial.json](fixtures/trial.json) lists the policies that the operator lets the experiment pick from. Each is an ordinary [provider policy](../../providers/README.md), with its own fallbacks and causes. Metered routes and paid overages stay off.
- **Reviewer independence.** No provider or model family that wrote any revision of a change may review it. If the chosen reviewer is an author, the default reviewer takes over.
- **Repository fairness.** Each repository keeps its slots. Unlock scores reorder work within a repository and never change which repository goes next.

## Reading the report

| Measure | Meaning |
| --- | --- |
| Minutes to release | From the start until the milestone is accepted. An unreleased one counts at the end of the tape. |
| Released before the tape ended | Share of runs. A policy that releases fewer runs than the baseline cannot be recommended, even if its average is earlier. |
| Releases with no defect landed | Share of runs where the milestone and everything it requires were accepted without a defect |
| Verified changes per hour | Accepted changes without a defect |
| Defects landed | Accepted changes with a defect that the reviewer missed |
| Rework rounds | Times a review sent a change back, rightly or not |
| Handed to a person | Changes still held after three reviews. A person then takes 45 minutes and gets it right. |
| Longest wait, starved tasks | Time from when a task could first start until it does. 90 minutes or more is starved. |
| Mean wait, other repository | The same wait in the repository without the milestone |

**Clear or unclear.** A difference is clear if its 95% interval excludes zero. Releases, handovers and starved tasks are rare in a single run, so they use an exact sign test instead, and the report shows in how many runs they went up or down. That test ignores size, so an improvement must also show in the average. The interval is too narrow when few runs differ, so if fewer than half do, an improvement must pass the sign test too. Neither rule excuses a change for the worse.

**Flags.** A `regression` is a measure that got clearly worse, or a learned choice that is clearly worse on held-out records. `low confidence` marks a goal with no clear change, a learned choice that the held-out records do not confirm, or too few records. `(blocks)` means that the policy cannot be recommended. Only the two waits may get worse. They block a policy if their 95% interval reaches beyond 15 and 5 minutes, even when the change is unclear. Other unclear changes for the worse are listed but do not block.

**Recommendation.** At most one policy is proposed, for an operator to approve. It must clearly improve release time or verified changes, and no flag may block it. The one that improves both wins, then the one that changes fewer settings. The output lists each setting with its old and new value, and the changes that undo it. It names no issue or worker, and nothing reads it. `apply()` in [compare.py](compare.py) shows the check a consumer would need: it refuses if a setting no longer has the expected old value.

## Use your own records

Keep real records out of this checkout. Write the invented ones to a folder beside it to see the layout, then replace them:

```sh
python3 -m experiments.routing.compare --scenario release --export ../routing-records
python3 -m experiments.routing.compare --scenario release --records ../routing-records
```

`calibration` and `holdout` each hold two files:

- `issues.jsonl` is a [model comparison](../../metrics/model_comparison/README.md) snapshot. A first revision counts as clean if its check passed and it was verified without another generation attempt. Issues with several authors, a rescue or an unknown outcome are left out and counted.
- `reviews.json` has the `trials` from the JSON report of [review quality](../review_quality/README.md), and `arms`, which gives the provider and model of each arm, such as `{"gemini": {"provider": "gemini", "model": "gemini-example"}}`. Add `rounds` to each trial, the number of reviews that arm gave the case. That report does not have it, but its `log.jsonl` shows it. Trials with several rounds are left out, because they may have caught later what they first missed. So are trials that report did not score. If `extra` is above zero in any trial of a case, a reviewer found a real defect outside the answer key, and the case is left out for every reviewer. Case and defect IDs must be text.

Use the model names in `trial.json`, and split by time so that the held-out records are newer. The report then calls them `imported` and gives their number. It still says `simulated`, because the runs are.

## Limits

- More variations do not add evidence about models. That comes only from the held-out records, and the intervals in the tables leave out the uncertainty in those rates. The held-out result of each learned choice shows it.
- Many measures are compared at 95% without correction, so an occasional false flag is expected. The policy is also picked on the same runs that are reported. Confirm it on a fresh sample before relying on the size of a gain.
- Recorded outcomes show how models did on the work they were given. Within a class, one may have had easier tasks.
- A rework succeeds at one rate per model across all classes, because reworks are few. The rate is the share of rejected first revisions that one rework fixed. A false alarm leaves a clean change clean. Reviewers miss defects independently in each round.
- Codex is assumed to take 15% longer than the others, and rework to take half the time and turns. These and the other numbers in `trial.json` are guesses. The tolerated waits were set after a first look at these results.
- The scenarios were written to show each kind of outcome. Unlock scores work within one repository, because the capacity replay has no prerequisites across repositories.
- The fairness rule was checked on tapes without path conflicts. With them, picking another task can change how many tasks fit beside it.

## Proposed interface extension

No shared file changes. The [review quality](../review_quality/README.md) report could add the `rounds` field above to each trial. A dispatcher that wanted to use a learned choice would need a task class on each queued issue, for example `"class": "fix/Python/small/low"`, set before the work is assigned. A consumer should treat a missing class as the operator's default policy.
