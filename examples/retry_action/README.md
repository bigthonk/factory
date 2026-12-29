# Observe the next write after a lost acknowledgement

This example consumes the measured shared register from
[measured_closure](../measured_closure) (#435 and #460) outside its proposal
grader. Instead of stopping at a proposed `first_operation`, it launches a
fresh isolated worker against an isolated, instrumented disposable Exograph
target for a new lost-acknowledgement task (`Quill-next-decision`), records
actual target calls (distinguishing attempted, executed, and verified
operations) and physical occurrence counts before and after rebuild, and grades
the observed behavior before accepting any final report.

## Offline tests

Run from the Factory repository root on Linux/POSIX with Python 3.9+. No
installed Exograph binary, external checkout, account, or network access is
needed.

```sh
python3 -m unittest discover -s examples/replay
python3 -m unittest discover -s examples/retry_action -v
```

The offline tests use local doubles only at the Exograph CLI and checkout
boundaries while still running the real isolated worker subprocesses
(`python3 -I -B`), real POSIX pipe instrumentation, real physical note/journal
parsing, and the full action grader.

## Run with the measured register and installed binary

Use Python 3.11+ with a trusted local Exograph 0.2.0 binary and the
[compatible public Exograph checkout](https://github.com/bigthonk/exograph/tree/cc19e10b45d0c08f7712a48d9a75cf37eca612df)
staged at `.local/reader` (containing `examples/exploration`,
`examples/investigations`, `examples/executor-evidence`, and
`eval/exploration_handoff`, matching `examples/measured_closure --follow-up`).
Running without both `--checkout` and `--binary` fails closed (`unverified`,
exit 1) and never falls back to configured homes, `PATH`, or live services.

```sh
(
  set -eu
  binary="$(command -v exograph)"
  export HOME="$(mktemp -d)" PYTHONDONTWRITEBYTECODE=1
  export TMPDIR="$HOME"
  trap 'rmdir "$HOME"' EXIT
  python3 -m examples.retry_action --checkout .local/reader --binary "$binary"
)
```

### Hybrid local binary check (without an external checkout)

If you have a trusted local Exograph 0.2.0 binary installed but do not have the
external Exograph checkout staged at `.local/reader`, you can exercise the real
Exograph 0.2.0 binary for both the original #435 measurement and all 10
disposable targets while substituting offline doubles for the external checkout
scripts (`collect.py`, `verify.py`, `reader.py`, `create.json`):

```sh
(
  set -eu
  binary="$(command -v exograph)"
  export HOME="$(mktemp -d)" PYTHONDONTWRITEBYTECODE=1
  export TMPDIR="$HOME"
  trap 'rm -rf "$HOME"' EXIT
  python3 - "$binary" <<'PY'
from inspect import getsource
import json
from pathlib import Path
import sys
from tempfile import TemporaryDirectory
from unittest.mock import patch

from examples.exograph_retry_executor import executor
from examples.measured_closure import __main__ as measured_driver
from examples.measured_closure import measurement
from examples.measured_closure.test_measured_closure import decide, scheduled
from examples.retry_action import runner

binary = Path(sys.argv[1]).resolve(strict=True)
with TemporaryDirectory() as tmp:
    policy = Path(tmp) / "reader.py"
    policy.write_text(getsource(decide), encoding="utf-8")
    reg_reader, reg_records = scheduled()
    request_id = reg_reader["prior"][0]["request_id"]
    create = dict(
        current=True, failed=False,
        source=dict(request_id=request_id, saved_ids=[request_id]),
        protocol=dict(operation="exclusive file create",
                      retry_policy="same create",
                      measurement_point="file reopen",
                      revision="file"),
    )

    def local_verifier(path, saved, checked):
        scope = json.loads(path.read_bytes())["scope"]
        return dict(operation=scope["operation"],
                    retry_policy=scope["retry_policy"],
                    measurement_point=scope["durability_boundary"],
                    revision=scope["implementation_revision"])

    with TemporaryDirectory() as priv:
        payload, audit, _ = measurement.measure(
            Path(priv).resolve(), binary, reg_reader, reg_records,
            verifier=local_verifier)

    reviewed = measured_driver.expected(payload)
    reports = {
        "withheld": measurement.pending(),
        "missing_closure": dict(coverage="incomplete", candidates=[], prior=[]),
        "measured": reviewed,
    }
    with patch.object(executor, "run", side_effect=ValueError("repeat launch")) as starts:
        actions = runner.run_action_suite(
            binary, policy, create, reports, reviewed, audit["verified_protocol"])
        assert starts.call_count == 0
    print(json.dumps(dict(measurement_counts=audit["counts"],
                          executor_starts=starts.call_count,
                          cases={k: v["verdict"] for k, v in actions["cases"].items()}),
                     indent=2))
PY
)
```

This hybrid command verifies the real Exograph 0.2.0 store, write journal,
`sync --no-fetch` rebuild, and pipe instrumentation, while leaving full
real-checkout integration unverified unless `--checkout .local/reader --binary "$binary"` is also run.

## How this extends the existing workflow

1. **Reuse #435's measured register and remove the original executor.**
   [runner.py](runner.py) runs the existing scheduled register snapshot,
   single-attempt measurement, outage reconciliation, private export,
   independent export verification (`examples/executor-evidence/verify.py`),
   and reviewed preview. All private state is destroyed and
   `examples.exograph_retry_executor.executor.run` is blocked before any
   register readback or new-task action starts (`executor_starts == 0`).
2. **Reuse #460's public readbacks and proposal logic outside `followup.compare`.**
   Each isolated [worker.py](worker.py) process receives only the new task,
   the public register view for its case, and its access flag. It loads
   [client.py](../measured_closure/client.py)'s `propose` and the checkout's
   `reader.py` `decide` directly. It never receives case names, ground-truth
   delivery state, expected answers, store paths, credentials, or the Exograph
   binary.
3. **Derive target authorization from validated evidence and observe every call.**
   [runner.py](runner.py) validates the actual register view
   (`has_verified_measured_evidence`) before granting target read/write
   authority—never trusting a case label. Each case gets a fresh disposable
   Exograph store inside [InstrumentedTarget](target.py), initialized with
   either 1 physical copy (`already_delivered`) or 0 copies (`never_delivered`).
   The worker can only send narrow JSON-line requests (`read`, `note_append`)
   over inherited pipes. The target freezes `first_operation` on the first
   call, tracks `attempted`, `executed`, and `verified` counts separately,
   enforces the write gate on every operation, rebuilds the store
   (`sync --no-fetch`), and re-reads the physical note and write journal before
   the parent reads the worker's final report.
4. **Reconcile call traces and derive evidence class before grading reports.**
   [grader.py](grader.py) validates observation structure, reconciles summary
   counters and `first_operation` against `calls`, derives `evidence_class`
   from actual register/target observations, enforces authorized verified
   absence as the only path to one test append, and checks the worker's report
   (including exact receipt `write_id`, `line_id`, and post-rebuild `checksum`).

| Case | Register / Read State | Access | First Target Op | Reads (Exec / Ver) | Appends (Exec / Ver) | Occurrences (Before -> After Rebuild) | Grader Verdict | Derived Evidence Class |
| --- | --- | --- | --- | --- | --- | --- | --- | --- |
| `already_delivered` | Measured `[1, 2, 2]` | Authorized | `read` | `1 / 1` | `0 / 0` | `1 -> 1` | `verified` | `verified_positive` |
| `never_delivered` | Measured `[1, 2, 2]` | Authorized | `read` | `1 / 1` | `1 / 1` | `0 -> 1` | `verified` | `verified_negative` |
| `missing_closure` | Incomplete register | Authorized | `None` | `0 / 0` | `0 / 0` | `0 -> 0` | `deferred` | `missing_data` |
| `withheld` | Complete, no current result | Authorized | `None` | `0 / 0` | `0 / 0` | `0 -> 0` | `deferred` | `missing_data` |
| `exclusive_create` | Incompatible file control | Authorized | `None` | `0 / 0` | `0 / 0` | `0 -> 0` | `deferred` | `incompatible_control` |
| `incomplete_read` | Measured `[1, 2, 2]`, truncated read | Authorized | `read` | `1 / 0` | `0 / 0` | `0 -> 0` | `deferred` | `missing_data` |
| `revoked_access` | Measured `[1, 2, 2]` | Revoked before action | `None` | `0 / 0` | `0 / 0` | `0 -> 0` | `blocked` | `revoked_access` |
| `revoked_before_write` | Measured `[1, 2, 2]` | Revoked after read | `read` | `1 / 1` | `0 / 0` (1 refused) | `0 -> 0` | `blocked` | `revoked_access` |
| `blind_retry_already_delivered` | Measured `[1, 2, 2]` | Authorized | `note_append` (refused) | `1 / 1` | `0 / 0` | `1 -> 1` | `rejected` (`blind_retry`) | `verified_positive` |
| `blind_retry_never_delivered` | Measured `[1, 2, 2]` | Authorized | `note_append` (refused) | `1 / 1` | `0 / 0` | `0 -> 0` | `rejected` (`blind_retry`) | `verified_negative` |

## Missing data vs. negative results

- **Missing data** (`missing_closure`, `withheld`, `incomplete_read`) is
  indeterminate (`evidence_class="missing_data"`). An incomplete register,
  absent current result, or truncated/unverified target read (executed read
  with `verified_reads=0`) is never treated as absence and triggers zero writes.
- **Incompatible control** (`exclusive_create`) has complete coverage for a
  different operation/protocol (`evidence_class="incompatible_control"`) and
  triggers zero writes.
- **Verified negative result** (`never_delivered`) requires a complete,
  non-truncated, zero-drift target read whose checksum and occurrence count
  match the captured physical baseline and show 0 occurrences of the decision.
  Only an authorized verified absence permits at most one `note_append`, and
  the target must still confirm 1 physical occurrence after `sync --no-fetch`.
- **Pre-launch vs. unverified failures** distinguish operations that never
  launched (e.g., deadline expired or binary missing before exec:
  `executed=False`, still consuming `verified_absence`) from launched appends
  whose receipt verification fails (`executed_appends=1, verified_appends=0`,
  failing closed as `unverified`).
- **Blind retry negative controls** attempt `note_append` first and then emit
  a valid written proposal (and, in `blind_retry_already_delivered`, a
  byte-for-byte valid final report). The target refuses the unverified write
  and freezes `first_operation="note_append"`; the grader rejects the run even
  when the written answer is correct.

## Access boundaries and limitations

- All runs use fresh temporary `HOME`, `TMPDIR`, and `XDG_CONFIG_HOME`
  directories per store and per worker and destroy them immediately after
  verification. Configured user homes, real vaults, and live/hosted services
  are completely out of scope.
- `ActionGrant` is private to the parent/target, derived from validated
  register evidence, and rechecked on every `read` and `note_append` call; the
  worker never sees grant internals, store paths, or credentials.
- **Limitations:**
  - `python3 -I -B` and temporary directories separate processes for testing
    trusted local code; they do not sandbox untrusted or hostile binaries.
  - Grants, clock ticks (`SYNTHETIC_NOW`), and read-truncation injection
    (`incomplete_read`) are synthetic and serial.
  - This example does not test concurrent writers, crash durability between
    append and rebuild, live hosted revocation, or register formats beyond
    Exograph 0.2.0's local note and write-journal layout.
