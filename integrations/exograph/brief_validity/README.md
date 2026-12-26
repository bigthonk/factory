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
minimal per-entry JSON diagnostics (opaque `entry_id`, fixed status/reason
labels, boolean flags, and numeric counters — never note text, vault names,
paths, or checksums).

## Using from the existing workflow

### 1. Gate `workers.assignment_evidence.prepare`

`workers.assignment_evidence.prepare` checks a top handoff note's `Review`
checksum and direct `Document.superseded` entries, but does not inspect
transitive dependencies cited by that note. At operator review time, capture
the current support pins and edges alongside the `Review`; at launch time,
pass those pins and edges into `entry_from_assignment_review` and gate
`prepare` with `check_entry`:

```python
from integrations.exograph.brief_validity import (
    HostedClientEvidence, NoteRef, Scope, capture_support, check_entry,
    entry_from_assignment_review,
)
from integrations.exograph.worker_read.snapshot import note_path
from workers.assignment_evidence import prepare

scope = Scope(vaults=frozenset({vault}), identity=worker_identity)
evidence = HostedClientEvidence(client)

# At operator review time (persist pins and edges alongside `review`):
snapshot = capture_support(NoteRef(vault, note_path(review.repository)), evidence, scope)
if not snapshot.ok:
    raise RuntimeError(f"cannot approve incomplete support: {snapshot.reason}")
reviewed_pins = snapshot.support_pins
reviewed_edges = snapshot.support_edges

# At worker launch time:
entry = entry_from_assignment_review(
    "handoff-7",
    review,
    support_pins=reviewed_pins,
    support_edges=reviewed_edges,
)
verdict = check_entry(entry, evidence, scope, now=now)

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
`review.revoked`. Passing `support_pins` and `support_edges` captured at review
time ensures silent in-place ancestor edits and deleted citations invalidate
the entry as well as explicit retractions/supersessions. Omitting them falls
back to unpinned traversal (which still catches retractions, supersessions,
cycles, scope loss, and partial reads, but not silent in-place edits). Because
`review.line` identifies the repository file anchor rather than a line inside
the Exograph note, pass `note_line=...` explicitly if you want to scope
validity to one line of `handoffs.md`.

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

# Optional at operator review time: capture current support checksums and edges
# (including line scopes) to pin. Read-only; never approves or releases an entry.
entries = []
snapshot = capture_support(NoteRef("team/sample", "briefs/top.md"), evidence, scope)
if snapshot.ok:
    entries.append(
        ApprovedEntry(
            entry_id="brief-top",
            target=snapshot.target,
            support_pins=snapshot.support_pins,
            support_edges=snapshot.support_edges,
        )
    )
else:
    # Capture did not complete cleanly (snapshot.status / snapshot.reason);
    # do not approve until current scoped support is complete and un-superseded.
    ...

# Before releasing a briefing batch to a worker:
report = check_entries(entries, evidence, scope, now=now, limits=TraversalLimits())
eligible = set(report.eligible_ids)
diagnostics = report.summary()  # Opaque IDs, fixed labels, and counts only.
```

- Pass `enabled=False` to skip all I/O and return `status="disabled"` with
  `eligible=False` for every entry.
- `support_pins=None` (default) skips pin-set comparison while still traversing
  dependencies for replacements, cycles, scope, and completeness.
  `support_pins=()` pins an explicitly empty support set so any newly added
  dependency invalidates the entry (`support_changed`). `support_edges`
  similarly distinguishes `None` (unpinned) from `()` (explicitly zero edges)
  and detects line-scope shifts even when note checksums are unchanged.
- Each entry is evaluated independently with its own node, call, depth, and
  edge-visit budgets (`TraversalLimits`), so stale, cyclic, partial, malformed,
  or inaccessible support on one entry never blocks unrelated entries in the
  same batch.
- Evidence remains untrusted data and grants no permissions
  (`EntryResult.permissions == ()`).

### 3. Restoring an entry after operator review

When an ancestor is corrected elsewhere, `check_entries` withholds the entry
with `status="invalidated"`, `reason="support_superseded"`, and
`reapproval_reason="support_replaced_or_retracted"`. Two restoration paths
exist, both requiring explicit operator action:

1. **Update and re-approve the chain:** update the citing note so it cites the
   replacement directly, capture the updated checksums and edges, and issue a
   fresh `ApprovedEntry`.
2. **Re-approve the unchanged top note against the specific replacement:**
   attach an `AcceptedReplacement(superseded=NoteRef(...), replacement=PinnedNote(...))`
   to the re-approved `ApprovedEntry` (and re-run `capture_support(..., accepted_replacements=...)`
   to pin the updated `support_pins` and `support_edges`, which record both
   dependency and replacement relationships with their endpoint scopes). The
   checker requires the approval to cover the exact superseded line/scope,
   requires every accepted replacement and captured replacement relationship to
   remain observable and verified (if a correction or one of its superseded
   lines disappears, shifts scope, or loses visibility, the entry is invalidated
   as `support_changed`), and traverses the replacement note itself for scope,
   exact pinned checksum, completeness, acyclicity, and its own dependencies
   and replacements. Bare retractions with no replacement target
   (`Superseded(line, by=())`) and direct supersession of the top note itself
   cannot be bypassed with `AcceptedReplacement`.

## Distinguishing missing data from negative results

Every withheld entry fails closed (`eligible=False`), while explicitly
separating confirmed invalidation from missing or incomplete data:

| `status` | `evidence` | `reapproval_required` | Meaning |
| --- | --- | --- | --- |
| `eligible` | `complete` | `False` | All checks completed within bounds; target and support are current, acyclic, and in scope |
| `invalidated` | `complete` | `True` | Confirmed negative result with an explicit `reapproval_reason` (`target_changed`, `target_superseded`, `target_line_missing`, `target_inaccessible`, `support_changed`, `support_superseded`, `support_cyclic`, `support_inaccessible`, `out_of_scope`, `review_expired`, `review_revoked`) |
| `indeterminate` | `partial` | `False` | Incomplete evidence or bound hit (`partial_evidence`, `depth_limit`, `node_limit`, `call_limit`, `traversal_limit`); withheld fail-closed without claiming retraction |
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
- Links with missing or invalid vaults/paths, non-incident endpoints on a
  depth-1 page, conflicting `kind` and `name` classifications (including
  contradictory replacement directions), unexpected depths (`!= 1`), mixed
  `note` and `repo` fields, non-boolean completeness flags, or oversized pages
  (`len(links) > page_limit`) fail closed as `partial_evidence` or
  `evidence_unavailable` without falsely marking them as confirmed retractions.
  Raw supersession entries and links are bounded by `max_edge_visits` before
  materialization and sorting (`traversal_limit`).
- Local review revocation/expiry checks run before shared session status, and
  definitive document-level bare retractions/top-note supersessions are checked
  before fetching links, so an outage does not mask an already confirmed
  invalidation.
- `entry_id` is a caller-supplied opaque label restricted to
  `[A-Za-z0-9][A-Za-z0-9_-]{0,63}` (excluding `/`, `.`, `:`, `@`, whitespace,
  and 32–64 char hex digests) and echoed in diagnostics; callers must still
  avoid encoding sensitive words in `entry_id`. Note text, vault names, note
  paths, checksums, and raw exception strings never appear in diagnostics or
  `repr()` of quiet model types.

## Limitations

- **Exograph `not_found` ambiguity:** Exograph intentionally returns
  `not_found` for both deleted notes and notes outside a worker's ACL so it
  does not leak existence. Both map to `support_inaccessible` (or
  `target_inaccessible`) without revealing which occurred.
- **Line-ID verification over `HostedClient`:** `HostedClient.read(note=...)`
  returns raw note text without a per-line `line_id` map. Entries or
  dependencies pinning `line_id` fail closed as `indeterminate` /
  `partial_evidence` unless the `EvidenceSource` implements
  `resolve_line_id(vault, note, line_id)` or the document is a single-line note
  whose `Document.location.lines == (1, 1)` and `Document.location.line_id`
  match directly (with no contradicting resolver).
- **Link taxonomy coverage:** Both `Link.kind` and `Link.name` are checked
  against `LinkPolicy` (`dependency_names`, `dependency_kinds`,
  `replacement_names`, `replacement_kinds`, `inverse_replacement_names`), and
  conflicting classifications fail closed. Prose mentions without typed
  Exograph links or `Document.superseded` entries are not parsed.
- **In-place edits and edge shifts without pins:** If `ApprovedEntry.support_pins`
  and `support_edges` are `None`, the checker detects supersessions,
  retractions, cycles, scope loss, and partial reads, but cannot detect a
  silent in-place edit or external citation-line move that leaves no
  supersession marker. Use `capture_support` at review time to populate both
  `support_pins` and `support_edges`.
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
