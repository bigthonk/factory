# Stage timeline

This tool shows where each issue spends its time between claim and acceptance, and which waits held up delivery. It reads a finished event log and an optional file of timed spans. It runs offline, uses only the Python standard library (3.9 or newer) and takes no external actions. All fixture data is fictional.

From the repository root, run

```sh
python3 -m unittest discover -s examples/replay
python3 -m unittest discover -s metrics/timeline
python3 -m metrics.timeline.timeline
python3 -m metrics.timeline.timeline --format json
python3 -m metrics.timeline.timeline metrics/scorecard/fixtures/events.jsonl
```

Expect 4 and 24 tests, both `OK`. The third command prints the published [report](fixtures/timeline.md) for the fixture [events](fixtures/events.jsonl) and [spans](fixtures/spans.jsonl). The last one has no spans, so it can time only reviews and shows how much is unknown. For your own data, pass an event file and `--spans`.

## Inputs

**Events** use the [scorecard's format](../scorecard/README.md#proposed-event-extension), which includes the starter replay. The scorecard code reads them, so both tools agree on when an issue was accepted. [Versioned v1 events](../../contracts/events/README.md) are not read, because v1 has no acceptance event.

**Spans** are a local proposal. No shared file changes. Each line of the file is one of these.

```json
{"kind":"span","id":"q1","issue":"A","stage":"ci_queue","attempt":"A-1","clock":"ci","start_ms":180000,"end_ms":240000}
{"kind":"clock","clock":"ci","offset_ms":120000}
```

- `attempt`, `clock`, `start_ms` and `end_ms` are optional. Leave out a time that is unknown. Never guess it or send null.
- Times are integer milliseconds from the start of the run. Event minutes are multiplied by 60000.
- A `clock` line says how far that clock is ahead of the event clock. Here the span ran from minute 1 to minute 2. A span with no `clock` is already on the event clock.
- An exact repeat is ignored. A reused ID with different content, an unknown field or an unknown stage stops the run with an error.

| Stage | Type | Record a span for |
| --- | --- | --- |
| `quota_wait` | wait | Time held back by a provider limit |
| `inference` | work | A model call or an unbroken run of them |
| `local_build` | work | A build or test run in the worker's workspace |
| `ci_queue` | wait | One CI job waiting for a runner |
| `ci_execution` | work | One CI job running |
| `review` | wait | Extra detail only. Events already time each review from `review_requested` to `review` |
| `merge` | wait | From ready to merge until landed |
| `human_intervention` | wait | From asking a person until they answer |

A review counts as a wait even while the reviewer is reading, because the issue cannot move on until it ends.

## How time is counted

The clock starts at the issue's first `started` event and runs across every retry until acceptance. Time before that is the scorecard's queue time. An issue that is not accepted is `open`, even if it has landed. Its clock runs to `--as-of`, or to the last event. If an issue was reopened, only an acceptance after that counts.

**Elapsed** time of a stage is the wall time with at least one of its spans running. Parallel jobs count once. Stages can overlap each other, so do not add them.

**The critical path** is a chain with no overlaps. It starts at acceptance and walks back. Each step was held up by the span that ended nearest before it, and the walk goes on from that span's start. A span still running when the next step began did not hold that step up. The path splits the whole elapsed time into four parts that can be added.

| Part | Meaning |
| --- | --- |
| Critical waits, critical work | Spans on the path |
| Ambiguous | A span was running, but nothing shows that it held up a later step |
| Unrecorded | No usable span |

**Wait share** is critical waits divided by elapsed time. It is a lower bound when some time is ambiguous or unrecorded. **Coverage** is the share of elapsed time with any usable span. Summary shares divide total minutes by total minutes, so long issues weigh more.

**p50 and p90** use the nearest rank, so each is a value that occurred. They cover accepted issues where the stage was observed. With few issues, p90 is simply the largest.

| Stage status | Meaning |
| --- | --- |
| observed | Every span seen for the stage is usable |
| open | A span is still running in an open issue |
| missing | A span is unusable, or events show that the stage happened with no usable span. Any time shown is a minimum (`>=`), and `?` means none is known |
| not recorded | Nothing suggests that it happened. This is not a zero |

Events imply `inference` once an attempt starts, both CI stages after a check, `merge` after a landing and `human_intervention` after an `intervention`. They cannot reveal a missing quota wait or local build. One usable span is enough to satisfy an event, so a second lost job goes unnoticed.

## Gaps and clocks

| Left out as | When |
| --- | --- |
| missing start, missing end | The time is absent. In an open issue, a span with no end is still running unless it names an attempt that has stopped |
| unaligned | Its clock has no `clock` line, so its position is unknown |
| reversed | It ends before it starts |
| outside | It lies wholly before the claim or after the close, even if it touches that moment |
| claim missing, not claimed, no events | The issue has no known start, or does not appear in the log |

On the path, a span may end up to one minute after the next step began, which allows for small clock errors and events rounded to minutes. Change this with `--tolerance-ms`. A larger skew that nobody measured is caught only if it makes a span reversed or outside.

## Fixture worked by hand

| Issue | Story | Elapsed | Critical waits | Critical work | Unrecorded |
| --- | --- | --- | --- | --- | --- |
| slow | Its review takes 49 minutes | 85-0 = 85 | 1+49+4 = 54 | 20+4+6 = 30 | 1 |
| fast | Six minutes of work, then a review that is answered only after slow's | 95-30 = 65 | 1+55+2 = 58 | 3+1+2 = 6 | 1 |
| parallel | Two CI jobs and a review overlap, on a CI clock 2 minutes ahead | 46-10 = 36 | 4+2 = 6 | 12+18 = 30 | 0 |
| restart | A worker is lost, then quota runs out before the retry | 72-5 = 67 | 25+8+1+6+1 = 41 | 12+3 = 15 | 10+1 = 11 |
| unclear | Missing, reversed and unaligned spans | 80-50 = 30 | 13 | 8 | 4+5 = 9 |
| waiting | Still in review at minute 95 | 95-60 = 35 so far | 27 so far | 6 | 2 |

- Over the five accepted issues, waits are 54+58+6+41+13 = 172 of 85+65+36+67+30 = 283 minutes, or 60.8%. Coverage is (283-22)/283 = 92.2%.
- Reviews took 49, 55, 17, 6 and 13 minutes, so p50 is 17 and p90 is 55. They account for 123 critical minutes, the largest wait.
- The review of parallel took 17 minutes and delayed nothing, because the longer CI job finished after it.

## Limits

- The path is inferred from times. It does not know which jobs a merge required, so an optional job that happens to end last looks critical. Leave such jobs out.
- One long span that covers a whole worker session hides the builds inside it. Record separate calls.
- Shortening a critical wait helps only until another chain becomes the longest.
