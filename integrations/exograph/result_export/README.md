# Verify a saved retry after cleanup

From the repository root on POSIX with Python 3.9+, run the public example
offline. It uses the [retry adapter](../../../examples/exograph_retry_executor)
with simulated CLI responses, real temporary files and a new synthetic
history. Expect `simulated: true`, counts `[1, 2, 2]` and `supported`.

```sh
python3 -m unittest discover -s examples/replay
python3 -m unittest discover -s examples/exograph_retry_executor
python3 -m unittest discover -s integrations/exograph/result_export -v
python3 -m integrations.exograph.result_export sample
```

## Measure with a trusted local Exograph 0.2.0

Check the executable path independently first. Each `measure` invocation
commissions one **new synthetic fixture** with independent grants, reservation
and history. To recheck an existing run use only `read`. This example removes
the writer home, checks the saved bytes in another process and then discards
the example files. Omit the last two cleanup lines to retain them.

```sh
(
  set -eu
  umask 077
  binary="$(command -v exograph)"
  evidence="$(mktemp -d)"
  export HOME="$(mktemp -d)" PYTHONDONTWRITEBYTECODE=1
  TMPDIR="$HOME" python3 -m integrations.exograph.result_export measure "$evidence" --binary "$binary" > "$evidence/receipt"
  rmdir "$HOME"
  export HOME="$(mktemp -d)"
  TMPDIR="$HOME" python3 -m integrations.exograph.result_export read "$evidence" < "$evidence/receipt"
  rmdir "$HOME"
  rm "$evidence/receipt" "$evidence"/*.json
  rmdir "$evidence"
)
```

On 0.2.0 the fresh reader found two distinct decision write IDs. One decision
was present before retry, two after retry and two after rebuilding the index.
A complete `[1, 1, 1]` with a submitted retry would yield `refuted`. The
read-first and exclusive-create controls answer different questions and
cannot be exported here. A failed command exits nonzero. Missing evidence
gives `incomplete` without counts or an outcome.

## From the trusted dispatcher

1. Use the [intake and release workflow](../../../experiments/proposal_intake#before-returning-a-measurement).
   Keep the original release `Approval` for the fixed public `PREMISE` and
   [PROPOSAL](evidence.py). Reserve distinct attempt and result IDs before
   dispatch, each 32 lowercase hex digits. Retain their binding independently,
   for example with the [reservation ledger](../../../experiments/attempt_reservation).
2. Call [run](../../../examples/exograph_retry_executor#inspect-an-outage-without-repeating-the-attempt)
   for `RETRY` with the original execution policy, fresh sources, complete
   history and a fresh private `fixture` outside the executor home. At the
   trusted completion boundary keep the measured report, fixture and charged
   history row together. Index that row as the release `Result`. An outage
   stays charged and needs separate review. Never repeat a run to fill a gap.
3. Opt in with `export` below. Use a private owner-only local directory and
   supply independent recipient `Access` and the same trusted clock tick to
   each call. Obtain fresh values on every lookup. Both calls check release
   and the approved operation before touching evidence. A denied or expired
   grant gives only `withheld`.

```python
from integrations.exograph.result_export.evidence import export, resolve

binding = dict(attempt_id=attempt_id, approval=original, result=record)
receipt = export(directory, **binding, report=report, fixture=fixture,
                 current=access, now=tick)
if receipt["status"] == "exported":
    # Retain this receipt independently. The fixture is no longer needed.
    checked = resolve(directory, receipt, **binding, current=fresh_access, now=later_tick)
```

The private receipt holds the v1 `result` and a digest of the exclusive,
owner-only `<result_ref>.json` file. Keep both inside the authorized audience.
Only the separate release policy may return the opaque reference. Neither
the receipt nor a grant for that reference authorizes sharing raw evidence.
The standalone `read` command is for the authorized file owner with an
independently retained receipt on stdin. It performs no recipient access
check. Never expose it as a service or use it in place of `resolve`.

## What another reader can check

The local file preserves the original v1 request, source pins, budget,
approved scope including executor revision, vault and note. The setup
and first journal records are in `before_retry`. The retry uses the first
write's final checksum and records submission, receipt line ID and any
additional write. The rebuilt note is stored once, as its exact header
plus the ordered journal lines, each followed by LF. The reader checks
the entire synthetic note grammar, each line number and prefix checksum,
distinct write IDs and the final rebuild checksum. It then recounts
decisions excluding setup and applies the request rules. Line IDs may
repeat. No vault, recovery file, binary, shared schema change or #118
implementation is needed for read-back.

Trust the serial dispatcher to pair the actual report and reservation,
the binary and adapter to perform the retry and rebuild, and the owner
to protect the receipt, files and stable directory ancestors. The digest
detects changes against that receipt. It cannot authenticate the writer
or detect replacement of both inputs. There is no journal replay, lock,
crash recovery, concurrent revocation handling, hosted access or test of
other executable versions. Keep partial files for review on failure.
