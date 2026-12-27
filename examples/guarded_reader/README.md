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
