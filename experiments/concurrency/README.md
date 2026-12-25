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
| Accepted issues | 104.0 ± 5.3 | 148.4 ± 8.5 | 150.9 ± 8.6 |
| Awaiting adjudication | 0.5 ± 0.6 | 0.1 ± 0.4 | 0.0 ± 0.0 |
| Abandoned | 1.2 ± 1.5 | 2.9 ± 1.6 | 5.2 ± 2.1 |
| Unfinished | 6.2 ± 1.2 | 72.6 ± 9.9 | 344.9 ± 12.8 |
| Not started | 488.1 ± 5.1 | 376.0 ± 8.1 | 98.9 ± 11.6 |
| Queue wait p50 minutes | 0.0 ± 0.0 | 223.7 ± 35.8 | 610.8 ± 33.9 |
| Queue wait p90 minutes | 13.2 ± 1.7 | 359.1 ± 52.8 | 1029.0 ± 39.0 |
| Queue wait p95 minutes | 17.0 ± 2.5 | 373.9 ± 53.9 | 1082.2 ± 37.7 |
| Review backlog mean | 0.2 ± 0.1 | 32.9 ± 4.5 | 165.2 ± 6.8 |
| Review backlog peak | 3.0 ± 0.4 | 64.5 ± 9.4 | 327.6 ± 12.8 |
| Review backlog end | 0.6 ± 0.7 | 61.6 ± 10.2 | 326.4 ± 12.7 |
| Worker utilization percent | 100.0 ± 0.0 | 100.0 ± 0.0 | 100.0 ± 0.0 |
| Reviewer utilization percent | 68.2 ± 2.7 | 98.1 ± 0.5 | 98.5 ± 0.1 |
| Rework percent of worker minutes | 30.2 ± 2.4 | 30.8 ± 1.6 | 22.5 ± 1.2 |
| Retry minutes | 1147.8 ± 133.7 | 2500.6 ± 232.9 | 4697.0 ± 359.2 |
| Revision minutes | 1670.5 ± 216.8 | 2441.8 ± 261.2 | 2416.7 ± 276.1 |
| Rebase minutes | 79.9 ± 30.2 | 978.4 ± 211.9 | 1524.2 ± 212.2 |
| Approved reviews lost to conflicts | 0.8 ± 0.7 | 2.1 ± 1.1 | 0.8 ± 1.1 |
| Cost units | 19424.7 ± 390.7 | 33324.6 ± 65.7 | 52580.6 ± 21.0 |
| Cost units per accepted issue | 187.1 ± 9.6 | 225.3 ± 12.9 | 349.5 ± 22.0 |

| Step | Paired gain in accepted issues | Gain per added worker | Seeds better / worse |
| --- | ---: | ---: | ---: |
| 4 to 8 workers | 44.4 ± 7.5 | 11.09 | 20 / 0 |
| 8 to 16 workers | 2.5 ± 5.8 | 0.32 | 14 / 5 |

In this model, delivery stops improving at about six workers. Going from 4 to 8 workers helped in every seed. Going from 8 to 16 added 2.5 issues on average, with some seeds worse, while the final review backlog grew from about 62 to 326 changes and cost per accepted issue rose by about 55%. Workers stay fully busy throughout, so worker utilization alone would hide the problem.

To see the smaller steps, run

```sh
python3 experiments/concurrency/simulate.py --workers 4 5 6 7 8
```

The steps to 5 and 6 workers helped in all 20 seeds. The steps to 7 and 8 changed the mean by less than two issues each.

The plateau follows the review pool. Change it with `--reviewers`. The mean gain from 8 to 16 workers is -0.3 issues with one reviewer, 2.5 with two, 20.4 with three and 86.5 with four.

## Assumptions

All values are in `ASSUMPTIONS` in [simulate.py](simulate.py) and are copied into each result.

- **Time.** One continuous window of 2,400 minutes. Two reviewers give a fixed budget of 4,800 review minutes.
- **Work.** 600 tasks are ready at minute zero, more than 16 workers can start. If you raise `--workers` until "Not started" reaches zero, a plateau may mean too little work.
- **Matched inputs.** Each random value is a hash of the seed, task, purpose and occurrence. A task's third review has the same length and verdict at every worker count. Differences between worker counts are paired by seed.
- **Conflicts.** Each task has a 40% chance of touching one of 12 shared areas. The rest are independent. When a change lands, any other attempt already begun in that area is stale and needs a rebase and another review. The model finds this when a reviewer picks the change up or tries to land it. Overlaps here are ones a dispatcher failed to predict.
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
