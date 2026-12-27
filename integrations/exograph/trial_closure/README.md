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
3. Obtain a fresh independent recipient `Access` and current tick. For a
   reviewed register use [preview_register](preview.py) as follows. The
   existing `preview` entry point is only for the explicit dated Quill
   sample. Never retry a refusal with the sample.

## Review the register

Keep the private executor approval unchanged. That executor still charges
the published Quill retry with source aliases `a1`, `b1`, `c1`. A separate
review maps each alias to an original register finding and authorizes
the receipt destination. This does not let a caller retarget the private
trial, change its question or release it to a different recipient.

1. Keep a trusted [Profile](register.py) with the reservation. Include the
   approval ID, attempt and result IDs, exact audience (a frozen set including
   the recipient), vault, frozen project set, receipt project and ISO date
   for the proposed lines. Pin the three full finding references in alias
   order and the exact already scheduled request reference. Verify this
   mapping against the plan before accepting it. The reviewer is responsible
   for the correspondence between private sources and public projects.
   The scheduled request must keep the [original offer's](../../../experiments/proposal_intake/retry.json)
   ID and every other field except `evidence_refs`. Replace only those
   aliases with the reviewed full references. Scheduling a fresh reader
   candidate would give the request a different ID derived from the new
   references, so this adapter would withhold the existing trial.
2. Use the [published reader](https://github.com/bigthonk/exograph/blob/1a75e47499173657a382ac50b988aa8ad31c5d32/examples/exploration/README.md#recover-a-retry-trial-on-another-machine)
   with both topics (`writes` and `search`) on the same authorized snapshot.
   Require complete coverage. Retain each original physical entry in note
   order, including the scope and project markers, history and receipts.
   Pair each indexed full reference (`vault/exploration/project.md#^line_id`)
   with its exact UTF-8 Markdown text including `- ` and excluding LF. The
   summary alone cannot supply these inputs. Never reserialize a source
   object to reconstruct a missing line.
3. Independently recheck permission to share the specific receipt and
   closure with **every** member of the actual vault audience. Obtain a
   `Grant` for the exact reviewed profile and the complete frozen set of
   currently readable line references from that check. Use the same trusted
   tick as `Access` and the earliest exclusive expiry across grants. Omit
   the grant on any uncertainty. Never infer permission from the register,
   the old approval, a successful read or a matching hash.

```python
from integrations.exograph.trial_closure.preview import preview_register
from integrations.exograph.trial_closure.register import Line

records = tuple(Line(ref, quote) for ref, quote in verified_entries)
response = preview_register(
    handoff, result=record, current=access, now=tick, history=history,
    fixture=fixture, report=report, profile=reviewed, grant=fresh_grant,
    records=records, reader=reader_report)
```

The adapter checks the original statement hashes, dated scope, request,
findings and prior IDs. It chooses one past the greatest finding or closure
sequence. It checks the exact private policy and sources, calls `release`
and repeats recovery on a copy of history. It makes no grant, write or
delivery. Keep the preview, approval and raw evidence private. Release
alone permits returning only the opaque reference.

* `preview` retains the decoded request, receipt and closure, scope and
  budget for inspection. The request already exists. For comparison use
  `lines["receipt"]` in the reviewed destination and `lines["closed"]` in
  history, both in the reviewed vault. These are the exact proposed lines.
  Reordering fields or changing whitespace in the receipt breaks its citation.
* `withheld` gives no verdict and never restores a charge. Missing access,
  incomplete evidence, malformed JSON, duplicate keys, stale or conflicting
  records and ID reuse require reconciliation. Only verified counts can
  support duplication (`[1, 2, 2]`) or refute it (`[1, 1, 1]`) for this retry.

This subset accepts direct dated statements and three original
`retry_after_ack_loss duplicate_save` findings in distinct projects.
Copies, extra retry findings (including contrary `single_save` reports),
changed private policies, unresolved history and other trials need
separate review. Supply the reader's ASCII project
names and a date no earlier than the snapshot and no later than today.
The adapter trusts the serial dispatcher, authority, clock and complete
reader view. It cannot authenticate them, detect consistent omissions,
lock the register, detect concurrent revocation or ensure a later reader
will see new lines. Recheck before any separately authorized sharing.

## Dated sample compatibility

The original 2026-03-20 Quill example still uses the three sample references
and sequence 9 after eight events. Its fixture has no prior closures.
Use it only with the synthetic inputs from [sample.py](sample.py).

```python
from integrations.exograph.trial_closure.sample import sample, preview

with sample() as args:
    response = preview(**args)
```

## Optional comparison with the published reader

Use a trusted local copy of the linked revision and Exograph 0.2.0 on
Linux. Set `reader` to the checkout root. Only this synthetic
[comparison](verify_reader.py) uses the upstream test harness to stage
notes in temporary homes. It checks the pending request, copies just the
notes, discards the writer and invokes the reader in another process.
The default tests pin the exact references and counts measured by this
reader. They can catch changes to the staged statements without external
dependencies. A fresh reader run requires the harness and binary.

```sh
(
  set -eu
  binary="$(command -v exograph)"
  export HOME="$(mktemp -d)" PYTHONDONTWRITEBYTECODE=1
  trap 'rmdir "$HOME"' EXIT
  python3 -m integrations.exograph.trial_closure.verify_reader \
    --reader "$reader/examples/exploration" --binary "$binary"
)
```

Both fixtures include UTF-8 text and non-breaking spaces in cited findings.
The second request uses sorted keys and compact JSON. Each new home should
recover the original IDs, one prior result and zero candidates.

| Statement date | Receipt project | Closure sequence | Counts | Outcome |
| --- | --- | --- | --- | --- |
| 2025-05-07 | Peak | 18 | 1, 2, 2 | supported |
| 2026-02-17 | Ash | 48 | 1, 1, 1 | refuted |
