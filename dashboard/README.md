# Dashboard prototype

This turns a file of factory events into a static page that shows where work is waiting and what needs a decision. It runs offline with Python 3.9 or newer and nothing to install. Every bundled issue, time and event is invented.

From the repository root, run

```sh
python3 dashboard/build.py
python3 -m unittest discover -s dashboard
```

The first command writes five linked pages to `dashboard/.local/`, which git ignores. Open `index.html` there in a browser.

| Page | What it demonstrates |
| --- | --- |
| Mixed work | An adjudication, two deferred tasks, two active attempts and a completed issue |
| Empty | No events, so the state of the expected issues is unknown |
| Stale | Events that stopped 83 minutes before the page was built |
| Partial | Missing events, an unknown kind and a line that is cut off |
| Duplicate | Repeated events, an out-of-order event and an id used twice with different content |

To see your own local file, give it to the builder. This one uses the starter replay and writes `view.html`.

```sh
python3 dashboard/build.py --events examples/replay/events.jsonl --as-of 20 --expected A B C
```

`--limit` sets how many reviews lead to adjudication (5 by default). `--stale-after` sets how many quiet minutes are acceptable (15 by default). The page contains the issue names and deferral reasons from its input, so do not publish a page built from real data.

## Reading a page

Open an issue to see its evidence, with an explanation for anything missing or delayed, and its events in minute order.

- **Each issue is counted once.** A pending adjudication takes precedence over a deferral, which its drill-down still shows.
- **Data age** is the time from the newest event to the as-of minute. The page never reads the clock. Without an as-of minute, age and delays are unknown.
- **Coverage** is how many expected issues have at least one usable event. Without a list of expected issues it is unknown.
- **Missing** evidence should already exist, such as the start of an issue that has landed. **Delayed** evidence is the next step for an active issue that has been quiet for longer than the threshold. Neither proves that a worker failed.
- **Completed** means a landing event was observed. The events do not record whether acceptance criteria were verified.

The starter replay stops at an event it cannot place. The dashboard continues and reports the problem.

| Input | What the dashboard does |
| --- | --- |
| The same event again | Counts it once and lists the repeated lines |
| The same id with different content | Keeps the first usable event, sets the other aside and marks both issues |
| An event earlier than one above it | Places it by minute and marks it as out of order |
| An unreadable line, an unknown kind, or an id or issue name with extra spaces | Sets it aside and lists its line number |
| An event after landing | Shows it but does not reopen the issue |

## Keyboard

The pages have no scripts. Tab and Shift+Tab move through links and issues, and Enter or Space opens an issue. The first Tab stop skips to the content. Each count links to its section. A content policy in each page blocks scripts and all external files.

## Proposed interface extensions

These are local to this directory. The [shared event format](../docs/architecture.md#shared-starting-point) is unchanged.

**A `deferred` event.** The starter format has no way to say that a task is held back. The dashboard accepts one more kind with an optional `reason`. It can come before or after a start, and the next `started` event ends it. For example, with `--as-of 9`,

```json
{"id":"x1","minute":4,"issue":"X","kind":"deferred","reason":"Waits for Y"}
```

puts issue X under deferred tasks with a wait of 5 minutes and the reason "Waits for Y".

**Snapshot details.** Age and coverage need an as-of minute and a list of expected issues, which events alone cannot supply. They are command options here, and [scenarios.json](fixtures/scenarios.json) holds them for the examples. With `--as-of 9 --expected X Y`, the event above gives a data age of 5 minutes and coverage of 1 of 2.

Two gaps remain. The format cannot record an adjudicator's decision, so an issue stays pending until it lands. It also cannot tell attempts apart, so a restarted issue has one history.
