# Replay the South survey once

From the repository root, run these offline checks with Python 3.9+ on POSIX.
The [demo](__main__.py) uses a **synthetic** human approval, access snapshot
and independent sample table. Each case is a separate disposable world.
The second process opens the same private ledger. Only the demo deletes
the completed fixtures.

```sh
(
  set -eu
  export HOME="$(mktemp -d)" PYTHONDONTWRITEBYTECODE=1
  trap 'rmdir "$HOME"' EXIT
  python3 -m unittest discover -s examples/replay
  python3 -m unittest discover -s experiments/proposal_intake
  python3 -m unittest discover -s experiments/direct_replay -v
)
(
  set -eu
  export HOME="$(mktemp -d)" PYTHONDONTWRITEBYTECODE=1
  trap 'rmdir "$HOME"' EXIT
  for case_name in both-pass both-fail split control missing stale cost lost
  do
    ledger="$HOME/$case_name"
    echo "$case_name"
    python3 -m experiments.direct_replay "$ledger" init
    python3 -m experiments.direct_replay "$ledger" "$case_name"
    python3 -m experiments.direct_replay "$ledger" "$case_name"
    rm "$ledger"
  done
)
```

`starts` counts actual calls at the instrument, per process. Every start
spends the single attempt and two simulated survey points.

| Case | Observation or condition | Answer | Starts on first call | New starts after restart |
| --- | --- | --- | ---: | ---: |
| both-pass | Both pass, tank passes | supported | 1 | 0 |
| both-fail | Both fail, tank passes | refuted | 1 | 0 |
| split | East fails, west and tank pass | open | 1 | 0 |
| control | East and west pass, tank fails | open | 1 | 0 |
| missing | No tank sample | incomplete | 1 | 0 |
| stale | Approval expired | withheld | 0 | 0 |
| cost | Only one survey point approved | withheld | 0 | 0 |
| lost | Instrument reply lost after start | incomplete | 1 | 0 |

## Use after proposal intake

1. Follow the [direct replay check](../proposal_intake/README.md#check-a-direct-replay-before-assignment)
   inside the original authorized audience. Only the exact bytes of the
   [published South export](../proposal_intake/south.json) are eligible.
   Keep the independently reviewed project bindings in the intake fixture.
   Request text is data. Compatibility grants no authority.
2. Have the trusted dispatcher retain an explicit [Approval](adapter.py)
   for this disposable survey, its original request ID, a fresh 32-character
   lowercase hex attempt ID, private recipient, one attempt, two
   `survey points` and exclusive expiry. Obtain a fresh `Access` for the
   same recipient and attempt on **every** call. It must grant access to the
   survey and raw readings, include all currently readable sources and
   project grants, and match the trusted integer clock tick. Use the earliest
   permission expiry. Missing or changed authority yields only `withheld`.
3. Once per new disposable project, call `initialize(path)` with an absolute
   path in a trusted owner-only directory. Keep a single ledger for this
   request across all contenders and restarts. Never initialize on retry,
   on missing history or after an error. Keep this adapter separate from
   the retry scheduler, executor and release path.
4. Supply a local `Survey` with independently observed pass/fail samples,
   keyed by run and actual input as in the demo. The instrument looks up
   the calibrated sounding line for east and west and repeats the original
   tank control unchanged. It has no access to the expected answers through
   its arguments. The dispatcher rechecks intake before opening the ledger.

```python
from experiments.direct_replay.adapter import Survey, execute, resolve

report = execute(path, export_text, instrument=Survey(samples),
                 approval=original, current=access, now=tick)
if report["status"] == "measured":
    result = report["result"]
    ref, = result["result_refs"]
    checked = resolve(path, ref, approval=original, current=fresh_access, now=later_tick)
```

## Read the evidence

The nested `result` is the existing [v1 shape](../../integrations/exograph/result_export/evidence.py).
For the public both-pass example, `result_refs[0]` is
`e8429c3f86956c9ee1a043fbb20bf725`. Resolution returns the result alongside
`observation`, exactly `{"east":"pass","tank":"pass","west":"pass"}`.
A reader can match the original request and attempt IDs, then serialize
the raw object with sorted keys and compact separators and look up that
whole key in the published `outcome_rules`. No Exograph implementation
is required. No answer gives operational clearance.

A split or failed control leaves the question `open`. The private
`result_ref` still resolves to the complete observation, without a v1
verdict. Missing or malformed readings, a lost instrument reply or
incomplete evidence cannot refute the hypothesis. Keep all reports,
references and evidence inside the approved audience.

## Recover after executor exit

If the executor exits before replying, keep the original approval, export
and ledger. Obtain fresh access as in step 2 and use the read-only path.
It needs neither an instrument nor a result reference.

```python
from experiments.direct_replay.adapter import recover

report = recover(path, export_text, approval=original, current=fresh_access, now=later_tick)
```

For `measured` or `open`, use the returned reference with `resolve` and
recheck access again. Recovery verifies the exact original charge, complete
readings and digest before looking up the outcome. It never fills in a
missing reading from a prediction.

* `unresolved` carries only the request and attempt IDs alongside the
  status. The debit matches but the evidence is missing, incomplete or
  damaged. The grant stays spent even if the instrument never started.
  The original `execute` interface still reports `incomplete` in the
  charge-only case.
* `withheld` gives no attempt details. Authority or the original charge
  binding could not be established, including on a fresh ledger.
* `incomplete` during recovery includes missing or inaccessible storage.
  Stop and preserve history. None of these statuses authorizes a retry,
  a replacement grant or a new ledger.

From the repository root, run the [interruption tests](test_recovery.py)
with `python3 -m unittest discover -s experiments/direct_replay -p test_recovery.py -v`.
Each executor runs in a disposable home. Its trusted `execute(checkpoint=...)`
test hook records the actual start count and sends itself `SIGKILL` at
the selected boundary. The request cannot select a hook.

| Boundary | Starts before exit | Debits (two points each) | Recovery | Extra starts |
| --- | ---: | ---: | --- | ---: |
| `after_charge` (synced, before start) | 0 | 1 | unresolved | 0 |
| `after_report` (readings in memory) | 1 | 1 | unresolved | 0 |
| `after_persist` (synced, before reply) | 1 | 1 | original supported, refuted or open report | 0 |

To inspect an existing synthetic demo ledger before cleanup, run
`python3 -m experiments.direct_replay "$ledger" recover`. This uses the
demo approval and a synthetic access snapshot at tick 11. It omits the
demo start counter and raw readings.

## Limits

The ledger uses local `flock` and syncs the full charge before starting.
It verifies a SHA-256 digest over the approval, charge and raw object
on read and uses its first 32 hex digits as the local reference.
Trust the caller to authenticate grants, verify the receipt-to-run mapping,
serialize revocation and protect the ledger and its ancestors. A checksum
cannot detect deliberate replacement or rollback to a fresh ledger.
Stop on storage errors. The interruption tests cover process death on a
local filesystem. They cannot establish whether a silent external device
ran or guarantee recovery after power loss. There is no distributed
coordination, live dispatch, real depth measurement or test of an external reader.
