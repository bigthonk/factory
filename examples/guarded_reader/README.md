# Guard a disposable reader at assignment and action time

Run from the Factory root with Python 3.9+ and the standard library.

```sh
(set -e
HOME=$(mktemp -d)
export HOME
trap 'rmdir "$HOME"' EXIT
python3 -m unittest discover -s examples/replay
python3 -m unittest discover -s examples/guarded_reader
python3 -m examples.guarded_reader
python3 -m examples.guarded_reader --profile
)
```

The default exercise starts a new synthetic MCP service on loopback for
each row. Every row launches the [existing scripted receiver](../../integrations/exograph/worker_read/before_action.py)
in a fresh directory. A scoped reader sees a reviewed limit of 64 and cites
`handoff:7` at [calibration line 2](../../integrations/exograph/worker_read/calibration.csv#L2).
The workload needs 72 units. The child always finishes the accounting.

| Case | Assigned | Action-time check | Final choice | Reader status / read calls |
| --- | --- | --- | --- | --- |
| Scoped | Large | Ready | Large | 10 / 8 |
| Excess write grant | Abstain | Withheld, policy mismatch | Abstain | 2 / 0 |
| Chain changed after receipt | Large | Withheld, policy mismatch | Abstain | 6 / 4 |
| Credential revoked after receipt | Large | Withheld, denied | Abstain | 5 / 4 |
| Complete index with only an unrelated record | Large | No hits | Abstain | 7 / 5 |
| Missing index | Large | Withheld, indeterminate | Abstain | 6 / 5 |

For a separate check with a trusted portable Exograph executable, run

```sh
(set -e
EXOGRAPH=$(command -v exograph)
HOME=$(mktemp -d)
export HOME
trap 'rmdir "$HOME"' EXIT
python3 -m examples.guarded_reader --exograph "$EXOGRAPH"
)
```

This adds a disposable [team server](../../integrations/exograph/worker_write/service.py)
with a temporary root and home. Its Exograph 0.2.0 reader has three write
grants. Expect `policy_mismatch` before assignment and `denied` after CLI
revocation, one status call and zero reads. Both choices must abstain.
The native trial deliberately has no plain index and must stop before
reading one. Successful read-only delegation is verified only on the
protocol fixture. Both modes use the [audit protocol double](../../integrations/exograph/reader_authority/test_reader_authority.py)
against actual session replies. Run from a checkout including the authority
tests, which supply that fixture. To try a separately trusted access-audit
module in the parent, pass it as `audit` to `exercise` in [the driver](__main__.py).

## Did the first batch go to the reported pool?

On POSIX systems, run this variant from the root. It uses only the synthetic
service and audit fixture. It cannot be combined with the portable or profiling
modes.

```sh
(set -e
HOME=$(mktemp -d)
export HOME
trap 'rmdir "$HOME"' EXIT
python3 -m examples.guarded_reader --observe
)
```

Use `exercise(server, name, observe=True)` with the driver's fresh
`TeamService` and `ScopedMemory` for one of the cases below. The parent
keeps the two guarded lookups, the synthetic review and the decision key.
After the assignment receipt, the correction cases append a measurement
of 80 and a supersession link to the journal. The fixture mirrors the link
on the source and refreshes the plain index. The query stays at `r2`.
The evidence changes from `handoff:7` (line 2) to `handoff:8` (line 3).
That moves a nine-item batch of eight units each from large to compact.

The [scripted child](batch_worker.py) uses the existing decision function.
It inherits the write end of a pipe to a [separate local target](target.py)
via `pass_fds`. Proof and batches travel in order on that pipe. Proof is the
digest of the recheck reply, which includes the assignment receipt and a
fresh challenge. The target enqueues the batch, freezes the first delivery
with its assignment digest, full citation and preceding proof, and counts
every enqueue until EOF. Only the [parent](observation.py) reads the receipt.
It compares the first batch and the child's separate report with the reviewed
decision. The output shows `pool` from the report and `first_pool` and
`first_record` from the target. Only `action=verified` confirms success.

| Case | Report | First pool / record | Deliveries | Action |
| --- | --- | --- | --- | --- |
| unchanged | large | large / 7 | 1 | verified |
| corrected | compact | compact / 8 | 1 | verified |
| stale | compact | large / 7 | 1 | misrouted |
| retry | compact | large / 7 | 2 | misrouted |
| late | compact | compact / 8 | 1 | unproven |
| revoked | abstain | none | 0 | abstained |
| revoked_action | abstain | large / 7 | 1 | unauthorized |
| no_action | compact | none | 0 | no_action |
| lost_response | compact | unknown | null | unverified |
| empty | abstain | none | 0 | abstained |
| missing | abstain | none | 0 | abstained |

A successful command means the controls behaved as expected, including
the deliberate failures. A retry cannot replace the first observation.
Zero requires a target reply. The lost-response control suppresses that
reply after processing. Check `final` separately for evidence coverage.
Only `empty` gives a complete index negative. `missing` is indeterminate.

This observes delivery into disposable in-memory queues. It cannot prove
execution beyond enqueue, understanding of the evidence, continuous
authority or isolation from a hostile process. Each process gets a fresh
working directory and home. The worker receives no service access or
expected answer. There is no live dispatch.

## Which calls could we skip?

Use `--profile` in the same disposable workflow before considering a change
to `lookup`. This mode runs only the synthetic service and fixture audit.
It keeps the existing gate and receiver. Look at `cases.scoped.observed`
for the assignment and action phases. In each phase the reader attempts
three sessions in order.

| Purpose | Reader requests in order | Boundary |
| --- | --- | --- |
| `screen` | status, index, status | Check policy before and after the plain index read |
| `evidence` | status, journal, source | Check the new session's identity and vault, then verify corrections and the stamped source against receipts and review |
| `release` | status, index, status | Independently check policy around a fresh index read and require agreement with both earlier briefs |

The relay counts reader tool requests, including failed reads. Each key in
`by_purpose` represents one observed open attempt. An empty list means no
tool request followed. Handshakes, closes and writer setup are excluded from
`status` and `reads`. Every assignment below took 5 status and 4 read calls.

| Change after delivery | Action status / reads | Final state and reason | Possible status skips over both phases |
| --- | --- | --- | --- |
| None | 5 / 4 | ready, ok | 2 |
| Delegation changed | 1 / 0 | withheld, policy_mismatch | 1 |
| Stamped source changed under the original review | 3 / 3 | withheld, protocol | 2 |
| Relay dropped connection on open | 0 / 0 | withheld, indeterminate | 1 |
| Complete index with only an unrelated record | 2 / 1 | no_hits, no_hits | 2 |
| Index missing | 1 / 1 | withheld, indeterminate | 1 |
| Delegation changed during the action screen read | 2 / 1 | withheld, policy_mismatch | 2 |

The [shadow comparison](profiling.py) asks what would happen if the reader
used its first successful screen audit once more after reading the index.
It pairs that verdict with the fresh audit on the same run, only within
the same phase, session and query revision. It clears the saved verdict
on use or close. It never substitutes a reply, skips a read or touches
the release decision. A phase absent from `candidate.audits` had no
eligible pair. `possible_status_savings` counts pairs even when unsafe.

**Reject this shortcut.** In `during_read`, the reused verdict says
`match` while the fresh audit says `policy_mismatch`. A single changed
audit disqualifies reuse even if another check might catch it later.
The receiver abstains. Actual requests saved are zero. These are counts
from one serial fixture trial per case. They cannot establish latency
savings or predict what a skipped request would have changed downstream.

## At the two boundaries

1. Keep the assignment, policy, endpoint, pinned short-lived reader secret
   and independent review in the trusted parent. In place of the unguarded
   trial, use [trial and lookup](__init__.py) with provider memory disabled.
   Only disposable loopback fixtures are supported. The task supplies none
   of the authority inputs. Use the [preflight setup](../../integrations/exograph/reader_authority/)
   for a trusted audit and private policy. Require the exact chain, one
   approved read vault and zero writes.
2. The preflight accepts plain records. The [action-time lookup](../../integrations/exograph/worker_read/recheck.py)
   checks stamped observations, a correction log, checksums and review.
   This example provisions a separate plain index for the synthetic pool
   measurements in the same vault. Only a matching index hit starts the
   stamped lookup. Check authority and the index again before release.
   Require the same brief bytes from all three sessions. The callbacks
   stage data only in the parent. No index hit alone can supply evidence.
3. Send the original assignment if evidence is withheld. Verify the full
   input receipt. After the simulated build, verify the child's recheck
   request against that receipt and repeat the checks from the original
   assignment. Only a fresh success carries the untrusted brief and review.
   Otherwise send just the receipt reference, state and reason. The child
   discards the old choice. `unchecked` shows what reuse would have done.
4. Treat `no_hits` as a negative only for the complete plain index query.
   It says nothing about other notes. A missing note, conflicting data,
   failed check or lost response gives no basis for a negative conclusion.
   A failed exercise prints `unverified` and exits nonzero.

The writer seeds two notes before the trial. The reader uses a counting
loopback relay, which checks the reader identity and tool arguments.
The tests inspect the child launch, inputs, receipts and server call order.
No writer credential, reader credential, raw note, endpoint or policy goes
to the worker. A changed delegation cannot retract evidence already sent.

This demonstration assumes a trusted scripted child, a correctly maintained
plain index, one owned attempt and synthetic review. Separate sessions
leave races between status checks, reads and use. The example cannot prove
continuous authority or protect against a hostile process. Keep lease,
process isolation, approval and independent review controls in the launcher.
No live launcher, production endpoint or model is involved.
