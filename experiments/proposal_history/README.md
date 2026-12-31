# Keep the Quill retry history across restarts

Run from the repository root on POSIX with Python 3.9 or newer. The tests
use the [published synthetic offer](../proposal_intake/retry.json), fresh
Python processes and disposable homes. Everything runs offline.

```sh
(
  set -eu
  export HOME="$(mktemp -d)" PYTHONDONTWRITEBYTECODE=1
  trap 'rmdir "$HOME"' EXIT
  python3 -m unittest discover -s examples/replay
  python3 -m unittest discover -s scheduling/exploration
  python3 -m unittest discover -s experiments/proposal_intake
  python3 -m unittest discover -s experiments/repeat_guard
  python3 -m unittest discover -s examples/proposal_roundtrip
  python3 -m unittest discover -s experiments/proposal_history -v
)
```

The [process tests](test_history.py) count calls at the file executor.

| Step in a shared history | Status | Cumulative executions |
| --- | --- | --- |
| Two authorized contenders released together | measured and equivalent | 1 |
| Restart with a new ID and equivalent wording | equivalent | 1 |
| Change the Loft revision and ID without fresh approval | approval_required | 1 |
| Approve that exact follow-up | measured | 2 |
| Offer a third revision with approval | review | 2 |

Two separate crash tests exit abruptly after the claim. One exits before
running the experiment (zero executions). The other exits after file
readback (one execution). Restart holds both. Only the second test has a
separately retained recording to reconcile.

## Use inside the trusted dispatcher

1. Provision one absolute path in a stable, owner-only local directory
   outside the checkout. Call `initialize(path)` **once** for known empty
   history. Provisioning raises on an unsafe path or any creation error,
   including an existing file. Keep the same mode-0600 file for every
   contender and restart.
   Never initialize on a missing file, migrate by silently discarding
   prior trials or mix these calls with a separate in-memory dispatcher.
2. Follow [intake](../proposal_intake) for the trusted reviewed `Premise`,
   fresh readable sources and policy. Replace the serial
   [round-trip](../../examples/proposal_roundtrip) call with the following.
   In this synthetic example the published premise stands in for independent
   approval. In use, pass the separately authorized copy of the exact
   premise as `approval`, or omit it to withhold execution. Never construct
   approval from the incoming offer.

```python
from experiments.proposal_history.history import initialize, recover, run
from experiments.proposal_intake.__main__ import OFFER, POLICY, PREMISE, SOURCES

# During initial provisioning only, with a trusted path supplied by the caller
initialize(path)
inputs = dict(premise=PREMISE, current=SOURCES, policy=POLICY)
report = run(path, OFFER, **inputs, approval=PREMISE)

# In a later process, supply the original premise and refresh current and policy
record = recover(path, **inputs)
```

3. A stale premise yields `changed`. Review the new evidence independently,
   assign a fresh request ID and obtain new approval. Only the
   [guard](../repeat_guard) decisions `new` and `repeat` can reach the file
   fixture. The guard allows one material follow-up. A rewording alone
   stays `equivalent`. Rebinding a ref to another project or changing a
   decision revision requires review.
4. Keep reports, history and recovery inside the original authorized
   audience. Only `recover` with status `verified` supplies the reconstructed
   `trial` and `artifact` for the exact original premise, including its
   raw proposal text and ordered source bindings. The fresh `current`
   snapshot may use any order. The trial contains
   the candidate envelope and the file-specific outcome. Use the separate
   [release checks](../proposal_intake/README.md#before-returning-a-measurement)
   before sharing even a result reference.

## Recovery and limits

The [adapter](history.py) holds an exclusive local lock across replay,
claim, execution and completion. It syncs the premise and canonical
candidate before calling the unchanged example. The published limits are
one attempt, 60 seconds per attempt, 360 seconds total, two simulated
units per attempt and total, and zero spend. The history version fixes
Quill, the duplicate-after-retry hypothesis, model-1 and the exclusive
file fixture. On replay it rechecks the original candidate and interprets
the saved IDs with `reuse` against `FILE_CREATE`. A single save refutes
duplication only in that scope. Two saves support it.

An outage or interrupted call can leave a `pending` claim. Stop and check
the actual attempt. If completion storage fails after measurement,
`run` returns `review` with a private `recording` for reconciliation.
Retain it and call `recover(path, **inputs)` first. A failed sync can
leave a readable completion, which recovery verifies and syncs again.
Only for `pending`, pass that recording or an independently retained
trusted copy to `recover(path, **inputs, recording=artifact)` with fresh
authority to verify and append it once. Without evidence, keep the
claim held indefinitely. There is no timeout, takeover or retry on restart.
Missing inputs, access denial, damaged history and unverified recordings
give no verdict. Never infer a negative result from silence.

This assumes cooperating processes, working local `flock` and `fsync`,
trusted ancestors and a complete ledger. Checksums detect accidental
damage but cannot authenticate a recording or detect rollback to a valid
prefix. Protect and back up the ledger. A torn line, unavailable history
or a policy too narrow to validate earlier claims requires manual review.
The dispatcher must authenticate inputs and serialize permission changes.
The tests cover process exits only. They do not simulate power loss,
distributed writers, real deadlines, billing, provider calls or scheduling.
