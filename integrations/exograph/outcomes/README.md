# Reconcile an earlier handoff

Run offline from the repository root with Python 3.9+ and the standard library.

```sh
python3 -m unittest discover -s examples/replay
python3 -m unittest discover -s integrations/exograph/outcomes
```

Expect both suites to end in `OK`. The second suite runs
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

## Did a finding survive review?

The separate local command checks one explicitly attributed edit per attempt
against the artifact in the accepted revision. Run the [synthetic example](sample.json)
from the repository root. Only the optional export creates a file.

```sh
(
  set -e
  export HOME="$(mktemp -d)" PYTHONNOUSERSITE=1
  trap 'if test -f "$HOME/audit.json"; then unlink "$HOME/audit.json"; fi; rmdir "$HOME"' EXIT
  python3 -m integrations.exograph.outcomes --project p0 --input integrations/exograph/outcomes/sample.json --export "$HOME/audit.json"
  python3 -m metrics.handoff_audit --project p0 --export "$HOME/audit.json" --start 0 --end 10 --aggregate
)
```

Trial numbers index the private inventory from one. The sample worker used
the measured limit to choose the large pool. The independent checker found
that selection in the squash commit. The audit counts one issue and one
verified use. Changing only `observed` to `"absent"` gives a cited, applied
edit with `retained=false` and `reverted=true`. Removing `observed` gives
two nulls. Null means unknown or inapplicable. A read alone establishes
neither use nor non-use.

### Collect an authorized snapshot

Use the example as the local input contract. Freeze **one** project, repository,
vault, reader authorization context and issue at a time. Supply the expected
project label (`p` and one to nine digits) on the command line. Keep both
files private outside the checkout. The caller must authenticate the sources,
check current access and revocation before collection and use, unify actor
aliases and omit unavailable evidence. Never supply prompts, content, paths
or identities. Use opaque [scorecard names](../../../metrics/scorecard/)
and a fresh attempt name for each dispatch.

1. Supply the issue's [scorecard events](../../../metrics/scorecard/) and
   [memory](../../../metrics/memory/) `assigned`, `read` and `cited` rows
   through `as_of` inclusive, with unique IDs in each array. Use common
   minutes and preserve source order for ties. Include reopens. Use explicit
   evidence lists, including empty lists for observed negatives. Omit unknown
   reads or citations. Use stable, version-specific evidence names throughout.
2. For each started memory-on attempt under study, record one cross-worker
   finding in `trials`. At [selection](../delivery_receipts/) bind its
   `writer` and `evidence` to `assignment=selected.assignment` and
   `snapshot=selected.evidence` in the trusted inventory. Store
   `dataclasses.asdict(selected)` and the actual receiver's
   `dataclasses.asdict(entry)` as `selected` and `entry`. Omit missing
   observations. Optional observations, including actions and observed values,
   can also be null. Present receipts must use the original field types and
   lowercase 64-digit hexadecimal digests. Keep receipt times and `max_age`
   in seconds. An exact match
   establishes delivery even if stale. Changed bytes could still contain the
   finding, so changed and missing receipts both leave delivery unknown.
   Continue enforcing freshness separately at launch.
3. Supply `actions` only after examining the work for explicit attribution
   to this evidence. Record one artifact ID, its change, minute and the
   normalized value actually applied as `expected`. Use `[]` for confirmed
   non-use. Omit the list for incomplete observation. A citation or matching
   value by itself cannot supply an action.
4. Use a trusted attempt-to-pull mapping and a completed GitHub sync to
   produce `landing` with the existing `GitHub` wrapper. For example,

   ```python
   from integrations.exograph.outcomes.retention import project_landing

   landing = project_landing(github, repository="sample/pools", issue="1",
                             attempt="a", pull=11, event="l")
   ```

   This takes the direct default-branch merge or squash revision, never a
   green head. Use `pull-11` as the stable change across the edit, landing
   and acceptance. Link an independent post-landing acceptance to its own
   event, attempt and exact landed revision. A missing projection or approval
   leaves retention unknown.
5. Have an independent checker inspect the specific artifact in that exact
   revision at or after acceptance. Record `observed` using the same fixed
   vocabulary as the edit, including an explicit absence label for removal.
   Omit it for inconclusive checks. Both reviewers must be independently
   authenticated by the producer (`independent=true`) and distinct from
   workers and evidence writers, ignoring case. One qualified reviewer can
   perform both assessments.

### Interpretation and limits

The command compares normalized values only for a matching evidence, artifact,
attempt, accepted change and landed revision. A mismatch means the specific
edit did not survive to landing. This says nothing about intent, causality,
semantic equivalence or subsequent full reverts (see `reconcile` above).
The tool trusts the private inventory, projections and attestations. It cannot
authenticate them, inspect a checkout or authorize access.

The [audit](../../../metrics/handoff_audit/) uses first completed acceptance.
Include trials started by then and actions within the attempt through completion.
Only one directly landed change accepted at or after landing is supported for
retention. A subsequent reopen withholds the check even after repair. A reopen
alone cannot prove removal. Unknown or disputed inputs should stay omitted.
Ambiguous inventories, malformed records and existing output files give exit 2.

The optional export hashes names with the [audit exporter](../audit_export/)
and omits receipt digests, revisions and artifact values. Use the same cutoff
with an exclusive end of `as_of + 1`. The audit maps applied to `used` and
the independent check to `verified`. It excludes incomplete acceptances and
also counts confirmed non-use or a change outside acceptance as unverified.
Neither negative alone establishes a reverted edit. Even hashed names and
small counts can disclose information. No live workflow was exercised.
