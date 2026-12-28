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
| pending | 1.10.0 | 1.10.0 | null | null | null | unknown |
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
with every worker current. Disabled rows count against it. By default this
only checks runtime delivery. Enable the check below for evidence currency.

## Is the reader still serving an obsolete decision?

Run the synthetic comparison from the repository root.

```sh
(set -e
export HOME="$(mktemp -d)" PYTHONNOUSERSITE=1
trap 'rmdir "$HOME"' EXIT
python3 -m unittest discover -s examples/replay
python3 -m unittest discover -s integrations/exograph/runtime_status
python3 -m integrations.exograph.runtime_status --fixture --evidence
)
```

Two successful polls at seconds 90 and 115 deliver the same two references.
The fixture varies the independent evidence observed at 119. At 120, the
last receipt is just five seconds old. Only the unchanged case is clean.

| Case | Transport | Evidence | First stale ID | Owner action |
| --- | --- | --- | --- | --- |
| unchanged | fresh | current | none | none |
| corrected | fresh | pending_reapproval | 2 | review_replacement |
| withdrawn | fresh | pending_reapproval | 2 | retire_or_replace |
| expired (at 150) | fresh | expired_approval | 2 | review_expiry |
| missing inventory | fresh | insufficient_history | unknown | restore_history |
| switched identity | unverified | insufficient_history | unknown | restore_history |

### Connect the trusted launcher

After the same `capture` call above, pass one private [Inventory](evidence.py)
per target. For example, for a single reviewed handoff from the existing
[assignment workflow](../../../workers/assignment_evidence/), use the
review that actually supplied the assignment, plus the approval time and
support pin from the owner's record. Retain these separately at launch.

```python
from integrations.exograph.runtime_status.evidence import Approval, Inventory, Revision

approval = Approval(review.record_id, reviewed_support, approved_at, review.expires_at)
head = Revision(review.record_id, latest_support, disposition)
observations = [Inventory(inventory[0], authorized, checked_at, review.checksum,
                          (approval,), (head,))]
snapshot = report(inventory, [receipt], now=observed_at, max_age=300,
                  inventories=observations)
```

* Verify authorization before collecting anything. Match the entire original
  `Target`, including attempt, endpoint, project, vault and credential identity.
  Never reuse an inventory across a switch. For denied or unknown access
  supply `False` or `None` for `authorized` and omit private details (empty
  checksum and tuples). Verify access separately before retrying.
* Use the **approved** note checksum and one approval per required handoff
  in manifest order. The checksum must match the delivered snapshot, and
  the distinct record IDs must exactly cover the delivered brief. Do not
  rebuild approvals from the latest note. For each record, supply one
  authoritative latest revision of its underlying support, even when
  withdrawn. These are opaque version strings, independent of the task
  revision. Compare for equality only. The launcher resolves corrections
  to the original handoff and supplies `verified` or `withdrawn`.
* Use whole Unix seconds. Approval must exist by delivery, with an exclusive
  expiry. Observe support at or after the latest lookup, no later than
  `now` and within `max_age`. Never redate cached data. Pass `inventories=[]`
  or `None` for missing inventory. Omitting the keyword entirely preserves
  the original runtime-only report.

Read `evidence` in the same order as `workers`. Transport measures the age
of an authenticated successful lookup, including an explicit `no_hits`.
An empty lookup proves no delivery and cannot establish current support.
Missing, ambiguous or unverifiable observations give `insufficient_history`.
A withdrawal takes precedence over expiry. Otherwise expired approvals
need fresh review, and a changed verified revision needs explicit reapproval.
Within a worker, `reference_id` is the one-based position in its private
manifest. `first_stale_id` identifies the first known stale reference even
if another lacks history. Inspect all `references` for additional failures.

Alert the approval owner when `all_current` is false. Inspect runtime failures
separately. Every worker and every required reference must be current to
clear the alert. Review changes or expiry against current evidence and
retire withdrawn support before considering a replacement. Repeat with a
new delivery after approval. The observer never approves, sends alerts,
walks dependencies or changes dispatch. It trusts the launcher to verify
the complete scoped inventory, chronology and approval provenance. It cannot
detect omitted corrections, authenticate an export or validate note contents.

## Is the worker still attached to an old image?

Run these tests and the synthetic comparison in the same isolated shell as
the evidence checks above. They use only in-memory observations.

```sh
python3 -m unittest integrations.exograph.runtime_status.test_readers
python3 -m integrations.exograph.runtime_status.reader_fixture
```

Both images report 0.2.0. Each lookup delivers the reviewed correction
(handoff 8 superseding 7). The selected build passes the requested probe
for all three assignments. Only the second assignment passes every check.

| Assignment | Probe | Image | Live capability | Runtime | Data |
| --- | --- | --- | --- | --- | --- |
| 1 | supported | stale | unsupported | current | current |
| 2 | supported | current | supported | current | current |
| 3 | supported | current | unknown | current | current |

### Compare retained observations after delivery

For an assignment that requires a local command, keep the [preflight
report](../preflight/capabilities.py) from the launcher's current selection.
Keep a separate [reader snapshot](readers.py) for the process attached to
the worker. Use the same `Target`, `capture` receipt and approval inventory
as above. For example, given one authorized assignment and one observation
of the requested command on that session, the local adapter is

```python
from integrations.exograph.runtime_status.readers import Assignment, Reader, compare_readers

assignment = Assignment(target, authorized, required_command, selected_report)
reader = Reader(target, observed_at, retained_build, observed_command, supported)
diagnostic = compare_readers([assignment], [reader], [receipt],
                             inventories=[approval_inventory], now=now, max_age=60)
```

* Check access before collection and again before comparison. On denied
  or unknown access, supply `False` or `None` for `authorized`, leave the
  selected report empty (`None`) and omit private observations. A matching
  inventory with unconfirmed access also suppresses comparison. Even the
  disabled state requires confirmed access and an unambiguous assignment.
* Inventory every expected assignment once. Give each attached session a
  unique worker, endpoint and attempt combination. Rotate the attempt on
  a process or scope switch. Duplicate keys leave coverage unknown. Bind
  the selected report to the assignment at selection time. Never reuse it
  after a change. Supply `None` when missing.
* Record the actual running image's `Build` (SHA-256, system, architecture)
  from trusted launch provenance. Confirm that session is still attached at
  `observed_at`. Rehashing a replaced file cannot identify a running image.
  Record `True` or `False` only for a conclusive observation of that reader's
  capability. Use `None` for a missing build or inconclusive response. Omit
  the reader entirely if unobserved. Expect one snapshot per full target
  within `max_age` of `now`, using the same clock as the delivery checks.

Read the local output in assignment order. `probe` requires conclusive
preflight for the requested `call` or `reconcile-append` command. An
incomplete or failing overall check cannot give a positive probe.
`image` compares the retained build with the approved selection. A mismatch
is stale relative to that selection, regardless of version or build date.
`capability` uses only the attached reader's observation of the same command.
`runtime` retains the existing delivery state. `data` is current only for
fresh delivery with current support. A reader on an older release can
therefore have stale runtime and current data. A known change, withdrawal
or expiry is stale. Missing history or an old lookup alone leaves currency unknown.
`all_current` requires nonempty coverage and every column passing in every
row. Inspect failures separately, even when preflight passed.

This opt-in diagnostic assumes authentic snapshots and complete assignment
history. It cannot identify a misattributed observation or prove that a
process stayed attached after sampling. It reads no files, starts no probes,
restarts nothing and grants no permissions. Keep the mapping private.
The fixture simulates capabilities and delivery without an installed reader.

## Did the same reader serve the first action?

Run the offline comparison from the repository root in the isolated shell
above. The test launches disposable Python scripts with private temporary
homes. Each advertises 0.2.0 and supports the same command. The test hashes
the script bytes at launch and uses synthetic selection and approval records.

```sh
python3 -m unittest -v integrations.exograph.runtime_status.test_continuity
```

| First action | Process | Image | Served revision | Continuity |
| --- | --- | --- | --- | --- |
| Same pipe and reader | same | same | same | confirmed |
| Reconnected to an identical build in a new process | changed | same | same | broken |
| Reconnected to a different build | changed | changed | same | broken |
| Reader returned an older revision | same | same | changed | broken |
| No action observation | — | — | — | unknown (`missing_sample`) |
| Access withheld | — | — | — | unknown (`access_unconfirmed`) |

### Use the two observations

After confirmed delivery, retain the original `capture` receipt and the
private inputs to `compare_readers`. At first use, observe the **serving
connection** as part of that action. For each sample, bind the actual
assignment ID, selected report, attached `Reader` and fresh `Inventory`
at collection time. The [local adapter](continuity.py) takes one pair.

```python
from integrations.exograph.runtime_status.continuity import WITHHELD, Observation, compare_use

before = Observation(job_id, assignment, reader, launch_id, connection_id,
                     approval_inventory, served_revisions)
action = Observation(action_job_id, action_assignment, action_reader,
                     action_launch_id, action_connection_id, action_inventory,
                     action_revisions)
result = compare_use(before, action, receipt=receipt, now=now, max_age=60)
```

* Confirm access before each collection and again at comparison. On denied
  or unknown access, pass `WITHHELD` for the affected sample and omit the
  private receipt (`receipt=None`). This returns `access_unconfirmed` even
  if the other sample is missing. An unconfirmed assignment or inventory
  permission also suppresses comparison. Reserve `None` as a sample for
  missing observations (`missing_sample`). Keep all inputs private and
  share only the fixed states.
* Use a unique assignment ID, the full worker/session `Target` and the
  required command. Keep the original selection and approval manifest
  pinned. A change of assignment, target or command ends the comparison.
  Give each process incarnation and connection its own non-reusable ID.
  A PID, version or path alone is insufficient. On restart or reconnect,
  collect fresh reader evidence and establish a new baseline, even if the
  executable matches. Continue to rotate attempts on session changes.
* Use the same whole-second observation time for the reader and authoritative
  support inventory in each sample. Both samples must be fresh, strictly
  ordered and no earlier than delivery. A tie cannot establish order.
  Supply the actual served `(handoff_id, support_revision)` pairs as a tuple,
  one per approved reference. Never infer them from the latest support
  inventory or copy the first observation into the second. Pass `None`
  for missing observations, including when the workflow cannot expose them.

`changes` compares process, connection, selected build, attached image,
served revision set and approvals independently. Each sample also shows
the earlier report's checks. `data` checks authoritative support and
`served` compares the reader's revisions with the approved pins.
`confirmed` requires every check to pass at both ends. A known change,
staleness or explicit failure gives `broken` even if another check is
unknown. With only incomplete evidence the result is `unknown`. When
samples cannot be joined, inspect `reason` instead of individual checks.

This diagnostic trusts the launcher's attribution, timing and coverage.
It cannot detect a switch away and back between samples, prove what
happened after first use or authenticate a replayed observation. It makes
no calls, restarts no process and changes no worker state or permissions.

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
