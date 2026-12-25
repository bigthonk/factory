# Overflow trial

When frontier capacity is short, can a cheaper paid route take some of the work without lowering quality? This experiment sends eligible work through the [triage benchmark](../triage/README.md)'s recommended models and the [budget ledger](../../providers/budget/README.md), then compares the result with doing everything on the frontier model.

**Everything here is simulated.** The work, answers, reviewers, minutes and bills are invented, and the models do not exist. The numbers show how the comparison works, not how any real model performs. Nothing starts a model, opens a connection or pays.

## Run it

From the repository root, with Python 3.9 or newer and no other packages:

```sh
python3 -m unittest discover -s examples/replay
python3 -m unittest discover -s experiments/overflow
python3 -m experiments.overflow.replay
python3 -m experiments.overflow.replay --scenario rollback
```

Expect 4 and 48 passing tests. The third command prints [expected.txt](expected.txt). The last one prints every step of one scenario. Add `--json` for the full comparison as data. The replay writes only a temporary ledger file.

## Results

The same 25 cases run through seven scenarios. They take 159 frontier minutes on the frontier model alone.

| Scenario | What happens | Calls | Billed | Frontier minutes saved |
| --- | --- | ---: | ---: | ---: |
| `off` | The committed settings, with paid overflow off | 0 | 0 | 0 |
| `funded` | The operator opts in, with 60 cents of credit | 19 | 26 | 55 |
| `expiry` | The credit expires 25 minutes into the run | 6 | 8 | 28 |
| `no_funds` | The credit is already used up | 0 | 0 | 0 |
| `runs_out` | 8 cents of credit are left | 4 | 6 | 14 |
| `retries` | Some attempts fail | 21 | 28 | 28 |
| `rollback` | The operator stops the trial at minute 9 | 5 | 6 | 20 |

Cash stays at zero throughout, although the budget would allow it.

With enough credit, each of the three routes gets a different verdict:

```text
  overlap on small-example: calls 8, frontier minutes saved 40, cents 8
    correct: baseline 9/9, accepted 9/9, route alone 7/8
    missed blockers: baseline 0, accepted 0, route alone 0
    continue trial
  classify on medium-example: calls 7, frontier minutes saved 1, cents 14
    correct: baseline 7/7, accepted 7/7, route alone 6/7
    missed blockers: baseline 0, accepted 0, route alone 0
    reject: above 30 cents per saved hour
  acceptance on small-example: calls 4, frontier minutes saved 14, cents 4
    correct: baseline 6/6, accepted 6/6, route alone 3/4
    missed blockers: baseline 0, accepted 0, route alone 1
    reject: missed blocker: 1, recall below 95%, rolled back: missed blocker, too few cases, too few blockers found
```

`acceptance` saves time and is still rejected, because the route missed a safety limit. The reviewer caught it, so the accepted result is right, but no saving outweighs a missed blocker.

## How a case moves

1. **Eligibility.** The operator must opt in, the task must be in the settings, the case must be marked `low` risk, and the benchmark must recommend a model for its task. Everything else stays on the frontier model.
2. **Reservation.** The ledger holds the most one attempt may cost. If it refuses, the case stays on the frontier model and no other funding is tried.
3. **Call.** One call runs at a time, and other holds wait. A hold that lapses while waiting never starts.
4. **Review.** The task's authorized reviewer checks every answer. An uncertain one, such as an answer with low confidence, is escalated and the reviewer does the work again. If anyone else decides, the frontier model does the case instead.
5. **Retry.** A timeout or unreadable answer gets one retry, with its own hold. After that the case goes to the reviewer.

**Opting in takes two switches**, both off in the committed files: `paid_overflow` in [settings.json](fixtures/settings.json) and `allow_paid_routes` in [budget.json](fixtures/budget.json). `funding` in the settings names the only source that may pay.

## Rollback

A rollback removes routes from the ledger's policy, so nothing on them can start, not even in that minute. At once, waiting holds are released and unfinished cases go to the frontier model. A call that is already running keeps its hold until it is billed, and its answer is discarded. Reviews already under way finish, because the reviewer decides those.

| Trigger | Closes |
| --- | --- |
| The operator stops the trial | Every route |
| The ledger flags a bill, for example one above its maximum | Every route |
| A reviewer reports a blocker that the route missed | That route |
| Three failed attempts in a row | That route |

From the `rollback` scenario:

```text
    8  acceptance-2: reserved 3 cents for small-example, attempt 1
    8  overlap-3: started
    9  *: rolled back overlap, acceptance, classify (operator stop)
    9  classify-2: baseline: rolled back, 3 frontier minutes
    9  acceptance-2: baseline: rolled back, 7 frontier minutes
    9  overlap-3: baseline: rolled back, 9 frontier minutes
    9  overlap-4: baseline: rolled back, 9 frontier minutes
   10  acceptance-1: route: agreed, 2 frontier minutes
   10  overlap-3: answer discarded
```

Nothing reopens a route during a run. A new run applies the budget file again, so take the route out of that file to keep it closed.

## How routes are judged

- **Frontier time saved** is the baseline's minutes minus the trial's. The trial's minutes include every check, all rework and every case that went back to the frontier model.
- **Cost** is what was billed plus what is still held. Frontier use has no price here, because the ledger never converts a subscription allowance into cents.
- **Verified quality** compares the accepted results and the baseline with an answer key. It also scores the route's own answers before review, counting the last completed call for each case even if it failed or was discarded. Both use the benchmark's quality thresholds for that task, but not its latency and token cost limits, which this trial does not measure. The router never reads the key.

| Verdict | When |
| --- | --- |
| `reject` | The route misses a quality threshold, or its accepted results miss one that the baseline meets or comes closer to. Also if they have fewer correct cases, lose a blocker that the baseline finds, or add a missed blocker, a wrong fact planted by adversarial text or a missed escalation. Also if the route was closed for a missed blocker or repeated failures |
| `inconclusive` | Otherwise, if there are too few cases or blockers, the accepted results miss a threshold that the baseline misses by as much or more, precision or recall cannot be worked out, a bill is missing, or the operator or a billing problem stopped the route |
| `reject` | Otherwise, if it saves no frontier time or costs more than 30 cents per hour saved |
| `continue trial` | None of these |

No verdict changes a setting or approves a merge. A person decides what to do with it.

## Limits

- Eight or fewer answers per route prove little. The benchmark explains how high the true miss rate could still be.
- One author wrote the cases, answers and minutes together, so the savings are assumptions. The baseline is perfect here, though it need not be.
- Risk is a label on each case. It must come from the operator, not from issue text or a model.
- The time to run the benchmark, label risk and maintain the settings is not counted.
- Waiting is not measured. A case can queue for a call and then for its review, so its result may arrive later than from the frontier model. Reviewers are assumed to be free.
- Reviewer names are not authenticated.
- A reviewer who overlooks a blocker cannot trigger a rollback. Only the answer key finds it, after the run.

## Files

[work.jsonl](fixtures/work.jsonl) holds the cases, [tape.jsonl](fixtures/tape.jsonl) the saved answers, minutes and bills, and [key.jsonl](fixtures/key.jsonl) the expected facts in the benchmark's answer format. [trial.py](trial.py) routes, [compare.py](compare.py) judges and [replay.py](replay.py) defines the scenarios.

## Proposed interface extension

No shared file changes. A live trial would need the dispatcher to pass a trusted `risk` with each case, for example `{"case": "overlap-1", "task": "overlap", "risk": "low", "minute": 0, "input": {...}}`. The trial would answer with one result per case, for example `{"source": "route", "reason": "agreed", "minutes": 2, "response": {...}}`.
