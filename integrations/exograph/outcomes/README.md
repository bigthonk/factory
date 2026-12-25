# Reconcile an earlier handoff

Run offline from the repository root with Python 3.9+ and the standard library.

```sh
python3 -m unittest discover -s examples/replay
python3 -m unittest discover -s integrations/exograph/outcomes
```

Expect 4 and 13 tests respectively, both ending in `OK`. The second suite runs
the existing [GitHub replay](../../github/README.md) in a temporary directory.
All data are synthetic. To inspect a rejected finding on a landed revision, run

```sh
python3 -c 'from integrations.exograph.outcomes.test_outcomes import *
rows = [event(1, "started"), review(2, "rejected")]
candidate = reconcile(earlier(), rows, GitHub("example/widgets", "snapshot-1", sample()))
print(candidate["outcome"], candidate["finding_decision"], candidate["approval"])'
```

Expect `landed rejected required`. A merge does not endorse a finding.
Every result is a new proposal for the ordinary privacy, duplicate and approval
gate, including corrections and reversals. No existing record is changed.
The adapter has no client, permissions or approval path of its own.

## Local interface proposal

`reconcile(prior, lines, github, reverts=())` returns a JSON-compatible
dictionary. Pass one earlier handoff reference and one finding at a time.

```python
prior = dict(repository="example/widgets", issue="1", run="trial", attempt="a",
             revision="head-11", record=3, pull=11, author="worker-1",
             finding="empty-input", position="reported")
```

* The caller supplies public references and binds one repository and run to
  the [event v1](../../../contracts/events/README.md) binary lines. Use the
  decimal issue number and the exact head SHA as revision (unique per attempt
  in that run). Record numbers are positive and repository-local. IDs use
  the v1 alphabet, limited here to 128 characters. Use opaque actor references.
* On `started`, supply `x_author` and the decimal string `x_pull`. The prior
  supplies the original pull if omitted. Other attempts need an explicit
  mapping to enter the evidence. On `review`, supply `x_reviewer`,
  `x_independent` ("true" only when independently verified by the producer),
  `x_finding` and `x_decision` ("reported", "accepted" or "rejected").
  The adapter cannot authenticate identifiers. Use a separate event per
  review round. This local projection supports one finding per round.
* Only attributed independent decisions for that exact attempt, revision
  and finding count. The linked author and the reviewed attempt's author
  cannot self-review (case-insensitive). Missing evidence leaves the decision
  `unresolved`. Opposed independent decisions yield `disputed`, even across
  rounds by one reviewer, since v1 has no explicit withdrawal.
  The original position remains under `linked`
  and each observation cites the start and event IDs. Comments and unknown
  extensions are never copied.
* Pass `GitHub(repository, source, snapshot)` with an immutable source ID
  and the reader's projected snapshot from a completed sync. On interruption
  or downtime pass `None` and retry later. This yields `unknown` with
  `unavailable` GitHub status and retains the original event evidence.
  A v1 landing remains an observation even when GitHub disagrees. During
  downtime the adapter skips reversal input entirely. Resubmit attestations
  with the next complete snapshot.
* `outcome` describes the linked revision. Only a firm issue association
  and reconstructed default-branch landing of that head can yield `landed`.
  A different head yields `superseded`. Follow a stated replacement with a
  firm issue tie in `github.pulls` for its own outcome. Checks, reviewers and
  findings never transfer. A reopen can obscure a previous landing.

V1 ends at landing. To propose `reverted`, inject a separate **full** revert
attestation from a trusted source, for example

```python
reverts = [dict(repository="example/widgets", source="correction-1",
                pull=11, revision="head-11", merge="merge-11",
                by_pull=17, by_revision="head-17")]
```

The source establishes intent. Reconstruction must confirm both heads, the
target merge and a strictly later dated default-branch landing of the reverting
PR. The original landing stays visible. Supply only applicable direct reversals.
Partial reversals and reverts of reverts need separate adjudication.
Conflicting event IDs or inconsistent references raise `ValueError`.
The candidate ID hashes the canonical JSON proposal before adding `id`.
Stable citations, v1 ordering and sorted reversal sources make repeat deliveries
idempotent. The approval gate must independently verify the content and scope.
