# Preview a recovered retry closure

Run from the repository root with Python 3.9+ on POSIX.

```sh
python3 -m unittest discover -s examples/replay
python3 -m unittest discover -s integrations/exograph/trial_closure -v
python3 -m integrations.exograph.trial_closure.sample
```

The [sample](sample.py) simulates a lost cleanup reply with the existing
offline executor fixture in a disposable home. It prints a **local preview**
for the authorized dispatcher. Replaying the preview reads the fixture
again without changing the history, spending an attempt or writing a vault.
The sample sets up a new independent synthetic trial on each invocation.

## From the dispatcher

1. Before dispatch, reserve the original attempt ID and the result reference
   (each 32 lowercase hex digits). Keep the attempt ID with the private
   [release approval](../../../experiments/proposal_intake/README.md#before-returning-a-measurement).
   The Factory trial has a request ID only. This local reservation supplies
   the register identity. Never assign one retroactively, reuse one or take
   either ID from the recipient.
2. Follow [recovery](../../../examples/recovered_proposal) for the original
   `RETRY` operation. At the trusted outage boundary retain
   `Handoff(attempt_id, approval, receipt_for(execution, fixture, report))`
   as a unit. Here `execution` is the executor approval with the same policy.
   Keep this record independent of the report. After successful reconciliation,
   index the actual completed history row as the private release `Result`.
3. Obtain a fresh independent recipient `Access` and current tick. Check the
   complete, authorized register snapshot. Verify the three original findings
   in alias order against the sample below. Supply their full references as a
   tuple and every raw `[closed]` JSON object as a list, including manual
   closures. Use `[]` only for a register known to have no closures. An
   existing request must already match the exact scheduled line. Stop on
   missing, conflicting or unreadable history. Supply the next event sequence
   after all findings and prior closures (9 in the eight-event sample).

```python
from integrations.exograph.trial_closure.preview import Handoff, preview

response = preview(handoff, result=record, current=access, now=tick,
                   history=history, fixture=fixture, report=report,
                   findings=refs, closures=closed_rows, closed_seq=9)
```

The adapter calls `release` on every preview before recovering against a copy
of the private history. A missing grant, changed premise, unmeasured attempt,
invalid fixture or reused ID gives only `{"status": "withheld"}`. This gives
no verdict and never restores a charge. Keep the original report, receipt,
approval and evidence private. The preview stays with the authorized exporter.
The recipient release permits returning the opaque reference alone. Sharing
any additional fields with a vault audience requires separate authorization
and a fresh check of every reader's access.

## Compare with the reader

This adapter targets the [public recovery fixture](https://github.com/bigthonk/exograph/blob/1a75e47499173657a382ac50b988aa8ad31c5d32/examples/exploration/test_recovery.py).
Only the published `org` sample is supported. Its Quill, Atlas and Loft
findings have sequences 1, 2 and 3, trigger `retry_after_ack_loss` and
symptom `duplicate_save`. The lines use the sample date 2026-03-20.
Use the unchanged Python `json.dumps` serialization of each nested payload
with the [dated statement format](https://github.com/bigthonk/exograph/blob/1a75e47499173657a382ac50b988aa8ad31c5d32/examples/exploration/README.md#recover-a-retry-trial-on-another-machine).
Changing the date, spacing, field order or destination changes line IDs.

| Local field | Proposed register content |
| --- | --- |
| `request` | The scheduled history request with original ID and resolved evidence refs. Compare with the existing line without duplicating it. |
| `receipt` | Quill project receipt pointing to that request. Quill is the approved destination here. The published test uses Atlas. |
| `closed` | History closure citing the receipt and carrying the v1 result with the original reserved reference. |

Scope and budget are for local review only. The executor verifies one first
save before retry, counts physical writes excluding setup after retry and
checks unchanged storage across rebuild. Recovery recounts the rebuilt
note. Thus `[1, 2, 2]` supports duplication and a verified `[1, 1, 1]` refutes
it for this retry. The read-first and file-create controls cannot close it.

This assumes a trusted serial dispatcher, intact reservation and result
index, complete snapshot, trusted clock and no concurrent changes. The
preview cannot authenticate the inputs, detect omitted records, lock the
register or deliver anything. It exports no raw write evidence. A different
fixture, date, destination or audience needs independent review.
