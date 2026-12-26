# Invalidate reviewed briefing entries when support changes

An approved briefing note can retain its exact checksum even after another note
retracts, supersedes, or edits an ancestor source it cites. Checking only the
top note's checksum or a cached snapshot cannot detect that change.

This package provides an importable, read-only eligibility check over approved
briefing references and current scoped Exograph evidence. It traverses
dependencies and checks current replacements within explicit bounds, emits
minimal per-entry diagnostics without note text, preserves access boundaries,
and distinguishes missing or partial data from a confirmed negative result.

Requires Python 3.9 or newer and only the standard library. All examples and
tests use synthetic data.

## Try it offline

Run from the repository root with an isolated temporary `HOME`:

```sh
(set -e
HOME=$(mktemp -d)
export HOME
trap 'rmdir "$HOME"' EXIT
python3 -m unittest discover -s examples/replay
python3 -m unittest discover -s integrations/exograph/brief_validity
python3 -m integrations.exograph.brief_validity
)
```

The CLI runs five synthetic scenarios (`baseline`,
`grandparent_corrected_elsewhere`, `loss_of_scope`,
`mixed_failures_and_independent`, and `restored_after_review`) and prints only
minimal per-entry JSON diagnostics (fixed status/reason labels, boolean flags,
and numeric counters — never note text, vault names, paths, or checksums).

## Using from the existing workflow

### 1. Gate `workers.assignment_evidence.prepare`

`workers.assignment_evidence.prepare` checks a top handoff note's `Review`
checksum and direct `Document.superseded` entries, but does not inspect
transitive dependencies cited by that note. Gate release with
`brief_validity.check_entry` before calling `prepare`:

```python
from integrations.exograph.brief_validity import (
    HostedClientEvidence, Scope, check_entry, entry_from_assignment_review,
)
from workers.assignment_evidence import prepare

entry = entry_from_assignment_review("handoff:7", review)
scope = Scope(vaults=frozenset({vault}), identity=worker_identity)
verdict = check_entry(entry, HostedClientEvidence(client), scope, now=now)

if verdict.eligible:
    assignment = prepare(
        request, query, vault=vault, document=document,
        catalog=catalog, review=review, now=now,
    ).request
else:
    # Withhold evidence; keep original assignment untouched and log only
    # verdict.diagnostic() (contains no note text or paths).
    assignment = request
```

`entry_from_assignment_review` targets `factory/<owner>/<project>/handoffs.md`
using `review.vault`, `review.checksum`, `review.expires_at`, and
`review.revoked`. Because `review.line` identifies the repository file anchor
rather than a line inside the Exograph note, pass `note_line=...` explicitly if
you want to scope validity to one line of `handoffs.md`.

### 2. Validate a batch of reviewed briefing entries

```python
from integrations.exograph.brief_validity import (
    ApprovedEntry, HostedClientEvidence, NoteRef, Scope, TraversalLimits,
    capture_support, check_entries,
)

scope = Scope(
    vaults=frozenset({"team/sample"}),
    note_prefixes=("briefs", "notes"),
    identity="agent:worker-a",
)
evidence = HostedClientEvidence(client)  # Already-open HostedClient

# Optional at operator review time: capture current support checksums to pin.
# Read-only; never approves or releases an entry by itself.
snapshot = capture_support(NoteRef("team/sample", "briefs/top.md"), evidence, scope)
if snapshot.ok:
    entry = ApprovedEntry(
        entry_id="brief-top",
        target=snapshot.target,
        support_pins=snapshot.support_pins,
    )

# Before releasing a briefing batch to a worker:
report = check_entries(entries, evidence, scope, now=now, limits=TraversalLimits())
eligible = set(report.eligible_ids)
diagnostics = report.summary()  # Safe fixed labels and counts only.
```

- Pass `enabled=False` to skip all I/O and return `status="disabled"` with
  `eligible=False` for every entry.
- Each entry is evaluated independently with its own node/call budget, so a
  stale, cyclic, partial, or inaccessible support chain on one entry never
  blocks unrelated entries in the same batch.
- Evidence remains untrusted data and grants no permissions
  (`EntryResult.permissions == ()`).

### 3. Restoring an entry after operator review

When an ancestor is corrected elsewhere, `check_entries` withholds the entry
with `status="invalidated"`, `reason="support_superseded"`, and
`reapproval_reason="support_replaced_or_retracted"`. Two restoration paths
exist, both requiring explicit operator action:

1. **Update and re-approve the chain:** update the citing note so it cites the
   replacement directly, capture the updated checksums, and issue a fresh
   `ApprovedEntry`.
2. **Re-approve the unchanged top note against the specific replacement:**
   attach an `AcceptedReplacement(superseded=NoteRef(...), replacement=PinnedNote(...))`
   to the re-approved `ApprovedEntry`. The checker still verifies the
   replacement note's scope, exact pinned checksum, completeness, acyclicity,
   and its own dependencies and replacements. If the replacement later changes
   or is itself superseded, the entry is withheld again. Bare retractions with
   no replacement target (`Superseded(line, by=())`) and direct supersession
   of the top note itself cannot be bypassed with `AcceptedReplacement`.

## Distinguishing missing data from negative results

Every withheld entry fails closed (`eligible=False`), while explicitly
separating confirmed invalidation from missing or incomplete data:

| `status` | `evidence` | `reapproval_required` | Meaning |
| --- | --- | --- | --- |
| `eligible` | `complete` | `False` | All checks completed within bounds; target and support are current, acyclic, and in scope |
| `invalidated` | `complete` | `True` | Confirmed negative result with an explicit `reapproval_reason` (`target_changed`, `target_superseded`, `target_line_missing`, `target_inaccessible`, `support_changed`, `support_superseded`, `support_cyclic`, `support_inaccessible`, `out_of_scope`, `review_expired`, `review_revoked`) |
| `indeterminate` | `partial` | `False` | Incomplete evidence (`partial_evidence`, `depth_limit`, `node_limit`, `call_limit`); withheld fail-closed without claiming retraction |
| `indeterminate` | `missing` | `False` | Missing evidence or verification input (`evidence_unavailable`, `authentication_failed`, `missing_clock`); retry when evidence is available |
| `disabled` | `skipped` | `False` | Check turned off (`enabled=False`); no I/O performed |

## Access boundaries and diagnostics hygiene

- `Scope.vaults` (intersected with `Status.vaults` when session status is
  available) and optional `Scope.note_prefixes` are enforced **before** every
  `read_note` and `read_links` call. Out-of-scope dependencies are rejected as
  `out_of_scope` without fetching them.
- When `Scope.identity` is set, `read_status()` must confirm
  `identity_trust == "credential"` and `chain == (scope.identity,)`; otherwise
  no notes are read and every entry returns `indeterminate` /
  `authentication_failed`.
- Links omitting `vault` on a note location fail closed as `partial_evidence`
  rather than guessing a vault.
- `EntryResult.diagnostic()` and `CheckReport.summary()` emit only validated
  `entry_id`, fixed vocabulary codes, booleans, and numeric counters
  (`checked_nodes`, `max_depth_reached`, `failure_depth`, `calls_used`). Note
  text, vault names, note paths, checksums, and raw exception strings never
  appear in diagnostics or `repr()`.

## Limitations

- **Exograph `not_found` ambiguity:** Exograph intentionally returns
  `not_found` for both deleted notes and notes outside a worker's ACL so it
  does not leak existence. Both map to `support_inaccessible` (or
  `target_inaccessible`) without revealing which occurred.
- **Link taxonomy coverage:** Only configured dependency relations
  (`LinkPolicy.dependency_names` / `dependency_kinds`) and replacement
  relations (`replacement_names` / `replacement_kinds` /
  `inverse_replacement_names`) are followed. Prose mentions without typed
  Exograph links or `Document.superseded` entries are not parsed.
- **In-place edits without pins:** If `ApprovedEntry.support_pins` is empty,
  the checker detects supersessions, retractions, cycles, scope loss, and
  partial reads, but cannot detect a silent in-place edit to an ancestor that
  neither marks the note superseded nor adds a replacement link. Use
  `capture_support` at review time to populate `support_pins` when silent
  in-place edits must also invalidate.
- **Non-note dependencies:** Dependency links pointing to a repository location
  (`Location(repo=..., note=None)`) check `Scope.repositories` if configured,
  then fail closed as `partial_evidence` because git commit validity is outside
  this note-graph check.
- **Point-in-time check:** Validity holds only at the moment of the check.
  Re-run at launch or retry; do not cache positive verdicts across time or
  across scope changes.
- **Offline verification only:** Tests cover synthetic in-memory graphs, a
  disposable loopback `FixtureServer` with `HostedClient`, and integration with
  `workers.assignment_evidence`. No live Exograph deployment or paid model is
  contacted.

## Proposed shared interface extensions (not modified here)

To keep shared files unchanged, these extensions are documented locally only:

1. **`workers.assignment_evidence.prepare`** could accept an optional
   `validity: Optional[EntryResult] = None` (or callable gate) so launchers do
   not have to branch outside `prepare`.
   - Sample input: unchanged `DOCUMENT` + `REVIEW` + `EntryResult(status=INVALIDATED, reason="support_superseded", ...)`.
   - Expected output: `Prepared(brief=Brief(Status.OK, ...), request=original_request)` leaving `request.untrusted` untouched.
2. **`integrations.exograph.worker_read.preflight`** could accept an optional
   post-read validator hook receiving `(document, client)` before building the
   worker brief.
   - Sample input: current `handoffs.md` whose grandparent measurement note is
     superseded elsewhere.
   - Expected output: `Result(state="degraded", reason="support_superseded", brief="", continue_task=True)`.
