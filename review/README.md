# Route unresolved reviews to independent adjudication

`route.py` reads review events and recommends the next step for each issue. It bounds repeated review and keeps real blockers in view. It has no way to approve, merge or run anything.

## Run it

From the repository root, with Python 3.9 or newer and no accounts or network:

```sh
python3 review/route.py --brief
python3 -m unittest discover -s review
```

The [sample](events.jsonl) is entirely fictional. With the example limit of five reviews, it prints

```text
late-blocker: adjudicate; round 5; unresolved: empty-input (blocker)
repeated-nits: operator decision; round 5; unresolved: none
changed-revision: review; round 1; unresolved: lost-update (blocker)
passing-test: review; round 0; unresolved: none
```

- **late-blocker**: the fifth review reproduces a new crash and repeats an old nit. The author tries to dismiss the crash, and the router rejects that decision.
- **repeated-nits**: five reviews raise the same nit. An independent adjudicator then ends the loop.
- **changed-revision**: a new revision does not clear the blocker found on the old one, and the old passing check no longer counts.
- **passing-test**: a passing check with no review is not approval.

Drop `--brief` for JSON with the evidence behind each line. Pass `--limit 6` to change the limit, or a file path to replay your own synthetic events.

## Recommendations

| Value | Meaning |
| --- | --- |
| `review` | No independent review of the current revision yet |
| `fix` | Findings are unresolved or checks failed |
| `check` | No passing check for the current revision |
| `adjudicate` | The limit is reached and this revision lacks an independent decision |
| `operator decision` | Nothing is unresolved, and approval is up to the operator's own policy |
| `none` | The change has landed; anything unresolved is still listed |

When several apply, the order is landed, a missing decision at the limit, failed checks, a missing review, unresolved findings, then a missing check.

## Rules

**Findings.** `unresolved` holds open, in-scope blockers and should-fix findings. Nits and out-of-scope suggestions have their own lists and hold nothing up. Each review also sorts its findings into newly reproduced blockers, other new findings, duplicates, repeats of closed findings and new out-of-scope suggestions.

- A blocker counts as reproduced when a report rates it an in-scope blocker and gives a command and the observed result. Without them it stays unresolved but is not listed as reproduced.
- A repeat adds something new only if it outranks every earlier report of the finding, or brings evidence not already given with an equal or higher rating. Once a finding is marked fixed, evidence from older revisions no longer counts as new. Any in-scope rating outranks an out-of-scope one, and severity decides between ratings of the same scope.
- A repeat that adds nothing new never changes a finding's rating or status. One that does can raise an open finding's rating but never lower it. Every distinct report is kept with its own rating.
- A review that omits a finding does not close it. Closing a finding as fixed takes evidence on the current revision from someone who has not authored any revision of the change. The current revision must be newer than the last one the finding was reported on. If reviewers disagree about the same revision, the adjudicator decides.
- A closed finding reopens when a report adds something new and would itself be unresolved. It takes that report's rating. Other repeats of a closed finding leave it closed and appear under `already_closed`. An adjudicator can also reopen a closed finding by upholding it.

**The limit.** Every review counts, including reviews of older revisions, and a new revision or author does not reset the count. At the limit an adjudicator must decide even if only nits remain. After it, new findings are still recorded, but only an adjudicator can close them.

**Adjudication.** The adjudicator must not have authored or reviewed any revision of the change. They uphold, dismiss or mark as fixed each unresolved finding, with a reason. A new revision or a new unresolved finding needs another decision, which the same adjudicator may make. Decisions that are early, outdated or from someone involved are listed under `rejected` and change nothing.

## Proposed event extensions

These extend the [starter replay](../examples/replay/events.jsonl) locally. The starter's `id`, `issue`, `minute` and `kind` keep their meaning, and repeated events are ignored in the same way. Its sample lacks the fields below, so it will not load here.

| Kind | Added fields |
| --- | --- |
| `started`, `revised` | `author`, `revision` |
| `passed`, `failed` | `revision` |
| `review` | `reviewer`, `revision`, optional `findings` and `fixed` |
| `adjudication` | `adjudicator`, `revision`, `decisions` (may be empty) |
| `landed` | none |

- A finding has `id`, `severity` (`blocker`, `should-fix` or `nit`), `scope` (`in` or `out`), `claim` and optional `evidence`.
- A `fixed` entry has `id` and `evidence`.
- A decision has `id`, `decision` (`uphold`, `dismiss` or `fixed`), `reason` and `evidence`, which is optional unless the decision is `fixed`.
- Evidence has `command` and `observed`.

Malformed input stops the replay with an error.

## What it cannot tell

- Finding IDs are unique within an issue, and whoever records a review must reuse the ID for the same problem. The router does not match wording. A problem given a new ID counts as new. Two problems sharing an ID are merged, with every report kept.
- Names are compared without case or surrounding spaces, but not authenticated. One party using two names looks like two parties.
- Evidence is what the reviewer reported. The router never runs the command. It compares evidence literally, so reworded evidence counts as new.
