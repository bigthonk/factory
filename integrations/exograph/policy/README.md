# Persistence policy

May this proposed memory record be saved? `evaluate` answers from plain data.
It reads no files, contacts no service and changes no note. Run from the
repository root with Python 3.9+ and the standard library. All data is synthetic.

```sh
python3 -m integrations.exograph.policy
python3 -m unittest discover -s integrations/exograph/policy
python3 -m unittest discover -s examples/replay
```

The first command prints ten JSON lines, one per scenario, including

```json
{"case": "needs approval", "disposition": "human_review", "reasons": ["approval_required"]}
{"case": "approved", "disposition": "approve", "reasons": ["operator_approved"]}
{"case": "edited after approval", "disposition": "human_review", "reasons": ["approval_mismatch"]}
{"case": "redelivered", "disposition": "skip", "reasons": ["duplicate:handoff:3"]}
{"case": "worker posing as owner", "disposition": "reject", "reasons": ["not_owner_decision"]}
```

Both test commands should end in `OK`.

## Use

```python
from integrations.exograph.policy import evaluate
from integrations.exograph.policy.__main__ import CONTEXT, approve, candidate

proposal = candidate()
pending = evaluate(proposal, CONTEXT, history=[])      # human_review
approval = approve(proposal)                           # simulated operator
result = evaluate(proposal, CONTEXT, [], approval)     # approve
```

| Disposition | Meaning |
| --- | --- |
| `approve` | An operator approved this exact content. A writer may persist `result.content`. |
| `skip` | Nothing to save. The worker had no record, or this claim and all its origins are already saved. |
| `reject` | The candidate broke a rule or the operator refused it. Approval cannot override a broken rule. |
| `human_review` | Not writable yet. The reasons say what the operator must resolve. |

Reasons are fixed codes, plus a known field name or a `handoff:<id>` locator.
They never quote the candidate. `content` and `digest` are present only for
`approve` and `human_review`. Every decision carries empty `permissions`.
Approval covers one memory write and never a merge or any other action.

## Who supplies what

* The **candidate** is untrusted. Its fields are listed below.
* The **context** is trusted. Factory sets the current scope, authenticated
  worker, target, owners, approvers and resolved sources. A worker cannot also
  be an owner or approver. `Source.author` is whoever produced the original
  evidence, and `Source.origin` identifies it across copies and quotations.
  Attribute captured test output to the harness that ran it.
  Sources are private unless marked `shared`.
* The **history** is every record in the target vault for this repository.
  Pass `None` if the lookup failed or was truncated. Missing or malformed
  history goes to `human_review`.
* The **approval** comes from the operator's own store. The caller must
  authenticate the approver and pass the latest decision. Never build one from
  a candidate, a note or model output.

## Approval

Show the operator `content` and `reasons`, then store
`{"version": 1, "id": ..., "approver": ..., "decision": "approve", "digest": ...}`
with `decision` set to `approve` or `reject`. The digest is SHA-256 over
`content`, which is the whole candidate as sorted compact ASCII JSON. Any
change to the text, cited evidence or its provenance, attempt, revision or
target gives a new digest and needs a new approval, even for a retry with the
same evidence. Redelivery of an unchanged candidate keeps its approval until a
record uses it. An approval ID attached to a record in the supplied history is
a replay. The digest already prevents use in another vault or path. The
operator's store must issue a unique ID for each approval. A matching refusal
always wins over history checks.

Persist only `result.content`. Evaluate again immediately before writing.
The writer handles checksums and concurrent writes.

## Candidate fields

All fields are required. Unknown fields are rejected, so extend this list
before persisting anything new. Dropping a field would hide it from the operator.

| Field | Rule |
| --- | --- |
| `version` | Integer `1` |
| `repository`, `issue`, `run`, `attempt`, `revision` | Match the context |
| `vault`, `path` | The configured vault and a lowercase `.md` path under its repository directory |
| `recorded_by` | The authenticated worker. It wrote everything except a quoted decision. |
| `author` | Who made the `finding`. An owner for `decision`, otherwise the worker. |
| `model` | Model ID or `None` |
| `kind` | `decision`, `observation` or `hypothesis` |
| `topic` | Up to 64 characters. Lowercase words joined by single hyphens. Use one topic per question. |
| `finding`, `rationale` | One line, up to 1000 characters, none invisible |
| `uncertainty`, `next_action` | Same, or `None`. A hypothesis must state its uncertainty. |
| `citations` | Up to 16 entries with exactly `source`, `origin`, `author`, `revision` and `digest`, copied from the resolved sources |
| `disagrees_with` | Integer IDs of saved records with a different finding on this topic |

A decision must repeat the exact text of a source whose author is that owner.
It cannot cite a source with different decision text. Record that ruling separately.
An observation needs at least one citation. A worker cannot cite its own
statements, and each origin counts once. Outside a quoted decision, the worker
cannot name an owner or approver or speak for one.

History entries have exactly `id`, `vault`, `repository`, `topic`, `kind`,
`finding`, `origins` and `approval` (an approval ID or `None`). The writer
must save the cited origins with each record, as `record` in
[`__main__.py`](__main__.py) shows.

## Duplicates and disagreement

Findings are compared exactly, including case and spaces. The same kind, topic
and finding with no new origin is a duplicate. A new origin on the same
finding still needs approval. The reason `same_finding` points to the saved
record, and the operator judges whether the new evidence supports it. A
different finding on the same topic is a disagreement. The candidate must list
every such record in `disagrees_with`, so the operator sees the conflict in
the content they approve. Saved records are never changed, and neither side
wins automatically.

## Limits

Text screening rejects common forms of secrets, private data, chat logs,
injected instructions, claimed permission and claimed owner statements. The
patterns can miss a paraphrase and can reject harmless wording. For example,
commit hashes belong in `revision`, not in prose, and a clause that starts
with `Owner:` or `Operator:` reads as that person's words unless the value is
a placeholder such as `unknown`. Identifiers, including
`model`, are screened for secrets and private data too, but hashes, long
numbers and domain-style names are allowed there. Paths and topics count as
prose. The operator's review of the exact content remains the final check.
Rewording can also hide a duplicate, although the same topic then appears as a
disagreement. The policy cannot detect a conflict filed under another topic.
