# Lost reply on a local note

Run the offline tests from the repository root with Python 3.9+. They simulate
CLI calls and use real temporary files. No installation or account is needed.

```sh
python3 -m unittest discover -s examples/replay
python3 -m unittest discover -s examples/exograph_retry_executor -v
```

## Run the released binary

Use a trusted local Exograph 0.2.0 executable. Check the path independently
before running it. These commands assume your shell already resolves that
installation. You can also set `binary` to its absolute path yourself.
The adapter never searches for a binary or installs one.

```sh
(
  set -eu
  binary="$(command -v exograph)"
  export HOME="$(mktemp -d)" PYTHONDONTWRITEBYTECODE=1
  trap 'rmdir "$HOME"' EXIT
  python3 -m examples.exograph_retry_executor --binary "$binary"
  python3 -m examples.exograph_retry_executor.verify --binary "$binary"
)
```

The first invocation prints JSON. The second runs a fresh synthetic comparison
and independently opens both Markdown files just before cleanup. It checks
the exact lines, original request ID, attempt limit and file control. Each
invocation starts from known empty histories. Here are the observed results
for one comparison on 0.2.0.

| Separately approved fixture | Behavior after losing the reply | Physical copies |
| --- | --- | ---: |
| `RETRY` | Refresh checksum and append the identical decision once more | 2 |
| `READ_FIRST` | Verify the complete decision and suppress the retry | 1 |
| [Exclusive create](../proposal_roundtrip) | Try creating the same file again | 1 |

These measurements answer different questions. Keep the three results
separate. In particular, the file result cannot refute note duplication.
The read-first fixture tests the case where the first write landed. A
missing first save stops the trial.

## Commission one trial

A trusted serial dispatcher can call [run](executor.py) directly. The
following example uses the public synthetic authorization for the retry
fixture. Supply the absolute executable path as `binary`.

```python
from examples.exograph_retry_executor.executor import Approval, RETRY, run
from experiments.proposal_intake.__main__ import OFFER, POLICY, SOURCES

history = []  # Only for a known empty fixture history.
result = run(OFFER, current=SOURCES, approval=Approval(POLICY, RETRY),
             history=history, binary=binary)
```

* Compare an incoming offer against the fixed [premise](../../experiments/proposal_intake/__main__.py)
  through [intake](../../experiments/proposal_intake). Supply fresh source
  bindings and independent grants for Quill, Atlas and Loft. Only an explicit
  approval for one registered executor can select a policy. The offer cannot
  supply commands, paths or authority. No project data is fetched. Keep all
  evidence and history inside that authorized audience.
* Pass the complete mutable project history to the [repeat guard](../../experiments/repeat_guard)
  through `run`. Reuse it across offers. Unavailable history (`None`), pending
  work, an outage or a different fixture with the same ID requires review.
  An equivalent measurement suppresses execution. The example grants
  `READ_FIRST` its own independent synthetic fixture and history. Never
  clear a history to commission an extra attempt.
* One pending trial retains the frozen candidate envelope and ID. Both note
  calls fit inside that attempt. All commands share its 60-second deadline
  within the 360-second total. The two simulated units remain in the budget,
  with zero model usage and spend. A measurement records the scoped rule
  in history. The report exposes the observation and measurement scope.
  There is no change to v1 or to the other example's reuse registry.

## Inspect an outage without repeating the attempt

An outage consumes the attempt, even before the first process starts.
Resubmitting against that history returns `review`. Keep the private
`run` result with the authorized dispatcher. Its outage `diagnostic` contains
only `last_confirmed` and `may_have_executed`. The comparison CLI omits it.
The flag turns true at the first **decision** append launch boundary, after
the deadline check. Setup does not count. True allows for uncertainty even
if process creation fails. It proves neither a save nor a duplicate.

| Last confirmed stage | May have executed | What is known |
| --- | --- | --- |
| `attempt_charged` | false | No command has been confirmed |
| `version_checked` | false | The executable reported the expected version |
| `initialized` | false | Initialization returned successfully. Setup is still unverified |
| `seed_verified` | false or true | Only setup is verified. A timeout during the first decision append gives true |
| `append_returned` | true | The first decision command succeeded. Its reply was discarded |
| `append_verified` | true | The first decision was present in the note and journal |
| `refresh_verified` | true | The fresh read matched the first save. The retry may still be uncertain |
| `retry_returned` | true | The retry returned a response. Its receipt and storage still need checking |
| `pre_rebuild_verified` | true | The retry or suppression was checked against storage before rebuilding |
| `sync_verified` | true | A clean sync alone cannot establish the final count |
| `rebuild_verified` | true | The complete read and matching physical evidence passed within budget. The reply can still time out |

To keep a recovery fixture, use this variant of the single trial above.
Choose a fresh absolute file path under a trusted, owner-only local
directory. Keep the same history and approval. For a real handoff, keep
the directory until the authorized reader finishes.

```python
from pathlib import Path
from tempfile import TemporaryDirectory
from examples.exograph_retry_executor.executor import Approval, RETRY, recover, run
from experiments.proposal_intake.__main__ import OFFER, POLICY, SOURCES

def trial_with_recovery(binary, history):
    with TemporaryDirectory() as directory:
        fixture = Path(directory).absolute() / "attempt"
        approval = Approval(POLICY, RETRY)
        result = run(OFFER, current=SOURCES, approval=approval, history=history,
                     binary=binary, fixture=fixture)
        recovered = None
        if result["status"] == "outage":
            recovered = recover(OFFER, current=SOURCES, approval=approval, fixture=fixture)
        return result, recovered
```

By default there is no retained file. With this option, `run` exclusively
creates an owner-only file before charging or launching. An existing or
unsafe destination gives `invalid_fixture`. Only a timely verified rebuild
can populate the file with the synthetic note and a checksum bound to the
path, frozen request, source bindings and executor. The disposable home
is still removed. A late reply always withholds the verdict.

`recover` can run independently with fresh grants and source checks. It
checks the binding and recounts complete attributed lines without invoking
any command or updating history. Only `measured` gives an observation.
Missing, empty, damaged, inaccessible or mismatched evidence gives
`incomplete`. An unauthorized or changed request is withheld at intake.
Never infer `single_save` from missing data or use recovery as permission
to retry. Keep the original outage for review even after a successful read.

This local option assumes POSIX permissions, trusted ancestors and a
serial owner. The checksum detects accidental changes. It cannot authenticate
the writer or prove the rebuild independently of the trusted executor.
Recovery cannot reconstruct a missing fixture or replay the journal.
The offline deadline tests simulate a lost reply during cleanup and a
timeout during verification separately.

## Evidence and limits

Each note trial runs with a disposable working directory, home and temporary
path, with no inherited environment. `init --no-clients` sets up a fictional
local writer and no repositories. A setup line creates the note. The first
decision uses its checksum. The process must succeed, but its stdout goes
directly to the null device. Only a fresh `call read` supplies the retry
checksum. The observer checks that the first decision landed in both arms.

The [reader](reader.py) counts full attributed decision lines in the note,
excluding setup. It reconciles every line and prefix checksum with the
local write journal. The report preserves exact lines, positions, write IDs
and before/after checksums, plus line IDs where a receipt was kept. Two
identical lines can share a line ID. A fresh `sync --no-fetch` builds the
index from scratch. Clean sync counts, a complete matching tool read and
unchanged physical files and write records are required after the rebuild.

Only `measured` has a copy count. A timeout, unexpected version, incomplete
read, inconsistent evidence or failed command gives `outage` without a
conclusion. Previously checked evidence may remain. A withheld offer returns
only a status. The comparison exits nonzero if any fixture is unmeasured.
For a retained fixture, [recover](#inspect-an-outage-without-repeating-the-attempt)
can report a separate measurement while the original history stays at `outage`.

This proof depends on the local 0.2.0 file layout and command output. It
trusts the executable and caller. Temporary directories do not sandbox
untrusted software. The deadline bounds subprocess waits and late results
are withheld, but it cannot interrupt blocked filesystem operations.
The experiment covers process restarts and index creation. Crash durability,
concurrent writers, hosted access, other versions and persistent dispatch
history remain untested.
