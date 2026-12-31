# Review a finding for another task

A saved handoff can help another worker. Should it become part of a future
brief? This offline step scans one authorized project export for independently
verified uses, applies the project's topic rules and prepares private proposals.
The reviewer decides separately about each proposed audience.

Run from the repository root with Python 3.9+ and the standard library.

```sh
(set -e
HOME=$(mktemp -d)
export HOME
trap 'rmdir "$HOME"' EXIT
python3 -m unittest discover -s examples/replay
python3 -m unittest discover -s integrations/exograph/brief_candidates
python3 -m unittest discover -s integrations/exograph/policy
python3 -m unittest discover -s metrics/handoff_audit
python3 -m integrations.exograph.brief_candidates
python3 -m integrations.exograph.brief_candidates.export demo
)
```

The [synthetic example](__main__.py) uses the existing exporter in a temporary
directory. A worker streams rows, and an independent check confirms the edit
survived acceptance. The first proposal is pending. Review approves the fix
for the streaming capability on batch exports. Widening it to the whole
project or changing the edit ID gives `pending/review_mismatch`. Reopening
the issue gives `withheld/reopened`. A separate header requirement is proposed
only for batch exports in its own project. The demo prints fixed labels only.

The [export demo](export.py) extends that same synthetic finding through
review, initial preview diff, local manifest write, idempotent replay,
narrower audience preview, widened scope rejection, revision change,
withdrawal, expiration and cross-project isolation in a temporary directory.

## Export a revision-bound briefing manifest

The default proposal path (`propose` and
`python3 -m integrations.exograph.brief_candidates`) stays unchanged and never
writes a manifest. Once a reviewer approves a proposal, use the explicit local
export command or Python API in [export.py](export.py) to produce a minimal
`brief-manifest-v1` record that a launcher can look up without embedding note
prose in its configuration.

First, have the trusted launcher serialize its local inputs into a private
`brief-export-request-v1` JSON file (store it with mode `0600` in a private
directory; the request file contains private candidate records and review
metadata and must never be committed or shared):

```python
import json, os
from integrations.exograph.brief_candidates.export import serialize_request

payload = serialize_request(
    export_path=export_path, access=access, now=10,
    records=approved_records, support=inventory,
    rules=rules, decisions=latest_reviews,
)
fd = os.open("request.json", os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
with os.fdopen(fd, "w", encoding="utf-8") as stream:
    json.dump(payload, stream)
```

Use a fresh filename for each request. Relative audit paths resolve from
the request directory. Supply a complete review map keyed by evidence digest.
An absent decision in that map means withdrawal. If the store is unavailable
or incomplete, pass `None` instead. Only use public routing labels for
repository, vault, topic and selectors. Pattern screening cannot detect
arbitrary sensitive identifiers.

Then preview or explicitly write the local manifest:

```sh
# Read-only idempotent preview diff (writes nothing):
python3 -m integrations.exograph.brief_candidates.export preview \
  --input request.json --manifest manifest.json

# Optional export-time narrowing (strictly equal or narrower than approved scope;
# scalar selectors such as --issue, --capability, --expires and --narrow-topic
# may each appear at most once):
python3 -m integrations.exograph.brief_candidates.export preview \
  --input request.json --manifest manifest.json \
  --narrow-topic buffer --require batch-export --require nested --expires 15

# Explicit local manifest write (atomic, mode 0600, single-project boundary):
python3 -m integrations.exograph.brief_candidates.export write \
  --input request.json --manifest manifest.json
```

Or call it from the trusted launcher alongside `propose`:

```python
from integrations.exograph.brief_candidates import Scope
from integrations.exograph.brief_candidates.export import export_briefings

# Preview diff only (write_to omitted):
preview = export_briefings(
    path, access=access, now=10, records=approved_records,
    support=inventory, rules=rules, decisions=latest_reviews,
    existing=manifest_path,
    narrow={"buffer": Scope(("batch-export", "nested"), expires=15, capability="streaming")},
)
# Pass write_to=manifest_path only when explicitly applying the local manifest.
```

Each `brief-entry-v1` entry includes only non-prose lookup fields:

- **Project and boundary**: `project`, plus top-level `project`, `repository`,
  `service_digest` and `vault` checked against `Access` on every read/write.
- **Intended audience**: `audience` (`repository`, `topic`, sorted `requires`
  tags, optional mutually exclusive `issue` or `capability`).
- **Stable references**: `references` (`service_digest`, `vault`, `handoff`
  locator, project-scoped `evidence` digest and `record_digest` pinned at use).
- **Approved revision and expiration**: full commit `revision` and exclusive
  expiry minute `expires`.
- **Reviewer evidence**: `review` (`decision: "approve"`, project-scoped
  `reviewer_digest`, `proposal_digest`, `export_digest`, `assessment`,
  `accepted_issue` and `attempt`).

No note prose (`finding`, `rationale`, `uncertainty`, `next_action`), citation
prose, raw reviewer name, raw service URL/hostname or execution permission
(`permissions: ()`) is included in the manifest or diff output.

### Export rules, diffing and exit codes

- **Idempotent preview diff**: `preview` (and `export_briefings` without
  `write_to`) never modifies disk files or live configuration. Re-running with
  unchanged approvals (including at a later non-expired minute) yields
  `changed: false` and byte-identical manifest content.
- **Narrowing vs rejection**: Export-time narrowing may add required tags,
  narrow a project-wide scope to one `capability` or `issue`, or shorten
  `expires`. CLI narrowing flags also cannot widen restrictions already present
  in the serialized request. Narrowing applies to this invocation only.
  Include persistent restrictions in the reviewed rule or every request.
  Widening any field (`widened_scope`) or supplying
  ambiguous/repeated scalar selectors, wildcards, secret-like tags or colliding
  approved candidates for the same topic/evidence (`ambiguous_scope`) is
  rejected with `withheld`.
- **Withdrawn, rejected, expired or stale approvals**: Removing a decision,
  recording a rejection, reaching `now >= expires` or changing the revision
  removes eligibility in the diff (`removed` with per-evidence reason) without
  touching any live configuration.
- **Access boundaries and missing vs negative results**:
  - `ok` (CLI exit `0`): complete evaluation of every handoff with `manifest`
    and `diff`. Any incomplete handoff fails closed as `unknown` rather than
    returning a partial manifest.
  - `withheld` (CLI exit `1`): negative result (`denied`, `fixture`,
    `invalid_repository`, `invalid_vault`, `widened_scope`, `ambiguous_scope`,
    `manifest_scope_mismatch`, `non_opaque_reference`). Preliminary `Access`
    checks (`authorized`, `project`, `repository`, `vault`) reject before
    opening the audit export or any manifest file; cross-project manifest
    checks (`manifest_scope_mismatch`) inspect the target manifest file after
    preliminary access succeeds and before reading the audit export or writing.
  - `unknown` (CLI exit `2`): missing or unusable data (`access_unknown`,
    `inventory_missing`, `unavailable`, `no_linked_handoffs`,
    `support_missing`, `support_incomplete`, `verification_missing`,
    `missing_candidate`, `invalid_decision`, `invalid_manifest`,
    `invalid_request`). Missing data, malformed review entries, or unexplained
    disappearance of an unexpired candidate from the audit never drop existing
    manifest entries or masquerade as a withdrawal.

## Connect the existing workflow

Use this import in the trusted launcher. All inputs other than the note
content come from the operator or independently authenticated observations.
Keep the export, inventory, previews and decisions private.

```python
from integrations.exograph.brief_candidates import Access, Scope, propose

access = Access(authorized, project, repository, server, vault)
rules = {"buffer": Scope(("batch-export",), expires=20, capability="streaming"),
         "header": Scope(("batch-export",), expires=20)}
results = propose(path, access=access, now=10, records=approved_records,
                  support=inventory, rules=rules, decisions=latest_reviews)
```

1. Check authorization for this reviewer, export, repository, service and
   vault before gathering anything. Supply `False` for denial or `None` for
   unknown access. Both skip the file read. Use a fresh, complete
   [audit export](../audit_export/README.md) at `path` for the chosen project.
   Use integer minutes from the same origin throughout. The
   [audit](../../../metrics/handoff_audit/README.md) selects first completed
   acceptances in `[0, now)`, including captures through `now`. Supply a full
   history of landings, reopens and observations. Every relevant action
   needs explicit `superseded: false`. A citation or passing check alone
   cannot establish retention. Use a distinct evidence ID for each version.
2. Pass the complete repository set of currently approved `Located` records
   from [reconciliation](../reconciliation/reader.py) for this service and
   vault. Resolve the latest write approvals and check actual records against
   approved previews. A clipped worker brief is insufficient. Pass `None` if
   the inventory is incomplete. The [handoff policy](../policy/README.md)
   checks the observation against the other records and the current trusted
   `Context`, including source visibility, provenance and exact revision.
   Both sides of explicit disputes and competing findings are withheld.
3. The audit contains opaque names. Keep this **local** join outside it.
   Use `reader.locator(saved)` and `saved.record.author` as the evidence and
   writer before export. At use, pin `sha256(asdict(saved))` with
   [worker_write.record](../worker_write/record.py). Never reconstruct that
   pin from a later record with the same locator. Key the inventory by
   `audit_export.opaque(project, reader.locator(saved))`. Each value is
   `Support(pin, context, control, current, conflicted)`. Resolve those three
   booleans independently for the exact record, including any withdrawals,
   corrections and known conflicts outside this export. Unknown is `None`.
   The fixture project `p0` and synthetic controls cannot qualify. The demo
   models an ordinary project entirely with invented data.
4. Set rules by topic. Each has one to eight distinct tags that must all
   apply, an exclusive expiry minute and optionally either a decimal issue
   or a capability tag. Tags use the policy's topic syntax. With neither
   selector the proposal covers the project subject to its conditions.
   The repository, service, vault and full current commit are fixed. There
   is no cross-project target.
5. Start with `decisions={}`. Show the authenticated reviewer the exact
   `result.preview` JSON and linked assessment in the authorized export.
   Keep the latest `Review(reviewer, "approve", result.digest)` or
   `Review(reviewer, "reject", result.digest)` per exported evidence ID in a
   separate trusted store. Only a current context approver can decide.
   Rebuild with fresh inputs before relying on a decision. The digest covers
   the entire proposal including the approved observation, evidence pin,
   assessment, scope and selected project snapshot. Even an unrelated edit
   in that snapshot requires fresh review. Multiple uses get separate
   proposals and only the matching one can carry the latest approval.

## Limits

`unknown` means missing or unusable data, including no linked handoffs.
`withheld` signals a negative result or exclusion. Neither carries a preview.
Each result gives one reason. Authorization and the complete inventory are
prerequisites for evaluating individual handoffs. Within the audit, a memory
snapshot without an assessment can identify a known exclusion such as a
control. It cannot establish verification or earn a proposal.
`pending` needs review. Even `approved` is a private proposal with empty
permissions. No memory, assignment, review store or issue is changed.
Treat preview content as untrusted data. A future launcher must independently
match the actual task and all conditions and recheck access and dependencies.

This local interface supports worker observations at their exact revision.
It conservatively excludes reopened source issues, even after repair.
It cannot authenticate files or identities, discover omitted corrections,
detect mislabeled controls or verify that a snapshot is complete and current.
It assumes one stable locator per evidence version and one actor per alias.
Exported manifests are local, single-project files with empty permissions;
export never modifies live launcher configuration, never fetches or embeds
note prose, and cannot detect out-of-band deletions or edits unless re-run
with fresh inputs. Explicit `write` serializes local writers on one host using
a private sibling advisory lock file (`fcntl.flock` on POSIX) and re-validates
the destination boundary before atomic replacement; advisory locks do not
coordinate across network filesystems or non-cooperating external writers.
Writing requires POSIX locking. Use regular files inside a trusted private
directory. Preview and write each evaluate one snapshot. The launcher must
supply current inputs on every invocation.
Discard stale requests. Never rely on an old manifest after an incomplete
evaluation or a failed write.
A launcher consuming a manifest must independently verify current access,
commit revision, expiration, and `record_digest` when looking up
`references.handoff`.
No service, deployment, model or real worker was exercised.
