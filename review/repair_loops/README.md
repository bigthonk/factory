# Notice a repair loop before paying for another attempt

A failing check can go back and forth between a builder and a checker while the patch stays nearly the same. This reads the [review router's](../README.md) events and points out attempts that repeated a failure, with the evidence. It only gives advice. It cannot cancel work, skip a check or approve anything.

## Run it

From the repository root, with Python 3.9 or newer and no accounts or network:

```sh
python3 -m review.repair_loops --brief
python3 -m review.repair_loops.evaluate
python3 -m unittest discover -s review/repair_loops
```

The first command reads a [fictional sample](fixtures/events.jsonl). Part of its output is

```text
assertion: independent review; attempt 4 (assertion-4)
  unit/test_table.Wide.test_long_cell [4b40bfb403bc] in assertion-1 (e09), assertion-2 (e11), assertion-3 (e13), assertion-4 (e15)
two-errors: continue; attempt 2 (two-errors-2)
new-base: continue; attempt 2 (new-base-2)
```

Drop `--brief` for JSON with every warning, attempt and gap. Pass a file path to read your own events.

| Recommendation | Meaning |
| --- | --- |
| `targeted repro` | A check failure survived a near-identical attempt. Reproduce that one failure alone and state a new hypothesis first |
| `independent review` | It happened again after a warning, or the thing that repeats is a review finding |
| `cannot tell` | Something that could hide a repeat was not recorded, or an open finding was not checked again. `missing` and `undecided` say what. This is not a sign that the attempts differ |
| `continue` | No failure of the current revision repeats often enough for a warning |
| `none` | The change has landed |

## What counts as a repeat

An attempt is one submitted revision with its results. A rerun of the same revision is not another attempt. Two attempts repeat a failure when all of these hold.

- **Same failure.** Check, test and error text agree. Before comparing, only values that change on every run are removed: colors, timestamps at the start of a line, UUIDs, object addresses, generated names in the system's temporary directory, source line numbers, elapsed times and line endings. Other numbers and spaces stay, so `1 != 2` and `1 != 3` are two failures. A failure recorded without its test name may match one that has it, so that comparison gives `cannot tell`. If only a rerun of the same revision lost the name, it counts as the same failure. A finding is the same if its ID is the same. An accepted decision to uphold it counts as another report.
- **Same base.**
- **Near-identical patch.** Both touch the same paths, at most 3 changed lines differ and at least 80% of the tokens agree. Without the line limit, every small repair of a large patch would look like a repeat. Without the share, every rewrite of a one-line patch would.

The current attempt is compared with all attempts since the last progress, so going back to an earlier patch is found too. `--repeats 3` waits for a third near-identical failure.

**Only a complete result shows that a failure is absent.** If either of two near-identical attempts has no complete result, a failure seen in just one of them gives `cannot tell`. The same goes for the attempt after an outage that nobody reran.

**Progress starts a new history.** Failing checks now pass, the base changes, an unresolved finding is confirmed as fixed, or a complete result lacks an earlier failure and shows no new one. `restart` names the reason. The result must be better than every attempt in the current history, so undoing a step back is not progress. A full pass always ends the history of check failures. If nothing was known to fail before it, findings keep their history.

**Progress after a gap.** An attempt with an unknown base, an incomplete result or an unchecked finding may have come before or after the progress that a later attempt shows. A repeat of such an attempt gives `cannot tell`.

**Set aside.** A failure marked as infrastructure is never a repeat and never progress. Neither is one that is absent from another complete result for the same revision. Both stay visible under `set_aside`.

`potentially_avoidable` lists attempts that repeated a failure although the events recorded before they began already gave a warning about it. A result that arrives later never counts as an earlier warning. `warned_before` names the attempts with those warnings. Whether the advice would have helped is unknown.

## Use it in the existing workflow

Add these optional fields to the events you already give the router. The router ignores them, so one file serves both. They are a local proposal and change nothing shared.

| Event | Field | Content |
| --- | --- | --- |
| `started`, `revised` | `base` | Commit the patch applies to |
| | `patch` | Output of the `git diff` below. Keep its final newline, because a patch without one may have been cut off. An empty string means no changes |
| `failed` | `failures` | List of `check`, `test`, `error` and `cause`. Only `check` is required. The only `cause` is `infrastructure` |
| | `complete` | `true` if every check ran to its end and every failure is listed |
| `passed` | `complete` | `true` or left out. A pass covers every check |

**Never record a partial pass as `passed`.** The router ignores `complete` and would take it for a full pass, even after a failure. If only some checks ran and none failed, record no result until the rest have run. If an earlier failure of the same revision was not rerun, it stands. This tool stops with an error when a `passed` event has any other value in `complete`, including null.

```sh
base=$(git merge-base origin/main HEAD)
git diff --no-ext-diff --no-textconv --no-color --no-renames --src-prefix=a/ --dst-prefix=b/ "$base" HEAD
```

1. When a builder submits a revision, record it with its base and patch. A replacement worker's first revision is a `revised` event as well.
2. When the checks finish, let the checker record the result. For example `{"id":"x","minute":9,"issue":"A","kind":"failed","revision":"r2","complete":true,"failures":[{"check":"unit","test":"test_a.One","error":"AssertionError: 1 != 2"}]}`.
3. Before starting the next attempt, run this and `review/route.py` on the file. If the router says `adjudicate`, that comes first. An independent review recommended here counts toward the router's limit.
4. Give the warning to whoever starts the next attempt. They decide.

Pass the router's `--limit` here as well if you changed it, because it decides who may close a finding. Missing and null values are unknown, except for `complete` on `passed`. Malformed values stop with status 2. A warning does not change the exit status.

**Access.** It reads one file and writes to stdout. The patch, names of people, claims and review evidence stay out of the report, but paths, check and test names and error texts are in the JSON. Treat it like the check log. `--brief` leaves out error texts and paths. Only the checker should write `failures`, `complete` and `cause`, because a builder could use them to hide a loop. Keep real events outside the repository.

## Measured on the sample

The [labels](fixtures/labels.json) say which attempts really repeated a failure without a new idea, and why. `evaluate` prints

```text
15 synthetic issues, 34 attempts, 8 labelled repeats
--repeats 2
  correct: 5 (assertion-2, assertion-3, assertion-4, bounce-3, same-finding-2)
  false alarms: 2 (hidden-outage-2, small-idea-2)
  missed: 1 (random-value-2)
  undecided: 2 (no-patch-2, no-details-2)
  undecided without a label: 2 (infra-first-1, infra-first-2)
  potentially avoidable: 2 (assertion-3, assertion-4)
--repeats 3
  correct: 2 (assertion-3, assertion-4)
  false alarms: 0 (-)
  missed: 5 (assertion-2, bounce-3, same-finding-2, no-patch-2, random-value-2)
  undecided: 1 (no-details-2)
  undecided without a label: 1 (infra-first-1)
  potentially avoidable: 1 (assertion-4)
```

The same author wrote the cases, the labels and the rules, and some cases are there to show mistakes. These counts are not rates to expect on real work, and the thresholds are guesses until someone measures them there.

- **hidden-outage** The checker did not mark an outage as infrastructure, so the patch gets the blame.
- **small-idea** One changed symbol was a real new hypothesis.
- **infra-first** The second attempt began without a rerun after an outage. It carries no label because the first failure was never seen, and the tool says it cannot tell.
- **random-value** The error has a random name in a form that is not recognized, so each failure looks new.

## Limits

- It compares text, not intent. Reformatting, an extra file or more than 3 different lines makes a repeat look new. A small edit in a large patch can be a new idea and still draw a warning.
- The same failure with a different patch each time gives no warning.
- An error whose values or spacing change with each attempt looks like a different failure, even if the cause is the same.
- If one failure hides others, as in a runner that stops early, recording the result as `complete` can look like progress.
- Two errors that differ only in a removed value, such as a source line number, count as the same failure.
- A warning rests on the failures that were recorded. If one of them repeats, progress on unrecorded ones does not cancel it.
- Two changes that swap failures, one fixed and one new, do not count as progress.
- Trailing whitespace in patches is ignored. Binary changes, and patches too large to align, give `cannot tell`.
- Finding IDs must be reused for the same problem, as the router requires.
- A patch that was cut off is rejected if the cut is inside a file's header, a hunk or a line. A cut between two hunks or files does not show.
- It trusts the recorded base, patch and results. It never runs a check or reads a checkout.
