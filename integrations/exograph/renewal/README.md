# When will the preflight reader lose coverage?

Run from the repository root with Python 3.9+ and the standard library.
The monitor only reads sanitized JSON on stdin. The separate rehearsal uses
disposable loopback memory. Neither needs an account or installed service.

```sh
(
  set -e
  export HOME="$(mktemp -d)"
  trap 'rmdir "$HOME"' EXIT
  python3 -m unittest discover -s examples/replay
  python3 -m unittest discover -s integrations/exograph/renewal
  for now in 100 400 500 740 800; do
    python3 -m integrations.exograph.renewal --now "$now" --lead 300 --lead 60 < integrations/exograph/renewal/overlap.json
  done
  python3 -m integrations.exograph.renewal --rehearse
)
```

Expect both suites to print `OK`. In [overlap.json](overlap.json), reader 2
becomes usable at second 350, before reader 1 stops covering new launches at
400. The following fields are from the five JSON reports. The responsible
role is always `reader_custodian`. Match the numbered `readers` to inventory
order privately. Their `reason` describes the limiting factor or missing proof.

| now | state | loss_at | remaining | warnings |
| ---: | --- | ---: | ---: | --- |
| 100 | covered | 800 | 700 | [] |
| 400 | covered | 800 | 400 | [] |
| 500 | warning | 800 | 300 | [300] |
| 740 | warning | 800 | 60 | [300, 60] |
| 800 | uncovered | 800 | 0 | [300, 60] |

Other synthetic transitions from [the tests](test_renewal.py), each starting
from the same example with the same two leads, are shown below.

| Change | now | state | loss_at | remaining | warnings | Detail |
| --- | ---: | --- | ---: | ---: | --- | --- |
| Second reader revoked at 100 | 100 | warning | 400 | 300 | [300] | revocation |
| Same revocation | 400 | uncovered | 400 | 0 | [300, 60] | revocation |
| First receipt expires at 350 | 100 | warning | 290 | 190 | [300] | early_expiry |
| Same early expiry | 290 | uncovered | 290 | 0 | [300, 60] | early_expiry |
| Same early expiry | 350 | covered | 800 | 450 | [] | expiry |
| Unknown skew | 100 | unknown | null | null | [] | unknown_skew |
| Second reader's latest result cached at 399 | 400 | unknown | null | null | [] | cached |
| Instead explicitly refused at 399 | 400 | uncovered | 400 | 0 | [300, 60] | refused |

## Use alongside worker preflight

Run this outside the assignment decision on a regular timer and after refresh
or revocation events. Choose a polling interval shorter than the smallest
positive lead. A trusted launcher can also call
`integrations.exograph.renewal.report(snapshot, now=now, leads=[300, 60])`.
Route warnings to the reader custodian for renewal before `loss_at`. Page
that role on uncovered or unknown results, including missing monitor output.
For unknown results, recover the inventory, clock bound or fresh broker
receipt before claiming coverage. Inspect individual readers even while a
fallback still covers the scope.

This local proposal takes **one** independently inventoried, retrieval-only
scope per call. Group only authorized alternatives for the same endpoint,
repository, vault and reader duty that the broker can actually serve at
the stated times. The existing [worker hook](../worker_read/) uses one
configured reference. A spare requiring manual activation cannot extend
its coverage. Never combine unrelated projects, writers or workers. The
launcher must authenticate the source, check scope and sanitize upstream.
The monitor cannot detect omitted generations or verify those assertions.

* Use exactly the fields in the example. Supply unique integer generation
  aliases in `credentials`, activation `starts`, planned `expires`, and
  `revoked` (effective second or null for no scheduled revocation).
  Supply a nonnegative absolute clock error bound in `skew`, null if unknown.
  Use whole Unix seconds for times and seconds for durations. All numbers
  must be nonnegative integers below 2^53.
* Record each broker refresh against its `id` at launcher time `at`. For
  `issued`, give the actual grant expiry. Pre-issued grants may activate
  later. For `refused`, `unavailable` or `cached`, set `expires` to null.
  A refusal means the broker confirmed that generation cannot be used.
  Never redate a cached observation. The unique newest receipt wins.
  Ties, missing receipts, outages and stale or cached results cannot extend
  coverage. Receipt validity ends at `at + max_age` (default 3600 seconds,
  set with `--max-age`). Never pass a credential, secret reference, settings
  file, task payload or raw service response.
* The CLI accepts one UTF-8 JSON object up to 64 KiB. Invalid snapshots,
  including future receipts or unknown fields, give `unknown/invalid_input`
  and exit 2 (Python raises `ValueError`). Read the JSON state on exit 0.
  An empty inventory or unknown skew gives `unknown`. Unknown readers never
  suppress a warning for the known coverage deadline. A future reader whose
  earliest possible activation is still ahead, or one revoked before it
  could activate, cannot hide a current gap even if its receipt is missing.

The monitor projects complete seconds of eligibility under the existing
[broker limits](../../../providers/memory/settings.py). Start no earlier than
activation, receipt or 3600 seconds before actual grant expiry. Stop at
revocation, loss of receipt freshness or 60 seconds before the earlier of
planned and actual expiry, whichever comes first. At exactly 60 seconds left
the broker can still accept an instantaneous check, but that whole second
is no longer guaranteed. Shift external starts later and ends earlier by the
skew bound. Local receipt times and age stay on the launcher's clock.

Merge touching or overlapping windows from now until the first gap.
`loss_at` is that first unconfirmed second, or now for a known current gap.
If current coverage is indeterminate, both times are null. Warnings list
all reached leads in descending order, inclusive. Repeated `--lead` options
replace the 900 and 300 second defaults. This forecast assumes no further
changes. It cannot establish service health or delivery to a worker.

## Rehearse before a separately authorized change

Run `--rehearse` alone. The monitor options `--lead` and `--max-age` require
`--now`. The final command should print

```json
{"state": "passed", "baseline": "verified", "staged": "verified", "prior": "refused"}
```

The fixture verifies the original reader, stages a distinct read-only
identity and introduces a new citation in memory. A fresh hosted session
checks the authenticated identity, exact vault, absence of write access and
server release 1.10.0. It reads the expected project note and resolves the
new citation through snapshot preflight. Only then does the simulation
withdraw the old grant and retry it in a new session. Only an explicit
authentication refusal passes. A still accepted reader fails. An outage
leaves the probe incomplete. No endpoint argument, production rotation,
service write or deployment hook is provided.

Keep the launcher's isolation, lease, fallback and approval checks unchanged.
Continue ordinary assignments without optional memory on lookup failure.
After a separately approved replacement, follow the worker hook's supervisor
reset procedure and check [runtime status](../runtime_status/) for a fresh
worker in the intended project. Neither this forecast nor the synthetic
rehearsal grants authority or verifies a live rotation.
