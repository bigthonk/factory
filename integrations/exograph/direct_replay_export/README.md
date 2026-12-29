# Verify a South survey after cleanup

Run from the repository root with Python 3.9+ on POSIX. This offline demo
uses the [direct replay](../../../experiments/direct_replay) synthetic
approval, readings and access snapshots. Each case is an independent
disposable fixture. Only the demo removes its ledger. The last command
in each new home verifies the saved file using a separate receipt on stdin.

```sh
(
  set -eu
  umask 077
  export PYTHONDONTWRITEBYTECODE=1
  for case_name in both-pass both-fail split control
  do
    export HOME="$(mktemp -d)"
    evidence="$(mktemp -d)"
    receipts="$(mktemp -d)"
    ledger="$HOME/survey"
    echo "$case_name"
    python3 -m experiments.direct_replay "$ledger" init
    python3 -m experiments.direct_replay "$ledger" "$case_name"
    python3 -m integrations.exograph.direct_replay_export export "$ledger" "$evidence" > "$receipts/original"
    rm "$ledger"
    rmdir "$HOME"
    export HOME="$(mktemp -d)"
    python3 -m integrations.exograph.direct_replay_export verify "$evidence" < "$receipts/original"
    rm "$receipts/original" "$evidence"/*.json
    rmdir "$HOME" "$receipts" "$evidence"
  done
)
```

| Case | East | West | Tank (unchanged input) | Fresh reader |
| --- | --- | --- | --- | --- |
| both-pass | pass | pass | pass | measured, supported |
| both-fail | fail | fail | pass | measured, refuted |
| split | fail | pass | pass | open |
| control | pass | pass | fail | open |

The CLI uses fixed **demo** grants at ticks 11 and 12. It is only for
these public fixtures. It cannot check a real recipient's current rights.
It exits nonzero on failure. To try a second implementation, keep the
evidence and receipt by omitting the final two cleanup lines. Run the
`verify` command above as a reference and compare the complete JSON report.

## From an authorized dispatcher

1. Follow [proposal intake and direct replay](../../../experiments/direct_replay/README.md#use-after-proposal-intake).
   Retain the original private `Approval` and exact [South request](../../../experiments/proposal_intake/south.json).
   Use the report from `execute`, or `recover` on the same ledger if the
   reply was lost. Never reinitialize or run again to fill a gap.
2. Permit export only within the original audience authorized for raw
   readings. Obtain a fresh `Access` and trusted integer tick **on each
   operation**. Check the recipient, attempt, project grants, readable
   source revisions and exclusive expiries. The adapter's existing
   `_authorized` predicate is shared here to keep those checks identical.
   A public version of that predicate would remove this local dependency.
3. Supply an absolute path to a separate owner-only directory. Save the
   returned receipt in independent trusted storage indexed by the original
   attempt. Keep it and the approval separate from the evidence. Verify
   the retained copy before any cleanup. Keep debit history for scheduling
   even if the reader no longer needs it.

```python
from integrations.exograph.direct_replay_export.evidence import export, verify

if report["status"] in ("measured", "open"):
    ref = (report["result"]["result_refs"][0] if report["status"] == "measured"
           else report["result_ref"])
    receipt = export(ledger, directory, text, ref, approval=original,
                     current=access, now=tick)
    if receipt["status"] == "exported":
        # In the reader, retrieve the trusted receipt and approval independently.
        checked = verify(directory, text, receipt, approval=original,
                         current=fresh_access, now=later_tick)
```

The exporter uses read-only `resolve` and exclusively creates
`<result_ref>.json` with mode 0600. It syncs the file and its directory
before returning a receipt. A matching charge with lost or damaged
readings gives `unresolved` in recovery. Direct resolution of incomplete
evidence, missing files or failed integrity checks gives `incomplete`.
Denied authority gives only `withheld`. None of these statuses supplies
a verdict or restores a spent attempt. Preserve partial files for review.

## Independent read-back

Use the [public demo approval](../../../experiments/direct_replay/__main__.py)
for the example only. No dispatcher history, Exograph binary or retry
adapter is needed. The local format in [evidence.py](evidence.py) uses
compact JSON with sorted keys, ASCII escapes and a final LF for each
hashed line. Reject duplicates, extra fields and noncanonical file bytes.

* Check current authority before reading evidence. Require the pinned
  request bytes (SHA-256 `60d4c09875ad4b94a6c6785f726617d90a2de7b066ab88f4cba1e16b4b3ad842`).
  Match the receipt's `approval_sha256` to the full original approval line,
  including the recipient. The recipient stays out of the artifact.
* Require receipt status `exported`, the original 32-hex `result_ref` and
  `sha256` of the exact evidence bytes. Check file version 1, request hash
  and ID, attempt ID, reference, approval scope, limitations and inputs.
  East and west use the calibrated sounding line. Tank stays unchanged.
* Reproduce the adapter reference from the first 32 hex digits of SHA-256
  over two concatenated lines. The first encodes the object with keys
  `approval` (original approval object), `attempts` (1) and `units` (2).
  The second encodes the exact observation. Neither the debit record nor
  the private ledger is exported.
* Require exactly east, west and tank with pass/fail values. Look up
  the entire compact observation **without LF** in the pinned request's
  `outcome_rules`. Only an exact match returns a v1 result. An unmatched
  complete observation stays `open` with its reference and readings.
  No outcome grants decision approval or operational clearance.

Trust the dispatcher to authenticate grants, serialize revocation and
protect the receipt, approval, files and stable directory ancestors.
Checksums cannot authenticate a writer or detect coordinated replacement
of all trusted inputs. This tests synthetic measurements and local file
handoff only. It does not test power loss, live instruments, concurrent
revocation or an external implementation.

## Does the result still answer today's question?

Run the synthetic comparison from the repository root.

```sh
(
  set -eu
  export HOME="$(mktemp -d)" PYTHONDONTWRITEBYTECODE=1
  trap 'rmdir "$HOME"' EXIT
  python3 -m unittest discover -s integrations/exograph/direct_replay_export -p test_applicability.py -v
)
```

The replay test deletes the producer home and ledger, verifies the receipt,
revises the decision, withdraws access and checks the unchanged decision
again. Each comparison checks both saved files byte for byte.

Use [check](applicability.py) in the private dispatcher after export. It
calls `verify` again for each authorized comparison, even if you verified
the receipt before cleanup. Never pass a cached verdict as proof.

1. At export, retain the reviewed minimum depth in positive integer
   millimetres in an independent trusted index keyed by `receipt["sha256"]`.
   The v1 artifact contains only pass/fail readings. If no original threshold
   was retained, leave the entry absent. You cannot recover it from a pass.
2. Obtain the currently reviewed [Premise](../../../experiments/proposal_intake/README.md#check-a-direct-replay-before-assignment),
   its effective minimum depth and the actual required inputs by run
   together at the trusted tick. For the unchanged synthetic survey these
   are east and west with `calibrated sounding line` and tank with
   `unchanged`. Omit an unavailable control. Supply `unchanged` only if
   you have independently confirmed that the original control still applies.
3. Get fresh `Access` views for the original pins and today's pins for the
   **same recipient and attempt**. Both must cover the cited projects and
   each must include its own readable revisions. Use one snapshot twice
   when identical. Never substitute old permissions to recover a lost pin.
   Keep the entire report inside that audience.

```python
from integrations.exograph.direct_replay_export.applicability import Decision, check

decision = Decision(reviewed_premise, decision_access, minimum_mm, required_inputs)
report = check(directory, receipt, approval=original, current=original_access,
               now=tick, thresholds=retained_minima, decision=decision)
```

Denied access to either set of reviewed sources gives only
`{"status": "withheld"}`. A request that omits a required pin or disagrees
with its readable source records gives `incomplete`. For invalid pins,
diagnostics name only known original refs. For every authorized check, `history`
reports `measured`, `open` or `incomplete` for the original. Only
`applicability="applicable"` includes an `outcome`. For example, with a
synthetic 3000 mm minimum and a verified both-pass result, the tests cover

| Current decision | Applicability | Diagnostic or outcome |
| --- | --- | --- |
| Minimum raised to 3100 mm | changed | `changed` includes `threshold_mm` |
| No tank input | incomplete | `missing` includes `inputs.tank` |
| Revised question text | changed | `changed` includes `question` |
| Unchanged after access is restored | applicable | supported |

Intake validates the fresh request ID, pins, plan and complete prediction
rules. The comparison names changed fields and source refs. A new pinned
revision blocks reuse even when the text looks identical because a digest
cannot explain the edit. Formatting, unrelated readable records and
cost-only edits do not change the measurement. A matching split or failed
control remains `open`. Missing or invalid data gives `incomplete` with
the affected fields in `missing`. Neither implies refutation.

This local interface trusts the dispatcher to bind conditions to each
review, verify the source-to-run mapping and supply fresh snapshots.
It cannot authenticate the threshold index, infer equivalent wording,
rescore depths or detect changes hidden behind identical input labels.
It uses intake's internal `_index` for the same source ambiguity checks.
It grants no approval and has no ledger, instrument or retry capability.

## Offline tests

```sh
(
  set -eu
  export HOME="$(mktemp -d)" PYTHONDONTWRITEBYTECODE=1
  trap 'rmdir "$HOME"' EXIT
  python3 -m unittest discover -s examples/replay
  python3 -m unittest discover -s experiments/proposal_intake
  python3 -m unittest discover -s experiments/direct_replay
  python3 -m unittest discover -s integrations/exograph/direct_replay_export -v
)
```
