# Which Exograph did the worker reach?

Run from the repository root with Python 3.9+ and the standard library.
The demo uses a disposable loopback [fixture](../client/fixture_server.py).
It changes a simulated status response in memory. It needs no account,
installed Exograph executable or external service.

```sh
python3 -m unittest discover -s examples/replay
python3 -m unittest discover -s integrations/exograph/runtime_status
python3 -m integrations.exograph.runtime_status --fixture
```

The command prints three JSON snapshots for one synthetic reader.
Each worker opens its own hosted client, calls only `status` and `read`,
runs [preflight](../preflight/) on the authorized note and checks a citation
in its received request. Times are synthetic Unix seconds.

| Snapshot | Local executable | Expected | Server | Last lookup | Receipt age (s) | State |
| --- | --- | --- | --- | --- | --- | --- |
| before | 1.10.0 | 1.10.0 | 1.9.0 | 100 | 5 | stale |
| pending | 1.10.0 | 1.10.0 | unknown | unknown | unknown | unknown |
| after | 1.10.0 | 1.10.0 | 1.10.0 | 115 | 5 | current |

## Opt in at the worker boundary

This is a local Python interface proposal. The existing [worker hook](../worker_read/)
doesn't export the server status or document. Its final JSON alone cannot
verify a session. A trusted launcher that already has the observations can
pass them to `capture`. See [run_worker](./__main__.py) for a runnable example.

```python
from integrations.exograph.runtime_status import Target, capture, report

inventory = [Target(worker, settings.endpoint, attempt, project, settings.vault,
                    settings.identity, expected_release, local_executable=None)]
receipt = capture(worker, client_config.endpoint, attempt, lookup_completed_at,
                  status=info, document=doc, brief=brief, received=received_request)
snapshot = report(inventory, [receipt], now=observed_at, max_age=300)
```

1. Independently inventory every configured worker and endpoint, including
   missing and disabled workers (`enabled=False`). Use the expected repository
   slug, vault and credential identity. Give each fresh worker session a
   unique attempt ID, also used as the provider request ID. Rotate it on
   restart. The optional local executable version is informational. A
   remote-only client needs no local installation.
2. Observe one lookup at a time. Use the real client endpoint, the
   [hosted client](../client/)'s `status()` result, the document returned by
   `read()` in that same session and its [Snapshot](../worker_read/snapshot.py)
   preflight `Brief`. Pass the exact `providers.contract.Request` observed
   at worker ingress only after confirmed delivery. A prepared request or
   a health probe cannot confirm delivery. Pass `None` for unobserved fields.
   Include failed lookups even when nothing reached the worker.
3. Keep receipts private. Supply the full inventory, observations, current
   Unix time and maximum age in whole seconds. Timestamp each observation
   at lookup completion or failure. Never refresh a timestamp on replay.
   Only the dictionary returned by `report` is intended for sharing.
   Workers, endpoints and memory scopes (endpoint, vault and returned note)
   get separate report-local integer IDs in encounter order. Compare
   `scope_id` with `expected_scope_id` in the same row. Keep the mapping
   private and use inventory order to identify the affected worker.

The observer makes no calls or writes. Leave it out by default and run it
outside the dispatch decision. Retain the existing access, lease, deadline,
fallback and approval checks even if reporting fails. Continue without
memory on ordinary lookup failure. Never use this report to grant access.
The launcher is trusted to supply complete inventory and authentic,
same-session observations. A missing worker omitted from inventory or
misattributed inputs cannot be detected here. No deployment hook is installed.

## Reading the report

`last_successful_lookup` is the latest complete, authenticated lookup in the
expected scope for this attempt, including `no_hits`. `receipt_age_seconds`
measures the newest observation, including a failure. A newer failure
supersedes a success for classification. `lookup` records the latest
preflight outcome when available. `delivered` requires a clean, nonempty
`ok` brief and its exact text in the matching attempt's untrusted memory
field. It says nothing about whether evidence influenced a decision.
For that separate question see the [handoff audit](../audit_export/).

The first applicable rule wins.

| State | Condition |
| --- | --- |
| disabled | Inventory or preflight explicitly disabled memory. |
| unknown | Missing required inventory, session or version, invalid or future timestamp, or a tie for newest observation. |
| incompatible | Different scope or credential identity, different major release or version ahead of the exact pin. |
| stale | Earlier release within the same major, receipt older than the age limit or stale preflight evidence. |
| reachable_unverified | Server answered but scope, identity or delivery remains unconfirmed. Includes empty and partial lookups. |
| current | Fresh matching release, authenticated scope and confirmed evidence delivery. |

The local release policy accepts three decimal components of up to six digits
each, without leading zeros, with an optional `v` prefix. Other formats are
unknown and omitted as `null`. `all_current` requires a nonempty inventory
with every row current. Disabled rows count against it.

## Rolling upgrade checklist

- [ ] Privately record the prior release, routing, scope IDs within the
      baseline report, fallback policy and known-good recovery procedure.
      Confirm rollback compatibility with the stored data before proceeding.
- [ ] Select one canary worker and endpoint. Set the intended release pin.
      Have an authorized operator follow the normal upgrade procedure for
      that endpoint. Leave the remaining workers on their prior release.
- [ ] Start a fresh worker with a new attempt ID and no previous context.
      Look up a known, current, harmless citation in the intended project.
      Verify receipt in that worker, matching scope IDs in the new report,
      the actual server version, recent lookup time and a current row.
- [ ] Repeat in small batches only after the canary passes. Verify every
      configured endpoint independently. Account for intentionally disabled
      rows explicitly. Pause on missing coverage or unexpected results.
- [ ] On failure, stop the rollout. Have the operator restore the previous
      compatible release, route and pin using the tested recovery procedure.
      Keep optional memory disabled if necessary. Repeat the fresh-worker
      check against the prior release before resuming.

The demo and tests simulate the observations only. They perform no upgrade,
service restart or rollback on a live host.
