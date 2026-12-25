# Worker capacity and review queues

When do extra workers stop improving delivery if review capacity stays fixed? This experiment runs 4, 8 and 16 simulated workers against the same synthetic workloads and the same two reviewers.

**These are simulated predictions from invented assumptions. Nothing here was observed or fitted to a real installation.** The result file records `observed_performance` as `null`.

## Reproduce

With Python 3.9 or newer, from the repository root, run

```sh
python3 experiments/concurrency/simulate.py --check
```

This reruns all 20 seeds, prints the tables below, and compares the output byte for byte with [sample-result.json](sample-result.json) and its [SHA-256 checksum](sample-result.json.sha256). It exits with status 1 on a mismatch. It needs no network, account or installed package. Run the tests with

```sh
python3 -m unittest discover -s experiments/concurrency
```

## Sample result

Each cell is the mean ± sample standard deviation across 20 seeds. The result file also has the minimum and maximum, and accepted issues for every seed.

| Simulated metric | 4 workers | 8 workers | 16 workers |
| --- | ---: | ---: | ---: |
| Accepted issues | 103.9 ± 5.2 | 149.1 ± 8.3 | 150.9 ± 8.9 |
| Awaiting adjudication | 0.5 ± 0.6 | 0.1 ± 0.4 | 0.0 ± 0.0 |
| Abandoned | 1.2 ± 1.5 | 2.8 ± 1.6 | 5.2 ± 2.2 |
| Unfinished | 6.2 ± 1.1 | 71.4 ± 9.7 | 344.3 ± 13.0 |
| Not started | 488.2 ± 5.1 | 376.6 ± 8.2 | 99.5 ± 11.5 |
| Queue wait p50 minutes | 0.1 ± 0.2 | 221.0 ± 35.6 | 609.8 ± 33.4 |
| Queue wait p90 minutes | 12.8 ± 1.8 | 353.9 ± 48.3 | 1028.2 ± 39.2 |
| Queue wait p95 minutes | 16.9 ± 2.6 | 369.6 ± 49.7 | 1080.0 ± 40.2 |
| Review backlog mean | 0.2 ± 0.1 | 32.5 ± 4.4 | 164.8 ± 6.9 |
| Review backlog peak | 2.8 ± 0.4 | 63.4 ± 8.9 | 327.2 ± 12.8 |
| Review backlog end | 0.3 ± 0.6 | 61.0 ± 9.6 | 325.7 ± 12.9 |
| Worker utilization percent | 100.0 ± 0.0 | 100.0 ± 0.0 | 100.0 ± 0.0 |
| Reviewer utilization percent | 68.1 ± 2.8 | 98.1 ± 0.5 | 98.5 ± 0.1 |
| Rework percent of worker minutes | 30.4 ± 2.4 | 31.1 ± 1.7 | 22.6 ± 1.2 |
| Retry minutes | 1147.2 ± 138.6 | 2485.9 ± 231.7 | 4685.1 ± 361.1 |
| Revision minutes | 1669.3 ± 223.7 | 2445.0 ± 239.4 | 2421.1 ± 268.7 |
| Rebase minutes | 101.3 ± 43.0 | 1036.3 ± 199.3 | 1579.7 ± 224.3 |
| Approved reviews lost to conflicts | 0.8 ± 0.8 | 1.8 ± 1.1 | 0.6 ± 1.0 |
| Cost units | 19405.2 ± 399.4 | 33324.6 ± 65.7 | 52580.6 ± 21.0 |
| Cost units per accepted issue | 187.2 ± 9.8 | 224.2 ± 12.4 | 349.6 ± 22.9 |

| Step | Paired gain in accepted issues | Gain per added worker | Seeds better / worse |
| --- | ---: | ---: | ---: |
| 4 to 8 workers | 45.2 ± 7.6 | 11.30 | 20 / 0 |
| 8 to 16 workers | 1.9 ± 6.1 | 0.23 | 11 / 7 |

In this model, delivery stops improving at about six workers. Going from 4 to 8 workers helped in every seed. Going from 8 to 16 added 1.9 issues on average and made 7 of 20 seeds worse, while the final review backlog grew from about 61 to 326 changes and cost per accepted issue rose by about 56%. Workers stay fully busy throughout, so worker utilization alone would hide the problem.

To see the smaller steps, run

```sh
python3 experiments/concurrency/simulate.py --workers 4 5 6 7 8
```

The steps to 5 and 6 workers helped in all 20 seeds. The steps to 7 and 8 added 2.2 and 0.2 issues on average.

The plateau follows the review pool. Change it with `--reviewers`. The mean gain from 8 to 16 workers is -0.2 issues with one reviewer, 1.9 with two, 21.6 with three and 88.3 with four.

## Assumptions

All values are in `ASSUMPTIONS` in [simulate.py](simulate.py) and are copied into each result.

- **Time.** One continuous window of 2,400 minutes. Two reviewers give a fixed budget of 4,800 review minutes.
- **Work.** 600 tasks are ready at minute zero, more than 16 workers can start. If you raise `--workers` until "Not started" reaches zero, a plateau may mean too little work.
- **Matched inputs.** Each random value is a hash of the seed, task, purpose and occurrence. A task's third review has the same length and verdict at every worker count. Differences between worker counts are paired by seed.
- **Conflicts.** Each task has a 40% chance of touching one of 12 shared areas. The rest are independent. When a change lands, any other attempt already begun in that area is stale. The model finds this when a reviewer picks the change up or tries to land it, and sends it back for a rebase and another review. If a stale change is already due for a retry or revision, the worker rebases it first and that time is counted as rebase work. Overlaps here are ones a dispatcher failed to predict.
- **Retries.** Each attempt has a 20% chance of failing its checks. Three failures in a row abandon the task.
- **Review.** The queue is first in, first out. Each review has a 35% chance of requesting changes. As in the starter replay, a task that has not landed after five reviews awaits adjudication.
- **Workers.** A worker submits a change and takes the next job without waiting for review. Rework goes before new tasks.
- **Durations.** Uniform whole minutes: first attempt 30 to 90, retry or revision 10 to 50, rebase 5 to 25, review 10 to 30.
- **Cost.** One unit per busy worker minute and three per review minute, including unfinished work. Idle time is free. Units are not a currency.

## Reading the metrics

- **Accepted** means a simulated reviewer approved the change and it landed. The model has no notion of correctness or escaped defects.
- **Queue wait** covers each entry into the review queue. Percentiles use the nearest rank. Changes still waiting at the end count at their age so far, so long waits are understated.
- **Backlog** counts changes waiting for a reviewer, excluding those under review. The mean is weighted by time.
- **Rework** is the share of worker minutes spent on retries, revisions and rebases. It falls at 16 workers because many changes never reach a reviewer who could send them back.
- **Variance** covers random draws only. It says nothing about whether the assumptions fit your installation. Replace them with measured values before using the result to plan capacity.

## Interface notes

This experiment reads and writes no shared files. The starter replay format allows one attempt per issue and has no event for entering the review queue, so it cannot express these runs. Comparing a prediction with observed work would need something like the following, proposed here only as a starting point.

```json
{"id":"q","minute":4,"issue":"B","kind":"submitted","attempt":2}
{"id":"r","minute":9,"issue":"B","kind":"review_started","attempt":2}
```

From these two events a consumer should report a queue wait of five minutes for the second attempt.
