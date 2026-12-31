# Capacity decisions in shadow mode

Would a shared pressure gate and a quota forecast improve on the scheduler Factory has now? This experiment gives both schedulers the same recorded inputs, compares every decision, then simulates each one separately to estimate throughput and review delay.

**Everything here is simulated from synthetic tapes and invented assumptions.** Nothing starts a worker, calls a provider or changes a queue.

## Run it

With Python 3.9 or newer, from the repository root:

```sh
python3 -m unittest discover -s examples/replay
python3 -m unittest discover -s experiments/capacity_shadow
python3 -m experiments.capacity_shadow.replay
python3 -m experiments.capacity_shadow.replay --scenario burst --trace proposed
```

Expect 4 and 89 passing tests. The third command prints [expected.txt](expected.txt) exactly, in under 10 seconds on eight cores. The last one prints only the proposed scheduler's decisions in its own run. `--json` prints the full report as data. Only the standard library is used. It was tested on Python 3.12.

For a separate comparison of trials and existing evidence, see
[Can a read replace the shared trial?](evidence.md). To continue with
[trials for unanswered questions](residual.md), run
`python3 -m experiments.capacity_shadow.residual`. To compare those
predicted reuse savings against [observed per-read costs](observed.md),
run `python3 -m experiments.capacity_shadow.observed`.

## The two schedulers

| | Existing | Proposed |
| --- | --- | --- |
| Eligibility, path conflicts, fairness | [dispatcher](../../dispatcher/README.md), one plan per repository | The same |
| Allowed routes and fallback | [providers](../../providers/README.md) policy | The same |
| Slots | Three per repository. An issue keeps its slot until its change is accepted, so its review runs there too | Six across both repositories, through the [pressure gate](../../scheduling/pressure/README.md), with one each kept for reviews and recovery |
| Allowance | Last [quota report](../../metrics/usage/README.md), up to 15 minutes old | [Runway](../../scheduling/runway/README.md) reservations against reports up to 5 minutes old, with turns kept for reviews |

"Existing" means the tools already merged in this repository, joined in the simplest way. It is not a recording of a real installation. Both schedulers start reviews and recoveries before new issues.

In the proposed scheduler, a pool that is unknown, or down to its reserve, counts as `quota_unavailable`. One with too few turns counts as `quota_exhausted`. The operator's `fallback_on` list then decides whether another route may be tried. Any other reason is a delay and never causes a fallback.

## Reading the report

**Shadow pass.** The existing scheduler acts. At each simulated minute the proposed one answers the same JSON input and has no way to act. Both cite the SHA-256 digest of the input they read. The [#13 comparison](../shadow/README.md) checks each citation against the recorded input, and flags a duplicate claim or a missed blocker. Each entry gives every refusal, reservation, delay and fallback with its reason. `*` marks a different action and `~` the same wait for another reason. For example:

```text
* 98 grove/forms#1
      existing: refused claude-plan (quota_exhausted, provider refused the start); refused claude-api (metered_not_authorized); fallback to codex-plan (quota_exhausted); starts on codex-plan for 3 turns
      proposed: holds a slot; reserves claude-plan for 3 turns (4 left in 5h, reserve reached idle)
```

Here the proposal is wrong. Its report was four minutes old and missed a burst of outside use. In its own run the provider refuses that start, so it releases the slot and turns and falls back too.

**Separate runs.** Throughput depends on what a scheduler did earlier, so each one also gets its own run of the same tape. Arrivals, outside use, background load and report times are identical. Queues and allowance then diverge.

| Tape | What it tests | Proposed scheduler |
| --- | --- | --- |
| control | Light load | Decides the same as the existing one throughout |
| saturation | Busy host, then a CI backlog | Holds builds back, and keeps slots for reviews |
| reset | Both five-hour windows end at 300, and one pool's next report comes at 304 | Uses that pool only after the new report |
| stale | No host samples for 80 to 89, no reports from one pool for 95 to 119 | Starts nothing once the sample is over 3 minutes old. Leaves the pool once its report is over 5 minutes old |
| burst | Arrivals, outside use and host load together, with two crashed attempts | Stops builds at 82 and restarts them at 116, after four calm minutes. Retries the crashed attempts meanwhile |

## Results

Each row pools 20 seeded variations of a tape, which move arrivals by up to 6 minutes and scale durations by 80% to 120%, rounded down to whole minutes. Review delay runs from the request to the verdict in minutes.

| Tape | Accepted per hour, existing → proposed | Mean lead time | p90 review delay |
| --- | ---: | ---: | ---: |
| control | 3.0 → 3.0 | 27.9 → 27.9 | 6 → 6 |
| saturation | 8.6 → 6.2 | 45.0 → 40.6 | 8 → 6 |
| reset | 3.4 → 3.0 | 45.6 → 52.9 | 42 → 6 |
| stale | 2.5 → 3.0 | 43.1 → 38.9 | 62 → 11 |
| burst | 2.5 → 3.3 | 74.1 → 60.9 | 90 → 7 |

- **When allowance is short, keeping turns for reviews helps most.** The existing scheduler spends them on builds, and finished changes then wait for a reviewer until the window resets.
- **The proposal costs throughput in two tapes.** Under saturation it delivers 28% less per hour, and 36% less if overload slows nothing. In `reset` it never runs the optional `soak` task, because #44 only allows backlog in the last three minutes of a window and no allowance is spare then.
- **Review delay alone flatters the proposal.** It starts fewer issues, so fewer reviews are ever requested. Read it beside lead time, which covers every issue offered.

An audit works out from each recorded input which route the operator permits and which fallbacks may lead to it, without using the selection code. It compares every decision with that, in the shadow passes and in all 420 separate runs, and checks the inputs against the event log. It found no violations:

- **No double claims.** An issue has at most one attempt at a time, and only follow-ups may start on a claimed issue.
- **No unauthorized models.** Every route is one the operator allows for that work, and no review runs on the author's provider. Every fallback cites the cause that the input shows, and the operator lists that cause.
- **No added spend.** No metered route is used, overages are ruled out, and use never exceeds a window's allowance.

These five tapes were written to exercise particular behavior. In `burst`, outside use was reduced during development, because with more of it no allowance was left to show builds restarting. The results do not support a switch. They suggest testing the review reserve first, and tuning the build thresholds before using the gate.

## Assumptions

- Operator settings, limits and loads are in [rules.json](fixtures/rules.json). Two fictional pools allow 20 and 16 turns per five hours. `codex-plan` and `gemini-plan` share one.
- A build or recovery adds 15% host load, a light task or review 5%. Above 100%, every job slows in proportion. The last table in the report removes that slowdown.
- Outside use on a tape is a request. It gets at most the turns that are left.
- An attempt uses its turns when it starts. The provider refuses a start that its allowance cannot cover, without charge or lost time. This favors the existing scheduler, which is refused more often.
- Every review accepts the change, and a review takes a slot but no human time. Crashes happen only where a tape says so. A crashed attempt uses its turns.
- Unfinished issues and reviews count at their age when the tape ends, so long waits are understated. Percentiles use the nearest rank. A single tape has only 4 to 10 reviews.
- `waited` counts one pass per minute for both schedulers.

## Limits

- In a shadow pass the proposal does not live with its own choices, and it cannot learn of a refusal by the provider. Use the separate runs for outcomes.
- The gate and planner are used as merged. A delayed issue can still hold paths that another issue wanted in that minute.
- Both schedulers decide every minute. The proposed one does not wait for the gate's suggested `next_evaluation`, which is recorded with each pressure delay.
- Turns stay on hold until a report shows them. The trace lists a hold that outlasts a report, as `holds 3 turns for orchard/export#1, missing from the report from 94`.
- The audit does not check pressure decisions. The gate's own tests cover those.
- Reservations are held in memory by one process. The host sample can be a few minutes old, so the cap is also checked against the dispatcher's own list of active work.

## Proposed interface extensions

No shared file changes. A live shadow pass would need the dispatcher to record, once per pass, the input built by `World.record()` in [world.py](world.py): both queues, active attempts, the latest host sample and quota reports with their observation times, and `unreported`, which lists every attempt started since its pool was last reported. An attempt stays on that list even if it has ended. For example, this entry

```json
{"key": "orchard/search#1", "repo": "orchard", "route": "claude-plan", "turns": 2}
```

should make a consumer hold two turns of the `claude-plan` pool before it considers new work. The next report includes those turns, so the entry then goes away.
