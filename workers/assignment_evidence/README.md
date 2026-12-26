# Did the worker use the handoff?

From the repository root, run the offline comparison with Python 3.9+ and the
standard library. The subshell discards the temporary test home.

```sh
(set -e
HOME=$(mktemp -d)
export HOME
trap 'rmdir "$HOME"' EXIT
python3 -m unittest discover -s examples/replay
python3 -m unittest discover -s workers/assignment_evidence
python3 -m workers.assignment_evidence
)
```

The fictional [calibration](measurements.csv) fits 64 units in the compact
pool at line 4 and fails at 65. A new batch needs nine items of eight units
each. Each comparison runs the same assignment twice in fresh interpreters,
first without evidence. Only the attempt ID and optional evidence differ
within a pair. The default baseline abstains.

| Trial | Lookup | Delivered | Exact citation | Pool | Verified change |
| --- | --- | --- | --- | --- | --- |
| Control | disabled | no | no | abstain | no |
| Reviewed | ok | yes | yes | large | yes |
| Dropped after lookup | ok | no | no | abstain | no |
| Review for another project, revoked or expired | ok | no | no | abstain | no |
| Unsupported fallback | disabled | no | no | large | no |
| Reviewed with the same fallback | ok | yes | yes | large | no |

The last two trials give **both** arms a fallback of large. Even a correct,
cited choice cannot show a change if the baseline already chose it. The tests
also run eight items at the boundary and change the limit for the same batch.

## Local opt-in interface

[prepare](./__init__.py) takes the original [Request](../../providers/contract.py)
and a trusted [Query](../../integrations/exograph/preflight/) for this task.
The dispatcher supplies the project and revision separately because the
request has no such fields. Reserve `memory_brief` and `memory_review` for this
step. Always start from the original request.

```python
from workers.assignment_evidence import prepare

result = prepare(request, query, vault=vault, document=document, catalog=catalog,
                 review=review, now=now, enabled=True)
assignment = result.request
```

Set **`enabled=False`** to bypass lookup and return the original assignment.
Skip upstream collection too. No hook is installed. When enabled, the caller
supplies a fresh authorized [document](../../integrations/exograph/worker_read/),
a public claim vocabulary and an independent, current `Review` at launch.
It must authenticate the source, check access and revocation, and use a trusted
clock in whole Unix seconds. Recheck on retry or delay. A missing document or
review is `None`. Never derive approval from the note itself.

The renderer limits the note to 65,536 characters, uses Snapshot and the
default preflight limits, and accepts one clean current anchor. It matches the
project, vault, exact revision, snapshot checksum, record, path, line and claim.
Expiry is exclusive. Superseded, stale, conflicting, extra or mismatched
evidence leaves the request untouched. Lookup can succeed before review fails.
The two additional quoted data fields together cost at most 2,048 ASCII
bytes in the rendered prompt. Budget the original task separately. Neither
the instructions nor permissions change. Treat all observations as untrusted.

## What the comparison proves

[The launcher](demo.py) sends the request on standard input to a fixed
[receiver](receiver.py) with a new working directory and home. It checks the
receiver's digest of the entire input before supplying that exact request to
[runtime status](../../integrations/exograph/runtime_status/). A failed or
ambiguous receipt stops the experiment. The dropped trial deliberately sends
the original assignment after a successful preflight. The receiver computes
demand and returns a pool, the limit it used and a citation. Independently,
the parent reads the table, verifies the record and exact source line at
the reviewed revision, checks the limit and pool, and compares with the
control. Only fixed labels, decisions, flags and counts are printed. Keep
requests, briefs, receipts, raw replies and source mappings private.

[The audit example](audit.py) maps the reviewed and dropped trials separately
into the existing [handoff audit](../../metrics/handoff_audit/). It uses local
aliases, fictional timing and assumed acceptance to illustrate the schema.
The reviewed trial has one attributed action. The dropped trial has one
delivery miss. There is no separate open observation or independent inspection
of a landed change. The audit therefore leaves positive retention verification
unknown even when the experiment verified a changed decision.

This is a deterministic fixture with a trusted receiver and simulated runtime
metadata. A receipt cannot authenticate a hostile worker. No live dispatch,
network, model behavior, production permissions or real acceptance is tested.
