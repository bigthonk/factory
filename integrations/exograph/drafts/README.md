# Handoff drafts

Turn one worker result into a short record that someone can review. This module
proposes content. It cannot save, approve or send anything. Run from the
repository root with Python 3.9+ and the standard library. All examples are
synthetic.

```sh
python3 -m integrations.exograph.drafts decision
python3 -m integrations.exograph.drafts failure
python3 -m integrations.exograph.drafts unsupported
python3 -m integrations.exograph.drafts noop
python3 -m unittest discover -s integrations/exograph/drafts
python3 -m unittest discover -s examples/replay
```

Each of the first four commands prints exactly the matching file in
[fixtures/expected](fixtures/expected). Both test suites should print `OK`.

| Example | Expected draft |
| --- | --- |
| [decision](fixtures/results/decision.json) | `candidate` with basis `human_decision`, one failed approach and one rejected alternative |
| [failure](fixtures/results/failure.json) | `candidate` with basis `reported_observation`, reproduced in 3 of 3 runs |
| [unsupported](fixtures/results/unsupported.json) | `unsupported`. The claimed observation cites a chat turn and an unknown record, so its basis drops to `agent_hypothesis`. |
| [noop](fixtures/results/noop.json) | `no_record`. A passing check needs no handoff. |

## Local interface proposal

```python
from integrations.exograph.drafts import draft
from integrations.exograph.drafts.__main__ import load

result, attempt, events, records = load("decision")
proposal = draft(result, attempt, events, records)
```

The caller owns everything except `result`, which is untrusted worker output.

* `attempt` is an `Attempt`. The worker cannot set its identity.
* `events` holds one run's [v1 events](../../../contracts/events/README.md) as
  binary lines. The v1 validator checks them. The attempt must appear under its
  issue. Issue, attempt and revision IDs are the ones in that stream.
* `records` holds `Decision`, `Reproduction` and `Anchor` evidence from that run
  and repository. A `Decision` says that the caller knows a person made
  this choice. Records for other issues are ignored.

A result is a dictionary with `outcome` (`succeeded`, `failed` or `blocked`),
`basis`, `finding`, `rationale`, `evidence`, `uncertainty` and `next_action`,
plus optional `failed` and `rejected` lists. Evidence is a list of locators.
Routine work can send `outcome` alone.

`draft` returns a typed `Draft`, and `to_json()` gives deterministic output for the
approval gate. `approval` is always `required` and `permissions` is always empty.
Caller mistakes raise `ValueError`. A bad worker result never raises.

## Sidecar version 1

The sidecar is a separate document. It adds nothing to the v1 event stream,
so existing event readers are unaffected.

| Field | Meaning |
| --- | --- |
| `version` | Integer `1`. Changing fields or meanings requires a new version. |
| `repository`, `run` | Caller-supplied scope, which v1 events do not carry |
| `issue`, `attempt`, `revision` | v1 event IDs |
| `actor` | Opaque reference to whoever reported the result |
| `model` | Model ID. Omitted if unknown. |
| `outcome` | How the worker says the attempt ended. This is not an acceptance or a landing. |
| `basis` | What kind of claim the finding is, described below |
| `finding`, `rationale` | The claim and the reporting actor's explanation |
| `evidence` | Resolved locators with `kind` and the `revision` where each was recorded. Decisions add `actor`. Reproductions add `runs` and `failures`. |
| `failed`, `rejected` | Approaches that did not work and alternatives not taken. Each has `approach`, `reason`, `basis`, `scope` (`paths` and `condition`) and `evidence`. |
| `uncertainty`, `next_action` | What the actor does not know and what should happen next |

Locators are `event:<id>`, `decision:<id>`, `reproduction:<id>` and
`anchor:<path>:<line>@<revision>`.

| Basis | Required evidence |
| --- | --- |
| `human_decision` | A cited `Decision` by someone other than the reporting actor. The finding must equal its `chosen` text, or the rejected approach must be in its `rejected` list. |
| `reported_observation` | A cited reproduction or anchor. For the finding it must come from this revision. Failed and rejected approaches can cite earlier attempts at the issue. |
| `agent_hypothesis` | None. Evidence never promotes a hypothesis. |

A claim that misses its requirement becomes an `agent_hypothesis`. Only the
finding and rejected approach are checked against a person's words. Every
other sentence belongs to the reporting actor. A resolved locator shows that evidence
exists. The reviewer still judges whether it supports the claim. Events add
context but cannot support a claim alone, because they do not say what a check
or review found.

## Outcomes

| Status | Meaning |
| --- | --- |
| `candidate` | Ready for review. Read `reasons` for lowered or missing evidence. |
| `unsupported` | The finding has no usable evidence. The sidecar keeps it as a hypothesis. |
| `no_record` | A succeeded attempt with no finding, or an observation that cites only started, passed or landed events and CI output. Failed or rejected approaches always prevent this. To keep a finding from routine work, cite an anchor. |
| `invalid` | Malformed or disallowed content. There is no sidecar. |

A `no_record` draft gives one reason, `no_finding` or `routine_evidence`. Other
reasons name a field and position. None repeat worker text. For example,
`unresolved:finding.evidence[1]` points to an unknown second locator. The
other prefixes are `excluded`, `unsupported`, `unverified_decision`,
`malformed` and `disallowed_text`.

Locators starting with `ci_output:`, `chat:` or `log:` are always left out.
Unknown fields, such as a transcript or an approval, invalidate the result.
Text is one printable line of up to 280 characters, and lists hold up to 16
entries. Links, email and IPv4 addresses, home paths, common credential
shapes, long opaque tokens, chat turns and log timestamps are refused. This
filter can refuse harmless text and can miss a secret or private name written as
ordinary prose. The approval gate and the reviewer must still check privacy,
duplicates and conflicting decisions before anything is saved.

## Propose a correction after a verified reversal

Run the [retained finding](../../../examples/retained_finding/) example and
[correction demo](revert_demo.py) from the repository root on POSIX with
Python 3.9+ and Git 2.29+ on the system path.

```sh
(set -e
export HOME="$(mktemp -d)" PYTHONNOUSERSITE=1
trap 'rmdir "$HOME"' EXIT
python3 -m unittest discover -s examples/replay
python3 -m unittest discover -s integrations/exograph/drafts
python3 -m unittest discover -s examples/retained_finding
python3 -m examples.retained_finding.demo
python3 -m integrations.exograph.drafts.revert_demo
)
```

The demo prints one draft per tip of a disposable Git history. Only the
revert produces a sidecar. Its revision identifies the first observed
failure of the `equals` predicate on `pool-choice` for finding `limit-r2`.
The repair restores the finding. The final change has its own verified
replacement decision.

| Tip | Status | Reason |
| --- | --- | --- |
| Accepted merge | `no_record` | `retained` |
| Revert | `candidate` | One failed comparison at slot 2 |
| Repair | `no_record` | `restoration` |
| Authorized change | `no_record` | `replacement` |

### Use in a private review

1. A trusted launcher pins the writer and complete original observer rule
   **independently** at acceptance. Use a unique versioned evidence ID.
   Keep the [plan and snapshots](../../../examples/retained_finding/README.md#collect-a-private-range)
   frozen during each call. Authenticate the repository mapping, full
   first-parent range, decisions, checkers and evidence. Check access before
   collection. Never let worker output select the rule, comparison or range.
2. Have the reviewer select one `review_request` from that inventory.
   Resolve its one-based slot to the full commit ID in `plan["revisions"]`.
   Pass it as `selected`. Keep that selection when extending the range to
   check a pending proposal. With no selection pass `None`.
3. Bind `can_review` to the actual reader and these exact inputs. It must
   confirm current access to the project, repository, vault, issues, evidence,
   commits and comparisons, including permission to see the private draft.
   The adapter requires literal `True` before reading Git and again before
   returning a result. Missing, revoked or uncertain access withholds it.

```python
from integrations.exograph.drafts.correction import propose

proposal = propose(root, plan, snapshots, writer=approved_writer,
                   original=approved_rule, selected=selected, authorized=can_review)
```

`propose` reruns `follow` locally. It accepts no precomputed verdict.
A maintenance run identifies the writer and original rule by a digest.
Within that run the first verified failure since the last match or authorized
replacement identifies the attempt. Repeated observations across gaps give
the same draft. Compare by run and attempt, replacing the pending preview
for this claim on each verified change. A later regression requires a new
selection. The synthetic start belongs only to the maintenance check.
`succeeded` means the check ran. Resolve `reproduction:predicate-slot-N`
against rule N in the same inventory at the cited revision. The sidecar
omits the private path, field and values.

* `candidate` requires independent review. Keep the draft and its inventory
  private and together. Recheck access and freshness before use. Nothing
  is sent, persisted, approved or changed in the original record.
* `no_record` with a verified match or replacement clears the pending
  correction. `not_selected` simply skips proposing one.
* `unsupported` with `unknown` means withhold judgment and recover missing
  evidence. A gap cannot establish a reversal or a repair.
  `reverted_at_landing` lacks a retained original.
* `invalid` withholds the sidecar on unconfirmed access, inconsistent
  inputs, a stale selection during a new reversal or rejected draft text.

This local adapter inherits the observer and range limits, including one
claim and up to 32 commits. Use opaque, draft-safe identifiers. It cannot
authenticate the caller, establish intent, detect changes inside gaps or
update saved knowledge. It makes no change to the worker read or write hooks.

## Recheck a correction before local export

The [release demo](release_demo.py) uses the same merge, revert and repair.
It then repeats the failure on a branch without a replacement decision.
Each approval is simulated. Run from the repository root with the prerequisites
above.

```sh
(set -eu
export HOME="$(mktemp -d)" PYTHONNOUSERSITE=1 PYTHONDONTWRITEBYTECODE=1
export TMPDIR="$HOME"
trap 'rmdir "$HOME"' EXIT
python3 -m unittest discover -s integrations/exograph/drafts
python3 -m integrations.exograph.drafts.release_demo
)
```

```text
tip=2 reversal=2 approval_required export=False
tip=2 reversal=2 exported export=True
tip=3 reversal=None restoration export=False
tip=4 reversal=4 approval_mismatch export=False
tip=4 reversal=4 exported export=True
```

After selecting the current review request, use `check_release` for both
preview and export. Supply the same trusted pins as for `propose`. The
launcher must independently resolve the current default-branch tip to its
full commit ID and collect a frozen inventory ending there for each call.
Bind each access check to the reader, inventory, comparisons and intended
use. Confirm access before collection too.

```python
from integrations.exograph.drafts.correction import check_release

pending = check_release(root, plan, snapshots, writer=approved_writer,
                        original=approved_rule, tip=observed_tip, authorized=can_review)
# Keep pending and its inventory privately as the original reversal record.
# After independent review, retrieve the explicitly approved ID from the
# trusted decision source. Refresh the tip, inventory and access check.
latest = check_release(root, current_plan, current_snapshots, writer=approved_writer,
                       original=approved_rule, tip=current_tip, authorized=can_export,
                       approved=reviewed_id)
```

Show the reviewer `tip`, `reason`, `preview` and the comparisons in the
authorized inventory. The preview cites the first failure of that reversal.
Keep both results so a newer observation never overwrites the original.
Only `latest.export` carries the approved local JSON string. It is `None`
on every refusal. The adapter writes no file or vault, contacts no service
and grants no publication permissions. The v1 draft stays unchanged.

* `approval_required` offers a private preview. Its `approval_id` binds
  the exact draft, observed tip, plan (including writer and typed predicate)
  and snapshots. The digest identifies content. The launcher authenticates
  the reviewer and decision. Never take an approval from worker output or
  automatically approve the latest ID.
* `approval_mismatch` shows a fresh candidate requiring separate review.
  Even identical text at a newer tip needs a new decision. Only `exported`
  means a fresh replay matched an explicit approval.
* `retained`, `restoration` and `replacement` identify verified evidence
  at the supplied tip. Discard the pending approval. A second reversal
  gets its own citation.
* `unknown` means evidence was unavailable. A verified failure with gaps
  yields `incomplete_history` because a repair could be hidden. Neither
  proves continuity. Recover evidence and review again. A mismatch at
  landing (`reverted_at_landing`) never establishes a retained original.
* Wrong pins, a tip outside the plan, invalid evidence (including unrelated
  first parents) and unconfirmed access withhold the preview and export.
  Access must be literally true before Git and again at return.

The same range and observer limits apply. Git reads use immutable objects,
ignoring the worktree and refs. The caller ensures branch membership,
inventory stability and tip freshness through use. There is no ref lock,
decision store, expiry or replay protection. Discard invalidated approvals
in the launcher and repeat the check if the tip or access changes.
