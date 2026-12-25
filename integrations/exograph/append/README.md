# Commit an approved handoff

Run from the repository root with Python 3.9+ and the standard library.
The tests use temporary SQLite files and a synthetic in-memory tool.
Concurrent threads open separate connections. Exceptions simulate crashes
before and after append, with normal connection cleanup on unwinding.

```sh
python3 -m unittest discover -s integrations/exograph/append
python3 -m unittest discover -s examples/replay
```

Expect 17 coordinator tests and 4 replay tests, both ending in `OK`.

## Local interface proposal

A trusted caller configures the repository, journal file, approval lookup and
tool. For example, the following uses the fictional note from the tests.

```python
from pathlib import Path
from tempfile import TemporaryDirectory
from integrations.exograph.append import Coordinator
from integrations.exograph.append.test_append import APPROVED, ENTRY, Note

policy = {ENTRY.attempt: APPROVED}
note = Note()
with TemporaryDirectory() as directory:
    journal = Path(directory) / "journal.sqlite"
    coordinator = Coordinator(journal, "sample/export", policy.get, note)
    print(coordinator.commit("team", 7, ENTRY))
    print(coordinator.commit("team", 7, ENTRY))
    print(len(note.snapshot.records))
```

Expect `verified` twice and `1`. The only allowed vault is `team`. A lowercase
owner/project slug and a positive issue number determine the note path,
here `repositories/sample/export/issues/7.jsonl`.

* Allocate one unique attempt ID and evidence ID per handoff. Preserve both
  across restarts, retries and redeliveries. Both IDs and the author must
  each match `[A-Za-z0-9._:-]{1,128}` in full, including in every existing
  record. Content must be nonblank. The lookup must independently
  approve the exact destination, IDs, author and content. It runs again
  before each append. The tool must enforce access and author identity at
  execution time, including on delayed requests.
* `read` returns a complete authorized snapshot, possibly stale. A nonempty
  checksum identifies exactly that version, including all records and
  their tool-supplied attribution. Only a missing note has checksum `None`.
  Denied or partial reads must raise an error. A matching string inside
  another author's content has no significance.
* `append` atomically checks the expected checksum and adds one structured
  record, including its IDs, or raises `ChecksumConflict`. With `None` it
  must create only if absent. The note is append-only. The tool must never
  reuse versions, truncate history or accept an author from untrusted text.
  These guarantees keep a stale read or a late request from duplicating a
  record. An unconditional write API cannot support this protocol.

Share a durable local journal among all writers. SQLite commits the IDs
and a digest binding the destination, author and content before tool I/O.
A second transaction holds the writer lock across delivery, serializing
even unrelated notes in this small proof. SQLite's default busy timeout
is five seconds. Lock contention beyond that can return `review` before
the first tool call. A crash releases the lock. The
next delivery reconciles the note against the same IDs. Verified attempts
get a separate receipt and become read-only on redelivery. No note content,
tool diagnostics or approval records are journaled.

Each delivery allows four reads and two conditional appends. Adapters must
bound individual calls, translate timeouts to the built-in `TimeoutError`
and signal access denial with `PermissionError`.
A timeout, connection failure or checksum conflict
requires another read before retry. After a normal return or an unexpected
append error, only reads remain for that delivery. `verified` requires one
exact attributed record on read-back. `denied` signals rejected input,
approval or access. `review` covers unresolved outcomes, inconsistent
records and unavailable storage. Neither failure status rules out an
earlier write. No status grants permission.
