# Local worker leases

Run the synthetic tests from the repository root with Python 3.9 or newer.

```sh
python3 -m unittest discover -s workers -v
```

The tests use the standard library, temporary directories and a fake clock.
They run offline without a model, account, Git checkout inside the workspace
or remote writes.

## Recovering an attempt

Give each `Leases` client the same existing, disposable directory. SQLite
stores the clock and attempt history there. A write transaction starts before
checking eligibility, so concurrent claims for the same issue have one winner.
Opening another client after a restart preserves deadlines and retry counts.

```python
from pathlib import Path
from tempfile import TemporaryDirectory
from workers.leases import Leases

with TemporaryDirectory() as root:
    leases = Leases(Path(root))
    first = leases.claim("A")
    leases.advance(5)
    replacement = leases.claim("A")
    assert not leases.complete(first.attempt_id)
    assert leases.complete(replacement.attempt_id)
```

- `claim(issue)` returns a fresh attempt ID and empty workspace, or `None`
  if ineligible. Only expiry permits a retry, up to two retries per issue.
- Time starts at zero. Only `advance(minutes)` moves it. A lease expires
  exactly five minutes after the claim or last accepted `heartbeat(attempt_id)`.
- `complete(attempt_id)` and `cancel(attempt_id)` end the issue. These
  operations and heartbeats return `False` for unknown or inactive attempts.
  Expiry prevents late results from counting. It cannot stop a running process,
  so a replacement always works in a separate directory.
- Wait for the worker to stop before calling `cleanup(attempt_id)` so it
  cannot lose its working directory mid-write. Cleanup returns `True` only
  when it removes an empty, inactive directory. It keeps all files in place,
  including hidden and uncommitted edits. The test fixture disposes of the
  entire root only after checking preservation.

The directory name is the attempt ID. A crash between directory creation
and database commit can leave an unclaimed directory. Cleanup skips unknown
directories.

These calls are local to the simulation. Completion records a worker result
and grants no authority to land a change. The shared replay format is unchanged.
