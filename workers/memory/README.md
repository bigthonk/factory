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

The suites run 53, 60 and 4 tests and each prints `OK`. The first command runs
fictional tasks and prints exactly this.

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

## Possible next steps

These would change other directories and are proposals only. `Brief` could name
the cause of `unavailable`. `Coordinator.commit` could say when no append was
sent, which would remove the needless reconciliation above.
