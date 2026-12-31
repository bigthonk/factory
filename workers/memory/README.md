# Memory that can fail

A worker can use an optional memory before and after its task. This supervisor
runs both steps through injected callbacks and contains their failures, so an
outage or a revoked credential costs a bounded wait and never the build. It
schedules nothing, chooses no provider and knows nothing about build checks,
review or merging.

Run it from the repository root with Python 3.9+ and the standard library.
Every task, note and failure is synthetic. No account or outside service is
needed. The hosted client tests use a fixture on loopback.

```sh
python3 -m workers.memory
python3 -m unittest discover -s workers/memory
python3 -m unittest discover -s workers
python3 -m unittest discover -s examples/replay
```

Each suite prints `OK`. The memory suite runs 86 tests and the starter replay 4. The
first command runs fictional tasks and prints exactly this.

```text
{"scenario": "outage", "task": "during-outage", "preflight": "degraded/unavailable calls=2", "checks": "pass", "postflight": "uncertain/unavailable calls=1 reconcile", "completed": true}
{"scenario": "outage", "task": "still-down", "preflight": "degraded/cooldown calls=0", "checks": "pass", "postflight": "degraded/cooldown calls=0", "completed": true}
{"scenario": "outage", "task": "failing-build", "preflight": "degraded/cooldown calls=0", "checks": "fail", "postflight": "degraded/cooldown calls=0", "completed": false}
{"scenario": "outage", "task": "after-recovery", "preflight": "ready/ok calls=1", "checks": "pass", "postflight": "ready/verified calls=1", "completed": true}
{"scenario": "credentials", "task": "revoked", "preflight": "denied/credentials calls=1", "checks": "pass", "postflight": "denied/credentials calls=0", "completed": true}
{"scenario": "credentials", "task": "still-revoked", "preflight": "denied/credentials calls=0", "checks": "pass", "postflight": "denied/credentials calls=0", "completed": true}
{"scenario": "credentials", "task": "new-credential", "preflight": "ready/ok calls=1", "checks": "pass", "postflight": "ready/verified calls=1", "completed": true}
{"scenario": "writes", "task": "no-approval", "preflight": "ready/ok calls=1", "checks": "pass", "postflight": "denied/no_approval calls=0", "completed": true}
{"scenario": "writes", "task": "lost-receipt", "preflight": "ready/ok calls=1", "checks": "pass", "postflight": "uncertain/unavailable calls=1 reconcile", "completed": true}
{"scenario": "writes", "reconciled": "verified", "records": 1}
{"scenario": "superseded", "task": "shared", "preflight": "ready/ok calls=1", "checks": "pass", "postflight": "superseded/superseded calls=0", "completed": false, "attempt": "original"}
{"scenario": "superseded", "task": "shared", "preflight": "ready/ok calls=1", "checks": "pass", "postflight": "ready/verified calls=1", "completed": true, "attempt": "replacement"}
{"scenario": "stuck", "task": "stuck-0", "preflight": "degraded/timeout calls=1", "checks": "pass", "postflight": "uncertain/timeout calls=1 reconcile", "completed": true}
{"scenario": "stuck", "task": "stuck-1", "preflight": "degraded/busy calls=0", "checks": "pass", "postflight": "degraded/busy calls=0", "completed": true}
{"scenario": "stuck", "task": "stuck-2", "preflight": "degraded/busy calls=0", "checks": "pass", "postflight": "degraded/busy calls=0", "completed": true}
{"scenario": "stuck", "extra_threads": 2, "requests": 2}
```

- **outage** The first task tries memory, gives up and completes. The next ones
  skip it during the cooldown. A failing build still fails. After the cooldown
  a later task gets its brief and hands off its result.
- **credentials** After one refusal nothing is sent, however much time passes,
  until the credential is replaced.
- **writes** Without approval the handoff is not called. A lost receipt is
  returned for reconciliation, which finds the one record that landed.
- **superseded** The original attempt lost its lease during the build. It writes
  nothing and cannot complete. Its replacement does both.
- **stuck** Requests hang forever. Three tasks complete with two requests and two
  extra threads in total.

In `outage` the first handoff says `reconcile` although nothing was written. The
[coordinator](../../integrations/exograph/append/README.md) answers `review` for
every unresolved delivery, so the supervisor cannot rule out a write.

## Local interface proposal

```python
from workers.memory import Supervisor

supervisor = Supervisor()  # Keep it for all consecutive tasks of this worker.

memory = supervisor.session(attempt_id, leases.heartbeat)
before = memory.preflight(retrieve_brief)
if before.continue_task:
    ...  # Do the task with before.text as untrusted evidence. Run every check.
    after = memory.postflight(hand_off, approved)
    if checks_passed and after.continue_task:
        leases.complete(attempt_id)
```

| You supply | Contract |
| --- | --- |
| `owns(attempt_id)` | Returns `True` while the attempt is current. `Leases.heartbeat` fits and also renews the lease. Call `complete` after the handoff, because it ends the lease. |
| `retrieve_brief(call)` | Returns the `Brief` of [preflight](../../integrations/exograph/preflight/README.md) or raises. It only reads and may run again. |
| `hand_off(call)` | Returns `verified`, `denied` or `review`, as `Coordinator.commit` does, or raises. It runs at most once per phase. Once its write is sent, it must return `review` or raise `UncertainWrite` for anything it cannot confirm. |
| `approved(attempt_id)` | Looks up the approval now. Only `True` counts. It is asked shortly before the handoff, and the answer is never kept. The callback must still check that the approval covers the exact content, as the coordinator does. |

Callbacks may raise the built-in `TimeoutError`, `ConnectionError` and
`PermissionError`, or a `ClientError` of the
[hosted client](../../integrations/exograph/client/README.md). Each gets a `call`.

- `call.remaining` is the time left in the phase in seconds.
- `call.cancellation` ends a hosted client's request. Pass it as `cancel`.
- `with call.io():` goes around every request to memory, as in
  [the demonstration](__main__.py). It refuses to start a request after the
  phase has ended or was cancelled, so a late thread cannot write. It also keeps the cause that
  `retrieve` and `Coordinator` reduce to `unavailable` or `review`. Without it a
  revoked credential behind them looks like an outage.

## Reading a report

No method raises a callback's error. A `Report` has a `state`, a fixed `reason`,
the number of `calls` and what is known about the write. `summary()` is safe to
log. It never holds text from memory or from an exception.

| `state` | Meaning |
| --- | --- |
| `ready` | Memory answered, perhaps with no hits, or the handoff was verified |
| `disabled` | Memory is switched off |
| `degraded` | Carry on without memory. With `stale` or `partial`, `text` still has evidence |
| `denied` | Access, a credential or an approval is missing. The memory step stopped |
| `uncertain` | The handoff may have landed |
| `cancelled`, `superseded` | This attempt is over. Only here `continue_task` is `False` |

`written` is `True`, `False` or `None` for unknown, in any state. `reconcile` is
true for `None`. Read the note again before any new write, for example by giving
the same IDs to the coordinator, which looks for its record first. Once a write
landed or may have, `postflight` returns the same report without another call.
After a report with `written=False` you may call it again. That asks for the
approval again. Nothing is queued, so no old approval is used later.

## Limits

| `Limits` field | Default | Effect |
| --- | --- | --- |
| `preflight_seconds`, `postflight_seconds` | 5, 45 | Deadline of each whole phase, with all checks, tries and waits |
| `preflight_tries` | 2 | Most reads in one phase. Only a timeout, disconnect or rate limit is tried again, and recovery starts with a single read |
| `backoff_seconds` | 0.25 | Wait before the second try, with jitter. It doubles for each further try |
| `cooldown_seconds` | 30 | Skips a phase after it failed. It doubles with each failure in a row |
| `max_cooldown_seconds` | 900 | Longest cooldown, and the longest `retry_after` that is honored |

- The phases have separate deadlines and cooldowns. A `retry_after` and a refused
  credential come from the service, so they hold for both.
- After `credentials`, call `supervisor.credentials_replaced()` once the worker
  has a new one. Time alone does not bring back a revoked credential.
- Python cannot stop a thread. A callback that ignores its limits keeps one
  thread per phase, and later tasks get `busy` until it ends. Requests that a
  callback starts in threads of its own count only inside `call.io()`.
- All state is in this one object. A new process starts without cooldowns and
  without knowledge of earlier handoffs. Make one session per attempt, and use
  the coordinator's journal to protect writes across restarts.
- `session.cancel()` ends a phase from any thread. Ownership is checked before
  every read, before and after the approval lookup, and after the handoff. An
  attempt that is superseded between two checks is caught by the next one, or by
  `leases.complete`. To also stop between two appends of one handoff, check
  ownership in the approval lookup of the coordinator.

## May the worker still use its briefing?

A worker keeps the references of an approved
[assignment](../assignment_evidence/README.md). The
[reader comparison](../../integrations/exograph/runtime_status/README.md#did-the-same-reader-serve-the-first-action)
can tell that the reader behind the worker was replaced since then. [consume](reuse.py) is
the rule for what follows. Call it at the local handoff, right before the task acts on the
saved references. It returns the only request to give the task: the saved one when
everything is confirmed, and otherwise the original assignment without any reference. It is
separate from the supervisor above and from the runtime status diagnostics, contacts
nothing, keeps nothing between calls and grants no permission.

```sh
python3 -m workers.memory.reuse_demo
python3 -m unittest -v workers.memory.test_reuse
```

The 42 tests and the demo launch throwaway reader and recipient scripts in temporary homes.
A reader stays alive on its own pipe and answers every status, note and command request
itself, from the records in its home. Every reader advertises 0.2.0 and its image is the hash
of the bytes that ran. The packet comes from `prepare`. It is delivered and captured at second
96 and the samples are taken at 99 and 100, with an age limit of 10. The demo prints exactly
this. `recipient` is what a fresh process decoded from the request.

```text
{"case": "unchanged", "state": "actionable", "reason": "confirmed", "refresh": [], "recipient": {"fields": ["memory_brief", "memory_review", "ticket"], "references": 1, "notice": null}}
{"case": "same_version_replacement", "state": "refresh", "reason": "reader_changed", "refresh": ["identity", "scope", "revision"], "recipient": {"fields": ["memory_notice", "ticket"], "references": 0, "notice": "Evidence incomplete."}}
{"case": "replacement_refreshed", "state": "actionable", "reason": "confirmed", "refresh": [], "recipient": {"fields": ["memory_brief", "memory_review", "ticket"], "references": 1, "notice": null}}
{"case": "replacement_other_identity", "state": "rejected", "reason": "runtime_incompatible", "refresh": [], "recipient": {"fields": ["memory_notice", "ticket"], "references": 0, "notice": "Evidence rejected."}}
{"case": "newly_selected_build", "state": "refresh", "reason": "reader_changed", "refresh": ["identity", "scope", "revision"], "recipient": {"fields": ["memory_notice", "ticket"], "references": 0, "notice": "Evidence incomplete."}}
{"case": "unselected_build", "state": "rejected", "reason": "image_unselected", "refresh": [], "recipient": {"fields": ["memory_notice", "ticket"], "references": 0, "notice": "Evidence rejected."}}
{"case": "stale_evidence", "state": "rejected", "reason": "revision_stale", "refresh": [], "recipient": {"fields": ["memory_notice", "ticket"], "references": 0, "notice": "Evidence rejected."}}
{"case": "unknown_image", "state": "refresh", "reason": "image_unknown", "refresh": ["image"], "recipient": {"fields": ["memory_notice", "ticket"], "references": 0, "notice": "Evidence incomplete."}}
{"case": "denied", "state": "withheld", "reason": "access_withdrawn", "refresh": [], "recipient": {"fields": ["ticket"], "references": 0, "notice": null}}
```

- **same_version_replacement** The first reader ended and the worker reconnected to a new
  process running the very same bytes. Scope and identity were only ever shown to the old
  connection, so three reads are owed. **replacement_refreshed** asks the new reader for
  them at 101 to 103. In **replacement_other_identity** the new reader answers those reads
  with another credential identity, which is a failed check.
- **newly_selected_build** The launcher selected other bytes of the same version and the
  worker is attached to them. It is treated like any other new reader. In
  **unselected_build** the worker is attached to bytes nobody selected. That is a failed
  check, and no read repairs it.
- **stale_evidence** The same reader answered its second request with the revision that the
  approved one replaced.
- **unknown_image** and **denied** differ in kind. A missing image asks for one read and
  tells the task that evidence is incomplete. Withdrawn access asks for nothing and shows
  nothing, as if there had been no memory.

### Call it from the launcher

At the briefing keep four records for good: the original assignment from before `prepare`,
the saved request that `prepare` built from it, and a `Briefing` with the recipient's digest
of the saved request, the first capture of its delivery and the preflight sample that
followed. At each handoff ask for access first. Only with access take the action sample,
compare, and pass everything on.

```python
from integrations.exograph.runtime_status.continuity import WITHHELD
from workers.memory.reuse import Briefing, Receipt, Serving, compare_delivery, consume

# Once, at the briefing. No later read replaces any of it.
briefing = Briefing(recipient_digest, first_delivery, preflight)

serving = Serving(access_now, launch_id_now, connection_id_now, build_now)
if access_now is not True:
    # Send the reader nothing, compare nothing and hand no private record on.
    receipt = comparison = action = WITHHELD
else:
    # Until a refresh the latest capture is the first one. A refresh replaces the last three.
    receipt = Receipt(briefing, delivery, launch_id, connection_id)
    action = sample_now()
    comparison = compare_delivery(before, action, delivery=delivery, now=now, max_age=60)
decision = consume(saved, original=original, receipt=receipt, comparison=comparison,
                   action=action, serving=serving, now=now, max_age=60)
request = decision.request      # Give the task this, never `saved`.
log(decision.summary())         # state, reason and refresh hold no private text.
```

`compare_delivery` calls `compare_use` with a missing capture if the delivery is malformed.
For example, a numeric `version` would otherwise raise an exception during comparison.
Keep the original capture in `Receipt` so `consume` can still check its readable fields.

| You supply | Contract |
| --- | --- |
| `saved` | The `Request` the worker received, as [prepare](../assignment_evidence/__init__.py) built it: the original with `memory_brief` and `memory_review` appended. Keep it for the next handoff. `decision.request` is for the task only. |
| `original` | The assignment that was given to `prepare`. It must hold no evidence field. It is what the task gets whenever the references are held back, so nothing that was added or copied into `saved` later can reach the task. |
| `Briefing` | The recipient's SHA-256 of the serialized saved request, the [capture](../../integrations/exograph/runtime_status/__init__.py) of the first delivery, with the saved request as `received`, and the preflight sample taken after it. That sample fixes the job, the target, the command, the approved note checksum and the approvals. |
| `Receipt` | The briefing, the latest capture and the launch and connection IDs of the reader that answered that capture. Use the non-reusable IDs of the comparison. |
| `comparison`, `action` | The result of `compare_use` and the action sample given to it. Pass `None` for what is missing and `WITHHELD` for a record that access rules kept back. |
| `Serving` | The access check made now (`True`, `False` once withdrawn, `None` if unknown) and the process, connection and retained build that will answer, from launch provenance. Do not copy them from a kept sample. An unknown build is `None`. |
| `now`, `max_age` | Whole seconds on the clock of the samples. |

`decision.request` is the saved request itself only when the state is `actionable`. In every
other state it is the original assignment, with one fixed notice at most. `decision.text` is
empty then.

| `state` | Meaning | The task sees |
| --- | --- | --- |
| `actionable` | The reader that answers now was confirmed against this very packet | The saved request, unchanged |
| `refresh` | Data is missing. Repeat the reads in `refresh` and ask again | The original and `memory_notice` with `Evidence incomplete.` |
| `rejected` | A check came back negative at this handoff. No read is named, because repeating one would not change what was shown. Brief the worker again | The original and `memory_notice` with `Evidence rejected.` |
| `withheld` | Access is withdrawn or unconfirmed. Verify access separately | The original, with no notice |

A result holds for one handoff. `consume` remembers nothing, so a later call with new
samples is judged on its own, also after a `rejected`. A launcher that wants a rejection
to be final has to retire the packet itself.

`refresh` names what to collect again **on the serving connection**, in this order. Then
compare again and call `consume` again. It is empty in every other state.

| Read | Repeat |
| --- | --- |
| `briefing` | Nothing on the connection. Restore the `Briefing` from the launcher's record of the briefing. If that record is gone or was never complete, brief the worker again |
| `session` | The launch and connection IDs of the attached reader |
| `image` | Its retained build and whether it supports the command |
| `identity` | `status()` |
| `scope` | `read()` of the note, then `capture` with the saved request as `received` |
| `revision` | Two new samples after that capture, each with the served revisions and the support inventory |

### The five rules

1. **Access is asked first.** It is asked for now, for the action sample and for the sample
   of the briefing, and a capture whose lookup the reader denied counts as a withdrawal.
   Without access no other input is read, the result holds no reason about the reader, the
   packet or the receipt, and the task sees the original alone. The launcher keeps the same
   order while collecting: without access it sends the reader nothing and passes `WITHHELD`.
2. **Only a confirmed packet leaves.** The task gets the saved request when every check
   passed and the original assignment otherwise.
3. **The briefing is fixed.** The delivered bytes, the first capture, and the job, target,
   command, note checksum and approvals of its sample are never renewed. The briefing must
   itself have been a confirmed observation: the existing checks are run once more for the
   first capture and the preflight sample, for the second of that sample. The capture must
   be at most `max_age` seconds old then, and no approval may be issued after the first
   capture. A sample, reader or inventory of another target or second, or a first capture
   that does not say what it delivered, leaves a gap in that
   record. A later capture renews the evidence for identity and scope and nothing else, so
   a reapproval, an edited packet, another vault, job or command are rejected on the old
   and on a new connection, even when the new samples agree with each other.
4. **An input counts for the second and the reader it names.** An action sample older than
   `max_age`, from before the briefing or from the future is not read at all, whatever it
   shows, and neither is the comparison that came with it. What a fresh sample says about a
   reader counts only if it names the process, connection and image that answer now, and
   the comparison is read only together with such a sample. Its job, target and command
   count either way, and so does its support inventory if that is as recent itself. A
   capture on another connection only says whose delivery it is. A capture on the serving
   connection keeps what it shows of that reader's identity, vault and release at any age,
   because a running process keeps them. Its lookup, delivery and note checksum are read
   only if it was taken since the briefing and within `max_age`. The comparison's runtime
   and data checks require a fresh capture of the serving connection. The earlier sample's
   served revisions count in the comparison only when its process, connection and image
   match the serving reader. The briefing itself also needs all three identifiers before
   its reader's answers can count.
5. **Every input that counts is checked on its own.** A failure it shows outranks every
   gap, so a `rejected` packet never asks for reads and a missing input never hides a
   failure that another input shows. A value that is missing or cannot be read is a gap and
   is never taken for a changed one. A capture with a field of the wrong shape is not given
   to the existing report at all. Each check needs only the fields it compares: what a
   sample shows of its reader's image, command and served revisions is judged without its
   target names, and a capture is held to the target of the briefing and to the one of a
   fresh sample.

A clearance therefore belongs to one process on one connection. A matching version never
shows that the reader is the same, and nothing is remembered, so a kept comparison, a kept
receipt and a reader of the same version each fail on their own. The release still has to
be compatible with the expected one. After a switch the comparison alone is not enough: two
samples on the new connection agree with each other while the receipt still describes the
old one. Capture again and then sample twice.

The first finding gives the `reason`. The reads of all gaps are added up.

| `reason` | State | When |
| --- | --- | --- |
| `confirmed` | actionable | Every check below passed |
| `reader_changed` | refresh | The comparison saw another process, connection, selection or image, or the latest capture was taken on another connection |
| `comparison_unbound` | refresh | The action sample names another reader than the one serving now, or was taken before the latest capture |
| `comparison_expired` | refresh | The action sample is older than `max_age`, from before the briefing or from the future |
| `comparison_missing`, `missing_sample`, `unbound_sample`, `invalid_sample_time` | refresh | There is no usable comparison, or a sample does not name its job, command or target. An unfamiliar shape counts as missing |
| `session_unknown`, `image_unknown`, `revision_unknown` | refresh | That part of a sample is missing or cannot be read. This includes a support inventory without a checksum, approvals or a single head |
| `receipt_missing` | refresh | A part of the receipt or of the briefing is missing or cannot be read, or the briefing is not a complete and confirmed observation |
| `receipt_unbound`, `receipt_unconfirmed`, `receipt_expired` | refresh | No connection is named for the latest capture, it confirms no delivery in scope, has a field that cannot be read or lies outside the time since the briefing, or it is older than `max_age` |
| `revision_stale`, `revision_changed` | rejected | The serving reader served another revision than the one pinned at the briefing, or than it served in the earlier sample |
| `support_stale` | rejected | The support was withdrawn or replaced, or a pinned approval ran out |
| `approval_changed` | rejected | The approvals or the approved note checksum differ from the ones pinned at the briefing, even for the same revision, a pinned approval was issued after the first delivery, or a capture read another note version or other records |
| `review_expired` | rejected | The review inside the packet ran out. Its expiry is exclusive and independent of the approvals |
| `image_unselected`, `command_unsupported` | rejected | The attached image is not the selected one, or cannot run the command, now or at the briefing |
| `runtime_stale`, `runtime_incompatible`, `memory_disabled` | rejected | A capture that counts shows an older release or a stale lookup, another identity, vault or major or newer release, or memory switched off |
| `packet_changed`, `packet_unsupported` | rejected | The request differs from the bytes the recipient confirmed at the briefing, or is not the original with exactly `memory_brief` and `memory_review` appended |
| `binding_changed` | rejected | A sample, a capture or the review names another job, attempt, worker, endpoint, target, command or repository than the briefing, or a capture or the review another one than a fresh sample |
| `access_withdrawn`, `access_unconfirmed` | withheld | A plain `False` on the handoff, an assignment or an inventory, or a denied lookup in a capture. Anything else that is not `True`, or a record passed as `WITHHELD` |

A comparison computed a little earlier is not trusted blindly. The action sample and the
latest capture are checked again for `now`, so an approval that ran out in between is
rejected.

Run the reads of a refresh through `memory.preflight` so that an outage costs a bounded
wait. A `denied` report is a withdrawal, so pass `authorized=False`. After a `degraded`
report pass `None` for whatever could not be read. The task continues without the
references in both cases.

### What it cannot do

- It trusts the launcher. It cannot tell that a receipt was labelled with the wrong
  connection, that a comparison does not belong to the sample or the capture passed with
  it, that they were replayed with new times, that the reader was switched away and back
  between samples, which reader answered the first capture, or that the `Briefing` or the
  original were rebuilt later.
- It keeps no state. A packet that was `rejected` at one handoff can be `actionable` at a
  later one, for example when a reader serves the approved revision again.
- It covers the packet that `prepare` builds and `capture` can confirm, with one
  `memory_brief` and its `memory_review`. A packet of
  [render or render_packet](../assignment_evidence/README.md) with `evidence_references`
  is `packet_unsupported`.
- A capture cannot tell a reader that now returns other references from a delivery that
  nobody confirmed. Both are `receipt_unconfirmed`, as is a lookup that found no record or
  did not finish, and such a packet stays in `refresh` until the worker is briefed again.
  The same holds for a reader that serves other records than the pinned ones.
- An old observation is no evidence either way. A withdrawal that only a sample older than
  `max_age` shows is a gap, and the new sample that a refresh asks for decides.
- It decides what the next request carries. It cannot take back what a worker already read
  and cannot make a worker heed the notice.
- A capture and a sample each last `max_age` seconds. A long task has to capture and sample
  again before a later handoff.
- `memory_notice` is a local proposal that no other directory reads. It adds 43 bytes at
  most to the serialized original.
- Only synthetic records were run. The readers are Python scripts that answer over a pipe
  and the launcher turns their answers into the status and note of the existing fixtures. No
  installed reader, hosted client, live service, credential, model or production access was
  tested.

## Possible next steps

These would change other directories and are proposals only. `Brief` could name
the cause of `unavailable`. `Coordinator.commit` could say when no append was
sent, which would remove the needless reconciliation above. The receipt of
`capture` could carry the launch and connection IDs, a digest of the delivered
request and the approvals it was checked against, and `compare_use` could say why
a runtime is `stale` and tell a different brief from an unconfirmed delivery.
`consume` would then need neither the launcher's word for the connection nor a second
look at the receipt.
