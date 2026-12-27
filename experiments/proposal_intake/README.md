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
  python3 -m experiments.proposal_intake
)
```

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
