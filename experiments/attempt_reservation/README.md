# Keep the register attempt across dispatcher restarts

Run the offline checks from the repository root on POSIX with Python 3.9+.

```sh
(
  set -eu
  export HOME="$(mktemp -d)" PYTHONDONTWRITEBYTECODE=1
  trap 'rmdir "$HOME"' EXIT
  python3 -m unittest discover -s examples/replay
  python3 -m unittest discover -s examples/exograph_retry_executor
  python3 -m unittest discover -s examples/recovered_proposal
  python3 -m unittest discover -s experiments/proposal_intake
  python3 -m unittest discover -s integrations/exograph/trial_closure
  python3 -m unittest discover -s experiments/attempt_reservation -v
)
```

The [tests](test_reservation.py) use the synthetic retry fixture and disposable
homes. Two simultaneous first claims should yield one `bound` and one `held`.
A separate dispatcher exits abruptly after binding, before handoff. Both
replacements should return `held` and leave the original bytes intact.
In the completed case a fresh process binds before the simulated executor
runs and exits after an outage. Its parent recovers the closure using only
the private dispatcher inputs and ledger. The charged trial has no register
attempt ID.

The two-register test starts a dispatcher process for each disposable
register and reopens its ledger after that process exits. Both use the same
synthetic private IDs so an ID comparison alone cannot catch a swap.

| Receipt project | Sequence | Counts | Outcome | Attempts charged / allowed |
| --- | --- | --- | --- | --- |
| Peak | 18 | 1, 2, 2 | supported | 1 / 1 |
| Ash | 48 | 1, 1, 1 | refuted | 1 / 1 |

Crossing the snapshots, revoking Peak's grant or changing a cited line
withholds the preview. Replaying with fresh authority gives the original
lines. The tests compare the ledger, fixture, register bytes and history
before and after replay. Reader reports and grants are simulated locally.

## Dispatcher workflow

1. Set up **one** ledger for all contenders in this register. Choose a new
   absolute file path in a trusted, owner-only directory outside the worktree
   and executor home. Call `initialize(path)` once during provisioning. It
   creates a private file exclusively and raises on failure. Never initialize
   on restart, on a missing file or as a fallback after an error.
2. Follow [proposal intake and release](../proposal_intake/README.md).
   Keep the original private `Approval` independently. Check the complete
   register for existing use and allocate two fresh, distinct 32-character
   lowercase hex IDs for the attempt and `approval.result_ref`. Never accept
   these from the worker or reader. Follow the [register review guide](../../integrations/exograph/trial_closure/README.md#review-the-register)
   to approve the exact scheduled request, three findings in alias order,
   vault, projects, receipt destination, audience and date. Keep that private
   `Profile` with the approval and the same IDs. Before any executor handoff,
   bind both with [reservation.py](reservation.py).

```python
from experiments.attempt_reservation.reservation import bind, initialize, recover_preview

status = bind(path, approval=approval, attempt_id=attempt_id, now=dispatch_tick,
              profile=reviewed)
```

Only `bound` records a new binding. It grants no authority, reserves no
quota and starts nothing. Enforce approval, capacity, repeat history,
ownership and current access separately. On `held`, an interrupted call or
an uncertain handoff, **stop**. Even an identical claim cannot take over.
Reconcile with the trusted dispatcher and actual history before any further
action. Never mint replacement IDs, delete a binding or infer that work
did or did not start.

3. For the independently authorized [retry](../../examples/recovered_proposal),
   retain the original `receipt_for(execution, fixture, report)` at the trusted
   outage boundary, separately from the report. Preserve the private fixture
   and charged history. After successful reconciliation, index the actual
   completion as a release `Result`. Use the original approval, result index
   and receipt on restart. Do not regenerate them from a preview request.
4. Reopen the same path with the original approval and reviewed profile.
   Obtain current private `Access` and an independent `Grant` covering the
   whole register audience and readable set at the same tick. Supply the
   complete reader report and tuple of original `Line` records from that
   authorized snapshot. Replace the hand-built `Handoff` and
   `preview_register` call with

```python
response = recover_preview(path, approval=approval, receipt=receipt,
                           result=record, current=access, now=tick,
                           fixture=fixture, report=report, history=history,
                           profile=reviewed, grant=fresh_grant,
                           records=records, reader=reader_report)
```

The adapter looks up the original attempt by approval ID, checks the
binding and delegates to `preview_register` for fresh release, evidence
and closure checks. Inspect `response["lines"]` only on `preview`. Keep
the whole response inside the authorized exporter.
Only the separate release policy can admit a result reference to a recipient.
Nothing writes a register or expands the audience. Missing evidence, an
expired grant, conflicting IDs or a changed approval give only
`{"status": "withheld"}`. This says nothing about the hypothesis. A verified
retry with counts `[1, 2, 2]` supports duplication and `[1, 1, 1]` refutes it.

## Limits

The private executor still runs the published Quill retry with the original
offer and three `r1` sources. The reviewed profile maps that trial to an
already scheduled request. Its fingerprint joins the private scope at
binding time. A new grant cannot change that mapping. The dispatcher is
responsible for the correspondence, the original result index and the
association of the outage receipt with the reservation. Binding checks the
IDs and profile shape. The preview verifies the actual statements and
current permissions. There is no live reader, grant service or delivery here.

For the dated Quill sample only, omit `profile` at bind time and replace
the last four register arguments to `recover_preview` with
`findings=refs, closures=closed_rows, closed_seq=next_seq` as in the
[sample](../../integrations/exograph/trial_closure/sample.py). Existing
sample bindings retain their original scope and cannot acquire a profile
after dispatch. Never retry a refusal with the sample or a new ledger.

Each row keeps the request ID, attempt, result reference,
project and limits plus fingerprints of the approval ID and scope. Exact
matching includes the original offer text, recipient, expiry, policy and
source revisions. Changing even the offer formatting requires review.
No raw observations, trial history or approval documents are stored here.

This small append-only ledger scans all records under a local `flock` and
syncs writes before returning. It requires a private local filesystem with
working locks and `fsync`, stable trusted ancestors, one intact ledger and
cooperating processes. A torn or corrupt record or duplicate owner blocks
the whole ledger. Checksums cannot detect rollback to a valid prefix or
authenticate an owner. Protect and back up the file with the other private
records. There is no distributed locking, automatic repair, lease transfer
or transaction with the executor, permission reader or register. The
dispatcher must still supply trustworthy approvals, clock, history, receipt
and current snapshots and serialize external changes.
