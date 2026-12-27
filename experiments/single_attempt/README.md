# Schedule the lost-reply retry once

Run from the repository root with Python 3.9+. The offline tests simulate
the executable at the subprocess boundary. They use real temporary notes,
journals and SQLite ledgers, with no installation or account required.

```sh
(
  set -eu
  export HOME="$(mktemp -d)" PYTHONDONTWRITEBYTECODE=1
  trap 'rmdir "$HOME"' EXIT
  python3 -m unittest discover -s examples/replay
  python3 -m unittest discover -s experiments/proposal_intake
  python3 -m unittest discover -s experiments/repeat_guard
  python3 -m unittest discover -s scheduling/exploration
  python3 -m unittest discover -s scheduling/exploration/compatibility
  python3 -m unittest discover -s examples/exograph_retry_executor
  python3 -m unittest discover -s experiments/single_attempt -v
)
```

## Optional disposable measurement

Check the installed Exograph 0.2.0 executable independently before supplying
its absolute path. This command uses only the synthetic approval and a fresh
history for a new disposable store. It exits nonzero without a measurement.

```sh
(
  set -eu
  binary="$(command -v exograph)"
  export HOME="$(mktemp -d)" PYTHONDONTWRITEBYTECODE=1
  trap 'rmdir "$HOME"' EXIT
  python3 -m experiments.single_attempt --binary "$binary"
)
```

The [replay](__main__.py) uses the unchanged [published offer](../proposal_intake/retry.json)
and [compatibility fixture](../../scheduling/exploration/compatibility).
Both plans see one allowed attempt, two simulated tokens and 360 request
seconds. The allocation and grant have 120 seconds remaining.

| Executor | Attempts needed | Peak simulated tokens | Worker-seconds needed | Result on 0.2.0 |
| --- | ---: | ---: | ---: | --- |
| Original set simulator | 2 | 4 | 120 | Incompatible, no reservation |
| `exograph-0.2.0-refresh-v1` | 1 | 2 | 60 | One settlement, two physical copies, `supported` |

Resubmission returns `equivalent`. The simulator ran only on the preflight
copy. No file control or read-first control was scheduled.

## Use from the dispatcher

1. Keep one dedicated [Scheduler](../../scheduling/exploration) and one serial
   owner through settlement. Supply the original trusted budget JSON used
   to create it. Call `begin` with current capacity observations and the
   approved Quill route as in the compatibility fixture. Check ownership,
   conflicts, destination access and authorization independently.
2. For an explicitly approved refresh-and-retry trial, replace the ordinary
   offer/claim call with the following [adapter](adapter.py). Use fresh
   executor-readable sources, the independently approved policy and the
   complete mutable project history. Only a known fresh fixture starts with
   an empty list. Keep inputs, history and results within the authorized
   audience.

```python
from examples.exograph_retry_executor.executor import Approval, RETRY
from experiments.single_attempt.adapter import schedule

report = schedule(trial, budget_json, offer, current=current,
                  approval=Approval(policy, RETRY), history=history, binary=binary)
```

3. Intake pins the original request, procedure and source revisions. The
   [repeat guard](../repeat_guard) must say `new` for the same hypothesis,
   model and fixture used by the [note executor](../../examples/exograph_retry_executor).
   The offer cannot select a profile, route or binary. The local profile
   checks its own whole-run bound against every remaining limit from
   preflight, including the exact grant window. A compatible plan can
   still be deferred by pressure, priority, quota or outside reservations.
4. On admission the scheduler reuses the local investigation registered
   under the unchanged request ID. One claim covers setup, the first
   decision append with its reply discarded, a fresh checksum read, one
   retry and verification after index rebuild. The executor repeats the
   authorization checks and records the same attempt in project history.
   The adapter advances one minute to settle the observed result and
   leaves capacity unknown. Do not claim or settle again for this offer.
5. Only `measured` has a copy count. Two verified copies support duplication
   and one refutes it for this fixture. An outage, including a timeout or
   incomplete read, consumes the same reservation and supplies no verdict.
   Retain the history for review. Never clear it to obtain another attempt.
   Denied, missing, incompatible and deferred inputs give no measurement.

The two units are a fixed synthetic debit for the whole protocol. The
route is an accounting label. No model, paid fallback or provider runs.
The scheduler clock is simulated. The executor shares a real 60-second
deadline across commands and withholds late results, but cannot interrupt
blocked filesystem calls. A disposable home cannot sandbox an untrusted
executable. This example relies on the scheduler's existing job lookup
and the original fixed budget throughout. It cannot detect all policy
changes, authenticate the caller, coordinate concurrent dispatchers or
recover after a crash. Stop on storage errors. Live billing, hosted
behavior and other versions remain unverified.
