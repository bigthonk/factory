# Recover one charged note experiment

When a worker loses its cleanup reply, the [executor](../exograph_retry_executor)
can leave a verified note beside an outage. Before considering a new offer,
give the [repeat guard](../../experiments/repeat_guard) the recovered result
for that same request.

## Try the handoff

Run from the repository root on POSIX with Python 3.9+. The tests launch a
synthetic local CLI in disposable homes. No account or installation is needed.

```sh
python3 -m unittest discover -s examples/replay
python3 -m unittest discover -s examples/recovered_proposal -v
```

[The demonstration](verify.py) starts one fresh interpreter per worker. The
first exits before the second starts. Their trusted parent carries the actual
trial rows, private report and receipt through local pipes. Both workers use
the same synthetic approval. Only the original worker gets the executable.
The replacement also checks a reworded question with a new request ID.

| Simulated stop | Original commands | Recovery commands | History for one request | Reworded offer |
| --- | ---: | ---: | --- | --- |
| Cleanup after a timely rebuild | 8 | 0 | outage, supported (two copies) | equivalent |
| Before validating the final read | 8 | 0 | outage | review |

Counts use Python's `subprocess.Popen` audit event inside each worker. They
exclude the parent launching workers and anything internal to the executable.
The tests also expire the clock during validation, alter the reporting and
note evidence, and exercise a separately approved read-first trial.

Optionally run the cleanup case against a trusted local Exograph 0.2.0
binary. Check its path independently first.

```sh
(
  set -eu
  binary="$(command -v exograph)"
  export HOME="$(mktemp -d)" PYTHONDONTWRITEBYTECODE=1
  trap 'rmdir "$HOME"' EXIT
  python3 -m examples.recovered_proposal.verify --binary "$binary"
)
```

## Use the existing dispatcher

Start with the executor's published single-trial workflow. Use the complete
mutable list of authorized project trials and a fresh absolute fixture path
in a private directory. Preserve that directory through handoff. For example,
with the synthetic grants and caller-supplied `binary`, `fixture` and `history`

```python
from examples.exograph_retry_executor.executor import Approval, RETRY, run
from examples.recovered_proposal.recovery import receipt_for, reconcile
from experiments.proposal_intake.__main__ import OFFER, POLICY, SOURCES

approval = Approval(POLICY, RETRY)
report = run(OFFER, current=SOURCES, approval=approval, binary=binary,
             fixture=fixture, history=history)
if report["status"] == "outage":
    receipt = receipt_for(approval, fixture, report)
```

At that trusted boundary retain the receipt separately from any mutable
report. It fingerprints the original approval, path and full private report,
including the operation, budget and write evidence. Never reconstruct it
from replacement inputs. Keep the history, receipt, report and fixture
inside the original authorized audience. The receipt detects accidental
changes and cannot authenticate a writer.

For private scheduling advice in the replacement worker, supply fresh
executor access checks and the original outage from the dispatcher.
Keep the entire result and the demonstration output private. For the
unchanged synthetic case

```python
result = reconcile(OFFER, current=SOURCES, approval=Approval(POLICY, RETRY),
                   history=history, fixture=fixture, report=report, receipt=receipt)
```

* Only `equivalent` supplies a measurement. [Recovery](recovery.py) checks
  intake and the exact charge, requires a timely verified rebuild, calls
  the executor's read-only recovery and compares the note to the recorded
  rebuild. The original outcome rules map one copy to `refuted` and two to
  `supported`. The guard must accept the combined history before the adapter
  appends a completion. The outage remains for audit. Both rows share one
  request ID and count once. Reconciliation is idempotent.
* Return the updated list to the trusted dispatcher and pass it to
  `assess` before considering any subsequent proposal. Keep the stable
  hypothesis, model, executor and evidence revisions across rewrites.
  Never substitute a new offer for the original during recovery.
* Every other status withholds the verdict. Keep the attempt charged and
  seek review for unavailable history, conflicting records, interrupted
  verification, changed receipts or inaccessible evidence. A changed
  premise requires fresh review, authorization and a fresh request ID for
  new work. This adapter cannot approve or dispatch it.

## Deliver a recovered result

Before the original `run`, retain a separate
[release approval](../../experiments/proposal_intake/README.md#before-returning-a-measurement)
with a unique approval ID and reserved result reference. For the retry
example above, the trusted dispatcher can use

```python
from examples.proposal_roundtrip.roundtrip import PROJECT
from examples.recovered_proposal.recovery import DeliveryReceipt, deliver
from experiments.proposal_intake.__main__ import PREMISE
from experiments.proposal_intake.intake import check
from experiments.proposal_intake.release import Access, Approval as ReleaseApproval
from experiments.repeat_guard.guard import Proposal

candidate = check(OFFER, policy=POLICY, premise=PREMISE, current=SOURCES).candidate
proposal = Proposal(PROJECT, candidate.envelope, "duplicate-after-retry", "model-1",
                    RETRY, {s.ref: s.revision for s in SOURCES})
original = ReleaseApproval("approval-1", "reader", proposal, PREMISE, POLICY, "record-1", 15)
```

At the outage, save `prepared = DeliveryReceipt(original, receipt)` alongside
the private history. Keep that pair intact. Never let a requester supply or
replace the reservation, receipt, clock or access reader.

On **each read** call `deliver` instead of forwarding `reconcile`. The
dispatcher still needs its own authorized executor inputs. After private
reconciliation, `read_access()` must independently check the authenticated
recipient's destination grant, policy and readable sources. Return `None`
for unknown access. Sample the same trusted clock again at release.
If either callback raises an exception, the dispatcher withholds the
reference and keeps the verified history.

This synthetic read at tick 11 uses restored access. Reuse the executor
`approval`, `fixture`, `report` and `history` from the original run.
The separate release approval travels inside `prepared`.

```python
def read_access():
    return Access("approval-1", "reader", PROJECT, POLICY, SOURCES, 11, 14)

response = deliver(OFFER, current=SOURCES, approval=approval, fixture=fixture,
                   report=report, receipt=prepared, history=history,
                   read_access=read_access, clock=lambda: 11)
```

Send only `response`. The [delivery tests](test_recovery.py) count synthetic
CLI launches and compare `json.dumps(response).encode()` with the expected
bytes after a verified rebuild.

| Stage | Recipient output | Additional commands | Private history |
| --- | --- | ---: | --- |
| Cleanup interrupted | No response sent | 8 | outage |
| Atlas revoked before recovery | `{"status": "withheld"}` | 0 | outage, supported |
| Atlas restored | `{"status": "released", "result_ref": "record-1"}` | 0 | outage, supported |

Both rows belong to one charged request. Each read rechecks the original
note and the [release policy](../../experiments/proposal_intake/release.py).
A stale snapshot, changed destination or missing evidence withholds even
the reference. Withholding says nothing about duplication. A verified
single save is a negative result and can release its own reference.

This example trusts the private reservation, grant reader and clock.
Protect the referenced data separately. There is no resolver here and
the check cannot retract a prior disclosure or prevent a revocation
between the check and delivery.

This example covers the two fixed note policies only. It assumes a serial
dispatcher, complete trusted history, trusted directory ancestors and no
concurrent changes between reads. It adds no storage or locking. A lost
dispatcher snapshot, missing outage report or missing receipt cannot be
reconstructed here. Crash durability, hostile local writers, concurrent
dispatch and hosted access remain unverified.
