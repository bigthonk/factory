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

## Finish a held change

Use `--held HEAD` when the ordinary replay reaches `adjudicate` after five
reviews. Export one issue's ordered synthetic events, including all revisions,
authors, reviewers, checks and open reports. Pin the current revision explicitly.
Keep the same history through the repair. This mode always has zero further
review rounds and requires full JSON output. It has no service dependencies.

For example, save this simulated journal case as `held.jsonl` in a disposable
directory. The last review finds a write that reports success even after the
attempt row disappears.

```jsonl
{"id":"start","issue":"journal","minute":0,"kind":"started","author":"writer","revision":"a"}
{"id":"r1","issue":"journal","minute":1,"kind":"review","reviewer":"reader-1","revision":"a","findings":[]}
{"id":"r2","issue":"journal","minute":2,"kind":"review","reviewer":"reader-2","revision":"a","findings":[]}
{"id":"r3","issue":"journal","minute":3,"kind":"review","reviewer":"reader-3","revision":"a","findings":[]}
{"id":"r4","issue":"journal","minute":4,"kind":"review","reviewer":"reader-4","revision":"a","findings":[]}
{"id":"r5","issue":"journal","minute":5,"kind":"review","reviewer":"reader-5","revision":"a","verdict":"complete","findings":[{"id":"lost","severity":"blocker","scope":"in","claim":"Final write accepts a missing attempt","evidence":{"command":"journal check","observed":"success with zero rows"}}]}
{"id":"d","issue":"journal","minute":6,"kind":"adjudication","review":"r5","revision":"a","adjudicator":"arbiter","disposition":"repair","decisions":[{"id":"lost","decision":"uphold","reason":"Preserve attempt history","evidence":{"command":"journal check","observed":"missing attempt accepted"},"paths":["journal.py"],"command":"journal check"}]}
{"id":"edit","issue":"journal","minute":7,"kind":"revised","base":"a","decision":"d","revision":"b","author":"writer","changes":[{"id":"lost","paths":["journal.py"]}]}
{"id":"v","issue":"journal","minute":8,"kind":"verification","repair":"edit","revision":"b","verifier":"checker","scope_only":true,"findings":[],"results":[{"id":"lost","result":"passed","evidence":{"command":"journal check","observed":"missing attempt refused"}}]}
{"id":"c","issue":"journal","minute":9,"kind":"passed","revision":"b"}
```

From the repository root, with `case_dir` set to that directory, try

```sh
head -n 7 "$case_dir/held.jsonl" > "$case_dir/decision.jsonl"
python3 review/route.py --held a "$case_dir/decision.jsonl"
python3 review/route.py --held b "$case_dir/held.jsonl"
```

The first command to the router recommends `repair` and lists the paths and
command in `required_verification`. The second reaches `operator decision`
at round five. Only the operator's separate policy can authorize landing.

1. Record `verdict: "complete"` and an explicit `findings` list only for a
   finished fifth review by a non-author on the held revision. Include any
   partial findings even if the verdict is missing. An incomplete review
   escalates to the operator. A complete review without a disposition calls
   for one independent adjudication.
2. Supply one `adjudication` naming that review event and revision. Use an
   adjudicator who neither authored nor reviewed the change. Cover exactly
   the unresolved in-scope blockers and should-fixes, including earlier ones.
   Every decision needs a reason against acceptance criteria and evidence.
   Use `clear` when all are dismissed or already fixed, `reject` to stop, or
   `repair` with exact repository paths and a targeted command for each
   upheld ID. A clear disposition still requires passing checks on that head.
3. Record at most one `revised` event against that base and decision. List
   the full changed paths by finding, including tests. They must match the
   plan exactly. The adjudicator cannot write the repair. Update `--held`
   to the new head. A missing verification yields `verify`.
4. A non-author checks the actual diff for unrelated edits even within
   allowed files, reports `scope_only`, and lists any regressions in
   `findings` (use `[]` for a checked absence). Supply one `verification`
   naming the repair event and revision with a `passed` or `failed` result
   and command/observation evidence per planned ID. Record the ordinary
   head checks separately. Missing checks yield `check`. Failed repair
   checks, new blocking reports, incomplete proof, stale data, extra
   decisions or extra rounds yield `escalate`. Use `reason` and
   `escalation_owner` for handoff. Never restart the review loop.

This local extension trusts the supplied history, identity labels, diff
inventory and explicit results. It cannot authenticate them, inspect Git,
interpret observations or discover omitted edits. Paths and commands are
inert strings. Keep inputs and output within the original access boundary.
The report includes supplied event details. Use only public synthetic data
here and never execute commands copied from a report. A successful exit
means the report was produced, including when it recommends escalation.
Malformed events produce an input error instead.

## Ordinary replay recommendations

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

The table covers ordinary replay. For the extra fields on the final review,
adjudication and repair, and the new `verification` event, see
[Finish a held change](#finish-a-held-change). A second disposition, repair
or verification appears in `extra_events` and triggers escalation. The report
keeps the first record of each kind and includes any additional regressions.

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
