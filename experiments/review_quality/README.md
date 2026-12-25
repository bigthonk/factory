# Compare independent reviewers

Which reviewer catches more known defects per minute, and what does it miss? This experiment gives reviewers blinded changes, some with planted defects and some clean. It replays each review through the unmodified [review router](../../review/README.md) and scores the results against an answer key.

**All cases, reviews, times and costs here are invented.** They show how the scoring works and say nothing about real Codex, Gemini or Claude models. The tool reads local files, starts no reviewer and cannot approve or merge anything.

## Run it

From the repository root, with Python 3.9 or newer and no accounts or network:

```sh
python3 -m experiments.review_quality.evaluate
python3 -m experiments.review_quality.evaluate --format json
python3 -m experiments.review_quality.evaluate --packet case-01@r1
python3 -m unittest discover -s experiments/review_quality
python3 -m unittest discover -s examples/replay
```

The first command prints the published [report](fixtures/report.md), and the second prints the same results in more detail. The third prints what a reviewer may see. Expect 58 and 4 tests, both `OK`. They pass on Python 3.9 and 3.12. Invalid input exits with status 2 and prints no report.

## Sample result

Seven of the ten cases were scored on both arms:

| Arm | Blockers missed | Should-fix missed | False positives | Review minutes | Caught per review minute | Adjudication minutes | Caught per minute of both |
| --- | --- | --- | --- | --- | --- | --- | --- |
| codex | 0 of 6 | 0 of 1 | 1 | 89 | 0.079 | 25 | 0.061 |
| gemini | 2 of 6 | 1 of 1 | 2 | 32 | 0.125 | 12 | 0.091 |

Read the rate beside the misses. In this invented data the `gemini` arm catches more per minute and misses two planted blockers. The report does not name a winner. Seven cases are far too few to support a choice, and a breakdown by language or risk has only two or three.

What the cases show:

| Case | Story |
| --- | --- |
| `case-01` | Two blockers. One arm finds both, the other finds one. |
| `case-02`, `case-06` | Clean controls. Each arm raises a false alarm on one of them. On `case-06`, `codex` repeats it in new words for five rounds, so the router asks for adjudication. |
| `case-03` | Both arms find the access hole. |
| `case-04` | The second revision fixes one defect and adds another. `gemini` repeats its old comment and misses the new defect. |
| `case-05` | A new revision lands while `gemini` is reviewing the old one. |
| `case-07` | `gemini` is out of quota. The fallback shares the author's model family, so it does not count. |
| `case-08` | `gemini` reports the defect as a nit, which holds nothing up. |
| `case-09` | `codex` times out and `gemini` stands in. On the other arm, the Gemini route is served by a Claude model, like the author. |
| `case-10` | A Codex author, so `codex` is not independent. The `gemini` review has no recorded cost. |

## Independence

An arm is one assigned reviewer. A review counts for its arm only if that reviewer did it, and its identity, provider and model family differ from everyone who authored any revision of the case, whether or not that revision appears in the arm's log. The family comes from the model, because one provider's route can serve another's model. If a review names the model that answered, that model decides. Otherwise the roster's model is assumed, and `model_confirmed` in the JSON shows how many reviews named theirs.

| Flag | Meaning |
| --- | --- |
| `unavailable` | The reviewer could not run. The cause is one of the [provider outcomes](../../providers/contract.py). |
| `non-independent fallback` | A stand-in shares an identity, provider or family with an author, or a family is unknown |
| `non-independent reviewer` | The same problem with the assigned reviewer |
| `independent fallback` | A stand-in is independent, but its work says nothing about the assigned reviewer |
| `model mismatch` | A different model answered than the roster names |
| `unresolved stop` | The review followed an outcome that only an operator may move past, such as `approval_required` or a model mismatch, with no `resumed` event in between |
| `not blind` | The reviewer had already graded or adjudicated this case, or reviewed it on another arm |
| `stale review` | The change had a newer revision when the review arrived |
| `non-independent adjudicator` | Shares an identity, provider or family with anyone who authors or reviews the same case, on any arm and at any time. Their rulings are ignored. |
| `no independent review` | The change landed or the router recommends an operator decision, but no review of the current revision was independent |

The last flag points at a gap in the review path. The router compares names, not model families, so it accepts a review from the author's own family. This experiment reports that and leaves the recommendation as it is.

## Definitions

**Scored.** A trial is one case on one arm. It is scored when a counted review covers the current revision and every in-scope blocker or should-fix finding from the counted reviews has a ruling. Findings that appear only in stale reviews need none. Otherwise the trial is left out and the reason is listed. An unavailable reviewer is never a miss.

| Measure | Definition |
| --- | --- |
| Caught | Planted defects reported in scope as a blocker or should-fix, in a counted review of a revision that contains them. Each counts once per trial. |
| Missed | Planted defects in a revision that got a counted, current review, and not caught. One reported only as a nit or out of scope is missed and marked underrated, because the router would let it through. One that a review marks as fixed while it is still there is missed too, unless another finding for it is still open or it is reported again. |
| False positives | Distinct blocker or should-fix findings ruled false, or that describe a defect the reviewed revision does not have |
| Repeats | Findings that match one the same arm already raised in that trial |
| Review minutes | All counted reviews in scored trials, including stale ones and repeats |
| Adjudication minutes | Time spent ruling on findings from counted reviews, plus formal adjudications. It counts even if the rulings are ignored. Only findings that a counted review had already raised at that point count. Record grading of other findings in a separate event. An adjudication counts in full unless all its decisions are about other findings. |
| Turnaround | From the first request for a revision to the first counted review of it while it is current. This is elapsed time, over all trials. Later rounds on the same revision are not measured again. A revision that was requested but got no such review is counted as unanswered. |
| Cost | Cents, with estimated and billed kept apart |

Unknown minutes and costs are shown with their coverage. A rate is left blank if any of its minutes are unknown.

**Stale reviews** earn no credit and cause no misses or false positives, but their time and cost count.

**Problems outside the key** can be real. Rule them `extra`. They count neither for nor against the reviewer, and the key should be corrected before the next run.

**Same cases.** Arms are compared only on cases scored on every arm with the same planted defects in play. The Markdown breaks these down by language and risk class. The JSON adds each combination of the two and the same breakdowns for every scored case.

## Inputs

`--inputs` takes a folder with four files.

| File | Content |
| --- | --- |
| [cases.json](fixtures/cases.json) | Criteria, language, risk class and the diff and author of each revision |
| [key.json](fixtures/key.json) | Planted defects for each case, or `[]` for a clean control. `anchor` is text on an added line of exactly the revisions that have the defect. Loading fails if it is not, if a diff's hunk sizes are wrong, or if a diff entry contains a line break. |
| [roster.json](fixtures/roster.json) | The reviewer for each arm, the model behind each identity and the family of each model. A person has `"person": true`. |
| [log.jsonl](fixtures/log.jsonl) | What happened, ordered by minute. Exact repeats of an event are ignored. |

`--packet` builds the request with [BlindReview](../../providers/review.py), treating the answer key as the conclusion to hold back. It needs no log. The request excludes the provider of every author of the case, and a result from any of them cannot be recorded. The reviewer sees only the criteria, revision and diff, and its error messages do not quote the inputs. It is also refused if it would show the name or model of anyone who authored the case, or a defect ID. Every revision is checked on loading, so such a case cannot be scored either. A paraphrase or a telling comment is not caught, so read each packet before using it. Authors must be models from a known provider, because that is what BlindReview excludes.

## Proposed event extension

This is a local proposal, and no shared file changes. Events keep the fields of the [review router](../../review/README.md), with the case as `issue`, and add `arm`. The router receives each case and arm as a separate change. It never sees the last four kinds below.

| Kind | Added fields |
| --- | --- |
| `review` | Optional `minutes`, `model` (the one that answered, never for a person) and `cost` with `basis` (`estimated` or `billed`) and `cents`. `findings` is required. |
| `adjudication` | Optional `minutes` |
| `requested` | `revision` |
| `unavailable` | `reviewer`, `revision`, `cause`, optional `minutes` |
| `resumed` | `operator`, who must be a person |
| `graded` | `adjudicator`, `rulings`, optional `minutes` |

A ruling has a `finding` and a `ruling`: `defect` with the `defect` from the key, `false`, `extra`, or `repeat` with the earlier finding in `of`.

A ruling belongs to a finding ID and is reused whenever that ID comes back on the same arm. As the router requires, one ID must always mean one problem. To enforce that, an ID keeps its first claim, apart from case and spacing. Record a reworded comment under a new ID and rule it a `repeat`.

```json
{"id":"x1","minute":14,"issue":"case-01","arm":"gemini","kind":"graded","adjudicator":"person-1","minutes":2,"rulings":[{"finding":"f1","ruling":"defect","defect":"negative-amount"}]}
```

## Limits

- The key in this folder is public, and a reviewer with web or repository access could read it. For a real comparison, write private cases and give reviewers only the packet.
- Someone decides whether a finding matches a planted defect. Hide the arm from them. The tool cannot check that they were blind.
- Names, models and times are taken as recorded. Two families may still share training data or blind spots.
- Planted defects are small and obvious in hindsight. Catching them does not predict catching real ones.
- The Python cases are executed by the tests. The Go and TypeScript cases were checked by reading.
