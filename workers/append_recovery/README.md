# Recover an uncertain handoff

A worker can lose the reply after a conditional append. Repeating the append
with the latest note checksum can save a second copy. Even identical physical
lines can have the same citation ID. This optional client of the
[append coordinator](../../integrations/exograph/append/README.md) keeps the
original write condition and looks for one new, attributed record.

## Run from the repository root

Python 3.9+ and the standard library suffice for the offline tests.

```sh
python3 -m unittest discover -s examples/replay
python3 -m unittest discover -s integrations/exograph/append
python3 -m unittest discover -s workers/append_recovery -v
```

For the optional local trials, supply a trusted installed Exograph 0.2.0.

```sh
python3 -m workers.append_recovery --binary "$(command -v exograph)"
```

Each trial gets a new temporary home, an empty environment apart from its
home and temporary directory, a synthetic team and a 30 second command budget.
No account, server, model, network fetch or existing store is needed. A failed
check exits nonzero. The six JSON rows should show these results.

| Trial | Recovery | Explicit retries | Physical lines including seed | Rebuilt citations | Distinct line IDs |
| --- | --- | ---: | ---: | ---: | ---: |
| prior_identical | hold | 0 | 2 | 2 | 1 |
| dropped | retry_original | 1 | 2 | 2 | 2 |
| lost_reply | already_recorded | 0 | 2 | 2 | 2 |
| competitor | hold | 0 | 2 | 2 | 2 |
| access_lost | hold | 0 | 2 | 2 | 2 |
| replacement | already_recorded | 0 | 2 | 2 | 2 |

Each note starts with the same plain decision. The first trial adds another
plain copy and discards stdout. Neither copy carries attempt evidence. In the
others a synthetic marker carries both IDs, and the CLI stamps the author.
The harness drops one request before invoking the CLI, discards the reply to
a successful write, substitutes a second writer with the same marker, or
removes the original writer's team access after the save. In that last case
the CLI reports `not_found` on the same writer's read. Recovery stops there.
The replacement trial discards the sender and its attempt in the same Python
process. A renamed scope must hold, then two new clients must independently
confirm the write. The offline process-exit test below covers actual process
loss with a synthetic tool.

Only after the decision and any explicit retry does a separate observer
compare physical bytes across a fresh `sync --no-fetch` index build. It checks
each detailed search hit against the physical line, number, checksum, scope,
author and distinct journal write ID. The observer uses a team member who
still has access. The worker never sees the observer's evidence. This tests
serial fault injection on one installed version. It does not measure hosted
permissions, real packet loss, simultaneous CLI processes or crash durability.

## Use with a worker

At the point where an approved handoff would call `Coordinator.commit`, use
`send_once` from the **first** delivery. The unwrapped coordinator can retry
internally on a new version. Wrapping it after the fact cannot undo that.
The following uses the coordinator's synthetic tool and an existing note.

```python
from pathlib import Path
from tempfile import TemporaryDirectory
from integrations.exograph.append import Snapshot
from integrations.exograph.append.test_append import APPROVED, DEST, ENTRY, Note
from workers.append_recovery import Attempt, Handoff

tool = Note()
tool.snapshot = Snapshot(DEST, "initial", ())
approvals = {ENTRY.attempt: APPROVED}
scope = "sample/team/worker-a"
with TemporaryDirectory() as folder:
    handoff = Handoff(Path(folder) / "journal.sqlite", "sample/export", 7,
                      approvals.get, tool, scope=scope)
    attempt = Attempt(scope, tool.read(DEST), ENTRY)
    status = handoff.send_once(attempt)
    if status == "review":
        decision = handoff.recover(attempt)
        # Stop here. Only retry_original permits considering a separate retry.
```

* Obtain approval and read access before capturing the complete snapshot.
  Without the checkpoint below, keep the immutable `Attempt` in trusted
  storage before sending. A restarted
  worker needs that same snapshot, record and coordinator journal. Never
  reconstruct the original from a later read. The journal stores bindings
  and verification, not the snapshot.
* Bind `scope` independently in trusted settings to the service, physical
  vault, note mapping and worker identity. Keep the same mapping and a
  dedicated shared journal for its writers. The logical destination alone
  cannot distinguish two services. Use the same authorized tool for all
  worker reads and writes. It must enforce access and attribution at execution
  time, return complete snapshots, raise on incomplete reads and enforce an
  atomic checksum comparison on an append-only note with no version reuse.
* Supply the existing exact approval lookup and stable, unique attempt and
  evidence IDs. For structured handoffs, use the approved
  [worker record](../../integrations/exograph/worker_write/record.py) and
  its tool-attributed readback. Never infer IDs from similar text, a search
  hit or the number of matches. If an adapter cannot establish attribution,
  it must omit unmarked observations from the record projection while keeping
  the full note checksum, or fail the read. Reject malformed marked records.
* In a [supervised handoff](../memory/README.md), keep the lease, approval
  and request deadlines in force for each operation. Return the usual
  `verified`, `review` or `denied` from `send_once`. Reconcile an uncertain
  result separately. This example changes no launcher or supervisor.

## Carry the baseline across replacement

Opt in **before the first delivery**. Use a private, trusted directory shared
by the supervisor across replacements, outside disposable worker workspaces.
Keep one coordinator journal per physical scope. The dispatcher supplies the
original append and evidence IDs independently of this directory, along with
the current worker lease and its repository and issue. Only the lease changes
on replacement. The service identity, note mapping and authorized author must
remain the same.

This example drops the reply after saving the record. The successor obtains
its own approval lookup. Removing that approval makes recovery hold.

```python
from pathlib import Path
from tempfile import TemporaryDirectory
from integrations.exograph.append import Snapshot
from integrations.exograph.append.test_append import APPROVED, DEST, ENTRY, Note
from workers.append_recovery import Attempt, Handoff
from workers.append_recovery.checkpoint import Checkpoint

class LostReply(Note):
    def append(self, *args, **kwargs):
        super().append(*args, **kwargs)
        raise TimeoutError

with TemporaryDirectory() as folder:
    note = LostReply()
    note.snapshot = Snapshot(DEST, "initial", ())
    scope = "sample/team/worker-a"
    active = "first"

    def owns(owner, repository, issue):
        return (owner, repository, issue) == (active, "sample/export", 7)

    def open_client(owner, policy):
        handoff = Handoff(Path(folder) / "journal.sqlite", "sample/export", 7,
                          policy.get, note, scope=scope)
        return Checkpoint(handoff, owner, owns)

    first = open_client(active, {ENTRY.attempt: APPROVED})
    assert first.send_once(Attempt(scope, note.read(DEST), ENTRY)) == "review"
    active = "second"
    ids = ENTRY.attempt, ENTRY.evidence
    assert first.restore(*ids).status == "hold"
    assert open_client(active, {}).restore(*ids).status == "hold"
    second = open_client(active, {ENTRY.attempt: APPROVED})
    assert second.restore(*ids).status == "already_recorded"
    assert len(note.snapshot.records) == 1
```

* Supply a trusted `owns(owner, repository, issue)` that checks the **current**
  assignment and lease. Only literal `True` passes. With [Leases](../README.md),
  verify the dispatcher's issue mapping as well as calling `heartbeat(owner)`.
  A heartbeat alone accepts an active lease for another task. Bound all
  callbacks and enforce access at the tool itself. These checks cannot fence
  an in-flight request after the last check.
* After the coordinator reserves the IDs and checks the snapshot, the adapter
  commits a single insert to `<journal>.recovery.sqlite` before calling append.
  It stores the append ID, original checksum, a SHA-256 digest of the ordered
  records and a digest binding these to the scope, journal device and inode,
  destination, both IDs, author and content. No note text, lease or approval
  is saved. A failed commit prevents the call. A crash after commit can leave
  a baseline even if the request never left.
* `restore` requires current exact approval and rechecks the original condition
  against at most one authorized read. It compares the saved digest with the
  whole unchanged sequence or the prefix before one exact addition. It can
  update the coordinator's verification journal. It never sends. Missing,
  damaged or conflicting proof, access loss and changed scope mean **hold**
  (unknown). Only an unchanged, complete read can yield **retry_original**.
  The checkpoint cannot reconstruct a sendable attempt. Stop for review if
  no separately retained original is available. Never rebase on a fresh read.
* Preserve both databases in place. Use a local filesystem with durable
  SQLite transactions and a private directory accessible only to trusted
  code. Digests detect inconsistent data but cannot authenticate a malicious
  rewrite or prevent rollback. Journal replacement, backup migration, ID
  reuse, cleanup and retry scheduling are outside this adapter.

Run `python3 -m unittest workers.append_recovery.test_checkpoint -v` from the
root. A child exits inside the synthetic append after recording the write.
An expired lease, another issue and a renamed scope get no tool reads.
Two authorized restores observe the single write without another send.

## Interpret the decision

`recover` allows at most one tool read and zero tool writes. It runs the
coordinator with a dry-run adapter. The coordinator can reserve IDs or record
verification locally. Its authorized append call on an unchanged snapshot
only sets a flag in the adapter. Further reads are blocked in that delivery.

* **already_recorded** requires a changed checksum, the exact previous record
  sequence and one new record matching both IDs, author and content.
* **retry_original** means a complete fresh read matched the old version
  and records and the coordinator would allow a conditional send. A delayed
  request may still arrive. After separate approval and ownership checks,
  call `Handoff.send_once(attempt)`
  at most once with the retained attempt. It checks again and passes only
  the original checksum (`decision.expected`). A stale read cannot override
  the atomic write condition. Hold another uncertain outcome for review.
* **hold** means unknown. Examples include unavailable data, absent notes,
  changed scope, denial, a reused ID, competing or unattributed writes,
  multiple new records and a stale view of a previously verified attempt.
  A hold never establishes that the request failed.

The adapter accepts existing checksummed notes with up to 10,000 records.
`send_once` allows one read, at most one conditional append and one readback
after a normal return. Timeouts and conflicts close that delivery. Callers
must bound each tool and approval call and the size of the response. The
coordinator also uses SQLite's lock timeout. This client has no scheduler,
persistent retry budget or protection against a caller replacing its trusted
snapshot. It cannot identify which transport request supplied a record if
someone else can reuse both approved IDs as the same author.
