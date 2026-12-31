# Verify a retry closure with a fresh reader

Use this check after the [dated Quill preview](../../integrations/exograph/trial_closure/README.md#dated-sample-compatibility)
to test whether a second reader can recover the result from the shared notes
alone. Each case starts its own synthetic trial. Run from the Factory root
with Python 3.9+ on Linux.

## Offline tests

```sh
(
  set -eu
  export HOME="$(mktemp -d)" PYTHONDONTWRITEBYTECODE=1
  export TMPDIR="$HOME"
  trap 'rmdir "$HOME"' EXIT
  python3 -m unittest discover -s examples/replay
  python3 -m unittest discover -s integrations/exograph/trial_closure
  python3 -m unittest discover -s examples/closure_delivery -v
)
```

These tests exercise the real Factory preview with simulated executor
observations. They use local doubles for note appends and reader replies.
They cannot establish delivery.

## Run the actual reader

Select a trusted local [Exograph checkout at the public fixture revision](https://github.com/bigthonk/exograph/tree/1a75e47499173657a382ac50b988aa8ad31c5d32/examples/exploration)
and a trusted portable Exograph 0.2.0 executable. The example below assumes
the checkout is at `.local/reader` and the selected executable is on PATH.
Change both assignments as needed. The checkout must include the exploration
test harness, collector and sibling investigations example. This runs code
from both selected inputs. The check never installs or fetches either one.

```sh
(
  set -eu
  binary="$(command -v exograph)"
  checkout=.local/reader
  export HOME="$(mktemp -d)" PYTHONDONTWRITEBYTECODE=1
  export TMPDIR="$HOME"
  trap 'rmdir "$HOME"' EXIT
  python3 -m examples.closure_delivery --checkout "$checkout" --binary "$binary"
)
```

Exit 0 means all five comparisons passed. Inspect each case's `delivery`
and the actual `reader` report. Only the first two cases establish delivery.
Every row must have zero candidates.

| Case | Delivery | Coverage | Prior result |
| --- | --- | --- | --- |
| Two durable copies | verified | complete | supported, [1, 2, 2] |
| Idempotent retry | verified | complete | refuted, [1, 1, 1] |
| Closure removed after transfer | unverified | incomplete | none |
| Receipt moved from Quill to Atlas after transfer | unverified | incomplete | none |
| Current destination changed to Atlas before preview | withheld | complete | pending |

Missing tools, a timeout, reader diagnostics, malformed output or any
unexpected comparison give `unverified` and exit 1. Running without paths
also exits 1. Hold the request for reconciliation. Only the measured
single-copy result refutes duplication in this trial.

## What crossed the boundary

1. The unchanged [sample](../../integrations/exograph/trial_closure/sample.py)
   recovers a simulated lost reply. The driver checks the preview against the
   original offer, findings, reserved IDs and expected measurement. Only
   `request`, `receipt` and `closed` may leave this step. Changing the
   destination must withhold all three.
2. The upstream fixture creates two temporary roots. In the writer, the
   first three public findings resolve the scheduled request's aliases.
   Its exact dated line must match the original request reference. On denial
   the public fixture alone supplies that pending request. Otherwise the
   preview supplies the matching request, Quill receipt and history closure.
   Only the four named Markdown notes are copied. Private approvals, executor
   state, indexes and writer configuration stay behind.
3. After the writer is gone the selected binary rebuilds the reader index
   with `sync --no-fetch`. A separate Python process runs `collect.py`
   as the fixture's second reader across Quill, Atlas and Loft in the
   synthetic org vault. The driver compares the exit code and entire JSON
   report, including the request, receipt and closure citations, one
   attempt, original output reference, counts, outcome and limitations.

This checks the 2026-03-20 sample only. It accepts no existing vault root,
private preview or arbitrary destination. It relies on trusted local code
and the fixture's synthetic sharing permissions. A successful read grants
no permission to publish. It says nothing about concurrent revocation, a
hosted deployment, other register formats or actual transport between hosts.
