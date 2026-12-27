# Memory reuse, missed handoffs and cost

Does shared memory help the next worker, or does it only collect notes? This report joins a [scorecard](../scorecard/README.md) event log with a sidecar of memory events. It follows each piece of evidence from being available to being verified in someone else's work, and sets issues worked with memory beside similar issues worked without it.

All fixture data is **synthetic**. The tool runs offline, uses only the Python standard library (3.9 or newer) and takes no external actions. It does not read, run or depend on Exograph or its continuity benchmark.

## Run it

From the repository root:

```sh
python3 -m metrics.memory.report
python3 -m metrics.memory.report --format json
python3 -m unittest discover -s metrics/memory
python3 -m unittest discover -s examples/replay
```

The first two commands print the published [Markdown](fixtures/report.md) and [JSON](fixtures/report.json), byte for byte. Both test suites should print `OK`. Use `--events` and `--memory` to read other files, and `--as-of` to set the last observed minute. Invalid input exits with status 2 and prints no report.

For a separate comparison of title-only and path-aware briefing selection, run
`python3 -m metrics.memory.selection --fixture`. The [selection audit](selection.md)
measures which eligible references each rule would include before a handoff.

## Stages

| Stage | A piece of evidence counts when |
| --- | --- |
| Available | It was visible to the attempt and relevant to it, whether or not a lookup found it. |
| Retrieved | A lookup returned it. |
| Read | The worker opened it. |
| Cited | The worker named it as a source. |
| Verified | An independent checker confirmed that the work used it. |

- **Unit.** Evidence counts once per issue, however many retries, lookups or records carry it.
- **Between workers.** Evidence comes from another worker if someone else had written it before this attempt first met it, and this worker had not. It is the worker's own if they had written it. With no earlier write in the log the author is unknown. Only the first group counts as reuse.
- **Independence.** A check by the attempt's own worker, or by anyone who had already written evidence it lists, is set aside and counted.
- **Coverage.** An issue is observed at a stage only if every one of its memory-on attempts recorded that stage and no attempt lacks an assignment, since that one may have had memory too. Totals use observed issues, with the count printed beside them. An empty list is an observed zero. No record is missing.
- **Kept from previous** compares two stages over issues observed at both. **Skipped previous** counts evidence that reached a stage without the one before, such as a citation of something never read.

A **missed handoff** is evidence from another worker that was available and never read. The reason is that it was retrieved and not read, not retrieved, or not retrieved on an issue with a degraded lookup.

## Other measures

| Measure | Definition |
| --- | --- |
| Degraded attempt | At least one lookup ended `degraded`, `timeout`, `denied` or `unavailable`. The denominator is memory-on attempts with a recorded lookup. |
| Latency and tokens returned | Added up over lookups. A null is missing. Retried lookups each count, because each one cost something. |
| Repeat failure | An attempt recorded a failure that another attempt, on any issue, had recorded earlier. Each failure counts once per attempt. Lost records make this a lower bound. |
| Rework | First check, retries and reopened issues, as the scorecard defines them. |
| Tokens and actual USD | Totals per issue over all its attempts. An issue is open while an attempt runs. It is missing if any attempt lacks a figure, or has neither a start nor a stop to show whether it finished. Tokens returned by lookups are normally part of an attempt's tokens, so do not add them. |

Records written are reported as volume only. Writing more changes no other figure, and there is no figure per worker. Do not use this report to rank or promote workers.

## Memory on and off

The unit is the issue, so a retry adds cost and rework and never another result. Issues are compared only when task, size, risk and model all match and both sides have at least one. An attempt with a degraded lookup stays on the memory-on side. Dropping it would hide the cost of outages.

Left out, with their labels: issues that have not started, have an attempt with no recorded assignment, mix both arms or several models, or have no counterpart.

These confounders are shown for each comparison: how many workers each side had, how many worked on both, when attempts started, and how much is still running. The report cannot rule out the following.

- Issues may have been given memory because useful evidence already existed.
- Later issues benefit from earlier fixes. In the fixture every memory-on issue starts later.
- Workers differ in skill, and one who saw the evidence on another issue may remember it with memory off.
- Small groups swing widely. No interval, winner or saving is claimed.

## Sidecar format

This is a local proposal, and no shared file changes. It keeps the scorecard's `id`, `issue`, `minute` and `kind` fields, its clock and its rules for names, order and repeated events. Every record also names an `attempt` from the event log. All fields are required.

| Kind | Extra fields |
| --- | --- |
| `assigned` | `worker`, `memory` (`on` or `off`), `model`, `task`, `size`, `risk`. Comes first for each attempt. |
| `wrote` | `record`, `evidence` (one name). Records that hold the same finding share an evidence name. |
| `available`, `read`, `cited` | `evidence`, a list |
| `lookup` | `status`, `evidence` (a list), `ms` and `tokens` (either may be null) |
| `verified` | `evidence` (a list), `by` |
| `failures` | `failures`, a list of names for kinds of failure |
| `usage` | `tokens`, the final count for the attempt. Send it once. |

```json
{"id":"m14","minute":22,"issue":"A","attempt":"A-1","kind":"available","evidence":["ev-parser","ev-order"]}
{"id":"m15","minute":22,"issue":"A","attempt":"A-1","kind":"lookup","status":"ok","evidence":["ev-parser","ev-order"],"ms":120,"tokens":300}
```

- `task` is `fix`, `feature`, `refactor`, `test`, `docs` or `other`. `size` is `small`, `medium` or `large`. `risk` is `low`, `medium` or `high`.
- `status` is one of the [preflight](../../integrations/exograph/preflight/README.md) statuses, apart from `disabled`, which here is `memory: off`. `ok` and `stale` need evidence, `degraded` may have some and the rest have none.
- An attempt with memory off may record `wrote`, `failures` and `usage`. Any other memory event on it is an error.
- An event log that leaves out attempt names, like the starter replay, still gives a report. Its attempts cannot be joined, so they count as not recorded.

The sidecar trusts whoever decides what was available, which records share evidence and which failures are alike. Decide those before looking at outcomes, and have someone other than the worker do it.

## Privacy

The report contains counts, fixed words and labels such as `issue-3`, `evidence-2` and `model-1`. Labels number names in order of first mention, so someone holding the inputs can trace them and nobody else can. No worker, record, checker or failure is labelled. Unknown fields are refused, so a prompt or note text has nowhere to go. Sidecar errors give a line and a rule. An event log that breaks a scorecard rule is refused without details, so run the scorecard on it to see why. No error repeats a value or a file path from the inputs. The inputs do hold the original names, so keep real ones out of this repository.

## Fixture worked by hand

The window ends at minute 52. `P` and `O` are the parser and order evidence, and `X` has no recorded author. Labels in the report run in the order C, D, A, B, E, G, F, H.

| Issue | Memory | Story |
| --- | --- | --- |
| C | off | Hits the parser failure and writes P |
| D | off | Repeats the parser failure, retries, hits the order failure, then writes O and a second record of P |
| A | on | Reads P and O and cites P, which a checker confirms. One event is delivered twice. |
| B | on | The author of P times out and repeats the order failure. A second worker then retrieves both, reads only P and uses it. |
| E | off, then on | A degraded lookup returns X. Its citation is lost and the worker checks their own work. |
| F | on | Lookup unavailable, still running, and no memory-off issue is like it |
| G | not recorded | Ran with no sidecar |
| H | not applicable | Still queued |

| Figure | Working |
| --- | --- |
| Available | A 2, B 2, F 2 from another worker, plus X with no known author = 7 |
| Retrieved, read | A 2 + B 2 + E 1 = 5, then A 2 + B 1 + E 1 = 4 |
| Cited, verified | A 1 + B 1 = 2 for each. E and F are missing at both stages, so 2 of 4 issues are observed. |
| Missed | 6 available from another worker - 3 read = 3. B never read O, and F read neither. |
| Lookups | 120 + 2000 + 100 + 400 = 2620 ms over 4 of 5, median (120 + 400) / 2 = 260 |
| Repeat failures | B repeats the order failure with memory on. D repeats the parser failure with memory off. |
| Median active minutes | On: A 8 and B 7 + 9 = 16, so 12. Off: C 9 and D 10 + 6 = 16, so 12.5. |
| Median tokens | On: A 800 and B 600 + 500 = 1100, so 950. Off: C 900 and D 1000 + 700 = 1700, so 1300. |
| Median actual USD | On: A 0.08, with B missing the cost of its first attempt. Off: C 0.09 and D 0.17, so 0.13. |
