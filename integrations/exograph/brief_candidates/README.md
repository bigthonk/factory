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
)
```

The [synthetic example](__main__.py) uses the existing exporter in a temporary
directory. A worker streams rows, and an independent check confirms the edit
survived acceptance. The first proposal is pending. Review approves the fix
for the streaming capability on batch exports. Widening it to the whole
project or changing the edit ID gives `pending/review_mismatch`. Reopening
the issue gives `withheld/reopened`. A separate header requirement is proposed
only for batch exports in its own project. The demo prints fixed labels only.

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
No service, deployment, model or real worker was exercised.
