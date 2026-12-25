# Shadow comparison

Before a new dispatcher takes over from an existing one, let both decide from the same queue snapshot and compare what they would have done. The existing dispatcher keeps running the queue. The proposed one only records its decisions.

`compare.py` reads one snapshot and two recorded decision streams and prints a report. It has no code to assign work, merge or deploy, and it uses only the Python standard library. All the data here is synthetic.

## Run it

From the repository root:

```sh
python3 experiments/shadow/compare.py
python3 experiments/shadow/compare.py --proposed experiments/shadow/proposed-control.jsonl
python3 -m unittest discover -s experiments/shadow
```

The code is written for Python 3.9 or newer and has been tested on 3.12.

The first command compares streams that differ on purpose and prints [expected-divergent.json](expected-divergent.json). The second is the control: both streams make the same decisions, and it prints [expected-control.json](expected-control.json).

Use `--snapshot`, `--existing` and `--proposed` to compare your own files, and `--tolerance 2` to ignore timing differences of up to two minutes.

| Exit code | Meaning |
| --- | --- |
| 0 | Every issue matches and nothing is flagged |
| 1 | There is a difference, a flag or an issue neither stream decided |
| 2 | The inputs cannot be compared, so there is no report |

## Reading the report

**Differences** compare the two streams with each other. One issue can have several.

| Category | The streams disagree about | Example |
| --- | --- | --- |
| eligibility | whether to assign the issue, or why to defer it | B, C, J |
| ownership | which worker gets it | D |
| policy | which review policy applies | E |
| budget | the estimated budget | F |
| timing | the minute of the decision | G |

When one stream assigns an issue and the other defers it, the category is eligibility whatever the reason for deferring. The reason is shown, as in `defer: budget`. If only one stream decided, the other shows `no decision`.

**Flags** check each stream against the snapshot, so they also catch a mistake that both dispatchers make.

| Flag | Raised when | Example |
| --- | --- | --- |
| duplicate claim | a stream assigns an issue that already has a claim in the snapshot, or assigns it twice | C, I |
| missed blocker | a stream assigns an issue that has an open blocker in the snapshot | B |
| absent evidence | a decision cites nothing, or cites a record the snapshot does not list for that issue | H |

`matching` lists issues where the streams agree. An agreed decision can still be wrong, so H and I appear there and under `flags`. `undecided` lists issues that neither stream decided.

If both dispatchers assign the same issue, that is not a duplicate claim, because only the existing one acts. It would become one if both were active, which is why [the migration guide](MIGRATION.md) allows a single active dispatcher.

## Input

The snapshot is one JSON object with an `id`, the `minute` it was taken and a list of `tasks`. Each task has an `issue`, its open blockers in `blocked_by`, its active `claims` by worker and the `evidence` records available for it.

A stream is a JSON Lines file with one decision per line, ordered by minute. Every decision has an `id`, `snapshot`, `minute`, `issue`, `kind` and `evidence`. The other fields depend on `kind`:

- `assign` adds `worker`, `policy` and an integer `budget`. Use the same budget unit in both streams.
- `defer` adds a `reason`. Use the same short words in both streams, because the text is compared exactly.

Take a new snapshot for each dispatcher pass. A repeated line with the same ID and content is ignored. A second assignment of an issue is flagged, and the first is the one compared. Any other second decision on an issue is an error, as are blank lines, repeated or unknown fields, decisions from another snapshot and issues the snapshot does not contain.

## Limits

- The snapshot is taken as true. A blocker or claim missing from it cannot be flagged.
- Evidence is checked for presence. Whether a record supports the decision needs a person.
- A deferral's reason is compared between streams but not checked against the snapshot.
- Worker capacity and total spend are not checked.
- A clean report describes one snapshot. It does not authorize a switch.

## Proposed interface extensions

These formats are local to this directory. They follow the starter replay in using a unique `id`, a string `issue` and an integer `minute`. If a shared event format is agreed, this experiment would propose adding:

1. A `snapshot` field on every dispatch decision, naming the queue state it was made from.
2. `assign` and `defer` kinds, so that a decision to wait is recorded too.
3. An `evidence` list of record IDs on every decision.

Sample input is in [existing.jsonl](existing.jsonl) and [snapshot.json](snapshot.json), with the expected output linked above.
