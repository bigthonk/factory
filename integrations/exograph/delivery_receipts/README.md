# Which reviewed assignment reached the worker?

Run from the repository root with Python 3.9+ and the standard library.
The tests use synthetic snapshots, a temporary home and the existing
[assignment receiver](../../../workers/assignment_evidence/receiver.py).
They need no service, account or model.

```sh
(
  set -eu
  HOME=$(mktemp -d)
  export HOME
  trap 'rmdir "$HOME"' EXIT
  python3 -m unittest discover -s examples/replay
  python3 -m unittest discover -s workers/assignment_evidence
  python3 -m unittest discover -s integrations/exograph/delivery_receipts -v
)
```

## Opt in for one attempt

Use [create_spec](./__init__.py) in place of
[prepare](../../../workers/assignment_evidence/) when observing a reviewed
handoff. Supply the same original request, trusted query, vault, authorized
document, public vocabulary and independent review. Use a unique request
ID for each attempt, including restarts. Times are trusted whole Unix
seconds. `cached_at` is the original authorized read time, even on cache hits.

```python
from integrations.exograph.delivery_receipts import create_spec, worker_entry, report

prepared, selected = create_spec(
    request, query, vault=vault, document=document, catalog=catalog,
    review=review, cached_at=read_at, now=rendered_at, enabled=True,
)
spec = (prepared.request, selected)
```

Keep `selected` privately in the dispatcher's attempt record. Store the
pair `spec` as **one immutable unit** in the trusted launcher. At launch
take the pair actually opened for this attempt, even if another render
replaced it. Send only its request to the worker. Neither the new cache
head nor the original attempt record can supply a missing launch origin.

```python
# At trusted ingress, after observing the actual input for this session
entry = worker_entry(
    query.repository, vault, request.issue, request.id,
    received_digest=receiver_digest, origin=opened_spec[1], now=started_at,
)
row = report(selected, entry, max_age=20)
```

Use the independently known session scope for the first four arguments.
Use the receiver's SHA-256 hex digest over its entire input, including
the budget, permissions and untrusted fields. The
[demo launcher](../../../workers/assignment_evidence/demo.py) sends
`json.dumps(asdict(request), default=sorted).encode("ascii")`.
Capture `response["receipt"]` at the receiving boundary before the demo
discards it. The [test](test_receipts.py) exercises that protocol in a
fresh process. A hash computed only at dispatch cannot confirm receipt.
Without a trusted ingress observation, pass `entry=None`. Reconcile each
planned attempt separately, including those missing a worker.

## Reading the result

| State | matches | Meaning at worker start |
| --- | --- | --- |
| confirmed | true | Assignment, scope, snapshot and cache provenance agree within both freshness limits. |
| stale | true | Same assignment, but cache age reached `max_age` seconds or the review expired. |
| changed | false | The same session received different bytes, or matching bytes came with different valid spec metadata. |
| missing | null | Insufficient observations, including a crash before receipt, a different session or a clock reversal. |

The private scope digest covers repository, vault, issue and attempt.
The evidence digest covers the reviewed revision and snapshot checksum.
The request includes the reviewed anchor and expiry. Two snapshots can
produce identical request bytes. Matching bytes yield `missing` if the
origin is absent or names a different request digest. A received digest
different from the selection already proves a change, even if the origin
is absent. An invalid age limit yields `missing` for any comparison.
A new cache read time changes provenance. Rendering
the same selection again from the same cache entry does not reset its age.
Only a match reports `cache_age_seconds`, measured at entry. For example,
a read at 95 rendered at 100 and received at 105 is ten seconds old even
if another snapshot was cached at 103. With a limit of ten it is stale.

## Boundaries

* Keep all receipts, assignments and mappings private. Digests can be
  correlated or guessed. Share only the fixed report fields. No prompt,
  note, path or raw identifier is logged. Receipt generation performs no
  credential lookup, storage, network call or launcher configuration.
* Omit these calls to disable observation. With `enabled=False` skip upstream
  collection too. The existing renderer returns the original request on
  disable or rejection. Neither produces a selection. An unknown cache
  time also leaves the selection unobserved. Missing data cannot establish
  failed delivery or an empty lookup.
* Recheck authorization, revocation, freshness and lease at launch. Partition
  observations by reader and access context. Discard invalidated cache entries.
  Where a fresh read is required, obtain one before dispatch or omit optional
  evidence. Keep those checks independent of this passive report.
* The launcher must authenticate the receiver and maintain the pairing
  atomically. Lost provenance, unverifiable pairings or ambiguous duplicate
  observations must be treated as missing. The module provides no durable
  store, tamper protection or proof of worker behavior. A confirmed receipt
  can accompany an abstention. Use the separate assignment experiment to
  evaluate citation and decision changes. Live dispatch remains untested.
