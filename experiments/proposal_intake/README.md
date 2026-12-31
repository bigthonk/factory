# Can this executor inspect every premise?

Run from the repository root with Python 3.9 or newer. The replay uses
synthetic data, Factory modules from this checkout and the standard library.

```sh
(
  set -eu
  export HOME="$(mktemp -d)" PYTHONDONTWRITEBYTECODE=1
  trap 'rmdir "$HOME"' EXIT
  python3 -m unittest discover -s examples/replay
  python3 -m unittest discover -s scheduling/exploration
  python3 -m unittest discover -s experiments/repeat_guard
  python3 -m unittest discover -s experiments/proposal_intake -v
  python3 -m unittest discover -s examples/proposal_roundtrip
  python3 -m experiments.proposal_intake
  python3 -m experiments.proposal_intake.gap_demo
)
```

## Check a direct replay before assignment

[south.json](south.json) reproduces the public
[#1308 export](https://github.com/bigthonk/exograph/tree/c0b76af786e8ea0bea9d82612b37703a1041ef9f/examples/gap-priority#export-a-reviewed-inspection)
from the synthetic South depth example. [The offline tests](test_gap.py) check
the local file's 1,568-byte length and a pinned copy of the
[producer's published digest](https://github.com/bigthonk/exograph/blob/c0b76af786e8ea0bea9d82612b37703a1041ef9f/examples/gap-priority/test_export.py).
The [demo](gap_demo.py) checks the same request against five synthetic
executor snapshots. Each response retains its ID and reports
`clearance="human_required"`.

| Case | Compatibility | Fields |
| --- | --- | --- |
| Retry only | unsupported | test_id |
| Cannot repeat the tank control | unsupported | controls |
| Charges minutes | unsupported | cost_unit |
| Decision revised | incomplete | references |
| Exact survey | compatible | none |

Use [check_export](gap.py) **before** any assignment, inside the original
reader's audience. Supply the bare export as UTF-8 text. Keep this path
separate from the wrapped retry proposal below. Never send the export to
the retry scheduler or treat the report as a candidate.

```python
from experiments.proposal_intake.gap import check_export

report = check_export(export_text, executor=profile, cost_unit=reviewed_unit,
                      premise=retained, granted_projects=grants, current=readable)
```

* Retain an independent `Premise` containing the reviewed export text and
  exactly its decision, question and receipt `Source` records. Split each
  pin at the last `@` into the opaque ref and `sha256:…` revision. Get
  project bindings from trusted records. Supply a fresh tuple of sources
  readable by this executor and a frozenset of granted projects. Never
  populate either from the incoming offer. Missing access, ambiguous or
  stale sources all give the same `incomplete` reference diagnostic.
* Declare one local protocol per check. See `SURVEY` in the demo for the
  Python dictionary shape. It describes one attempt, replacing exactly
  the named inputs in the failed runs and repeating the controls unchanged.
  Match the plan name, both causes, replacements, failed and control sets
  and both full predictions exactly. The executor may be able to observe
  additional runs, but it must observe every required run. Only a complete
  prediction with passing controls could support or refute the first
  hypothesis. Missing or mixed readings leave it open.
* The export carries a positive cost and maximum in the reviewer's units
  without a unit label. Bind the unit independently to the retained review
  (`survey points` is synthetic). Require the same explicit unit on the
  executor's whole-attempt upper bound. Both the proposed cost and this
  independent bound must fit `max_cost`. There is no unit conversion.
* A known capability mismatch gives `unsupported` with field names.
  Missing information or an invalid export gives `incomplete`. Keep the
  report private, including the supplied ID even on a failed check.
  `compatible` describes declared feasibility only. The check emits no
  approval or measurement and never reserves, launches or clears a sailing.

This local reader recognizes the #1308 procedure and pinned line formats.
The [proposal selector](https://github.com/bigthonk/exograph/blob/c0b76af786e8ea0bea9d82612b37703a1041ef9f/examples/gap-priority/proposal.py#L40-L42)
leaves questions without the literal `measurable: ` prefix to a human.
Here the measurement can span lines before the final two lines of fixed
instructions and JSON. Require distinct pins, one receipt per run,
[two or more failures and at least one control](https://github.com/bigthonk/exograph/blob/c0b76af786e8ea0bea9d82612b37703a1041ef9f/examples/common-assumptions/discover.py#L106-L110).
Both the input and the canonical export including its terminating newline
must fit 64 KiB.
Like the [exporter](https://github.com/bigthonk/exograph/blob/c0b76af786e8ea0bea9d82612b37703a1041ef9f/examples/gap-priority/export_request.py#L76-L78),
it limits each complete encoded prediction to 100 characters. Only
[fixture labels](https://github.com/bigthonk/exograph/blob/c0b76af786e8ea0bea9d82612b37703a1041ef9f/examples/common-assumptions/discover.py#L32-L40)
interpret `output:` as a producer link. Test and assumption names are literal.
The digest detects changes without authenticating the submitter. A trusted
reviewer must verify the question, receipt-to-run mapping, directness and
actual implementation of the declared protocol. Recheck access, revisions,
human clearance and resources independently before any future use.

## Check the wrapped retry proposal

[retry.json](retry.json) is the first candidate from the public
[#958 sample](https://github.com/bigthonk/exograph/tree/bb23cc2d64be553d3de9e6d73ce42ca9bd7706ab/examples/exploration).
Quill, Atlas and Loft report duplicate saves. The proposal names the
observations, but the reader who found them cannot grant the executor
access. The [replay](__main__.py) supplies synthetic revision labels and
varies the executor's view.

| Case | Intake status |
| --- | --- |
| All three grants, six minutes allowed | candidate |
| No Loft grant | denied |
| Loft observation revised since selection | changed |
| Five minutes allowed | denied |
| Loft observation unavailable despite grant | incomplete |
| No executor policy | denied |

## Before the repeat check

1. Keep one complete reader snapshot within its audience. In a trusted
   adapter, retain a reviewed `Premise` with one proposal's JSON text
   (an element of `candidates`) and a tuple of `Source(ref, project, revision)`
   for exactly its evidence and decision refs. Use stable, unambiguous
   opaque refs across both lists. Obtain project ownership and immutable
   revisions from verified records. Never infer them from novelty text
   or regenerate the premise from the incoming offer.
2. For **one executor**, supply a fresh tuple `current` of readable sources
   and a separate trusted `Policy`. Enable exploration only with literal
   `True`, two explicit frozensets of granted projects and approved test IDs,
   and a positive integer minute ceiling. Pass these to
   `check(offer_json, policy=policy, premise=premise, current=current)`
   from [intake.py](intake.py). The checker needs no observation contents.
   Keep the offer, metadata and decision inside the trusted boundary.
3. Only `candidate` carries a [local candidate](../../scheduling/exploration/candidate.py).
   Withhold on `denied` (policy), `invalid` (unsupported input),
   `incomplete` (missing or ambiguous snapshot) or `changed` (offer or
   source drift). Recheck changed premises from fresh evidence and use
   a fresh ID for materially different work. No status measures a hypothesis.
4. Pass `decision.candidate.envelope` unchanged to the
   [repeat guard](../repeat_guard) with the authorized destination
   project, hypothesis, model and fixture labels, evidence revisions and
   verified project history. See [the round-trip test](test_intake.py).
   Preserve the original request ID for retries. Missing history calls
   for review. Only verified measurements can support or refute a claim.
   Revalidate permissions, approval, ownership, capacity and budget
   separately before any future dispatch.

## Before returning a measurement

Use [release.py](release.py) inside the trusted dispatcher. The
[round-trip test](test_release.py) runs the existing
[file control](../../examples/proposal_roundtrip) once. An unchanged
reader gets the reference. At expiry the response is just
`{"status": "withheld"}`. Offering the same work against the retained
history gives `equivalent` with no second execution.

1. Before dispatch, keep a private
   `Approval(approval_id, recipient, proposal, premise, policy, result_ref, expires_at)`.
   Use a unique approval ID and reserve a unique, immutable result reference.
   Keep the exact [Proposal](../repeat_guard/guard.py) approved for the
   destination project, including the candidate envelope, hypothesis,
   model, fixture revision and evidence revisions. The premise also pins
   the projects and revisions of decision refs.
2. Keep the executor report and history private. Index a verified completion
   as `Result(approval_id, result_ref, sources, trial)` using the recorded
   bindings, the result's ordered source tuple and the corresponding
   charged `Trial` from history. Never rebuild these from a release request.
   Pass `None` if the record or its evidence is missing or ambiguous.
3. Obtain an independent, explicit destination grant for the authenticated
   recipient and approval ID. Read that recipient's current policy and
   currently readable sources afresh. A restricted input must disappear
   from this snapshot even if its project grant remains. Pass no access
   snapshot if any authority is unknown. Use one trusted integer clock.
   For each snapshot, `expires_at` is the **earliest** expiry of the
   approval and supporting permissions. Both deadlines are exclusive.

```python
from experiments.proposal_intake.release import Access, release

# Supply these observations independently at the point of delivery.
current = Access(grant.approval_id, grant.recipient, grant.destination,
                 reader_policy, readable_sources, observed_at, expires_at)
response = release(record, approval=original, current=current, now=release_tick)
```

Only return `response`. A current observation must match the release tick.
Both policies must cover the destination, all cited projects, test and
time ceiling. Only a matching `supported` or `refuted` trial can yield
`{"status": "released", "result_ref": "record-1"}`. Withholding reveals
no reason, outcome, IDs or evidence. It gives no conclusion about the
hypothesis and never restores an attempt. Keep even an outage in the
private guard history. Do not forward the guard's reason to the requester.

This local check trusts the dispatcher, result index, clock and authority
reader. It cannot authenticate a snapshot, verify result contents, detect
reuse of an ID by the index or close a race with revocation. Protect the
referenced data separately and recheck on later reads. No resolver,
delivery service or persistent history is provided.

## Local limits

The adapter compares the complete reviewed JSON ignoring object key
order and formatting. It requires at least two hypotheses, evidence from
at least two projects, unique refs and one attempt. The existing parser
checks the v1 request, field lengths, registered `retry_after_ack_loss`
test and outcome rules. Rename and restart lack a local registration.
Free text including the required stopping description is inert. The
trusted reviewer must check that the prose matches the intended test.

The adapter preserves the request and novelty reason. It converts the
minute estimate to a total seconds ceiling and limits the one local
step to 60 seconds and two simulated units for a lookup and insertion.
The [scheduler simulation](../../scheduling/exploration) needs a second
step to observe the retry. The published one-attempt request would stop
at a checkpoint. Intake never raises that limit, reserves capacity,
creates work, contacts a service or runs the experiment.

The checker cannot authenticate the inputs, detect omitted citations in
prose, verify independence or freshness, persist history or prevent races.
The trusted adapter must check completeness and scope before handoff.
No shared schema or live integration is required.
