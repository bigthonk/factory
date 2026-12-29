# Verify one local batch after a launcher restart

Run from the repository root with Python 3.9+ on POSIX. These offline tests
use a synthetic CLI, including two capability profiles reporting 0.2.0.

```sh
(set -eu
export HOME="$(mktemp -d)" PYTHONNOUSERSITE=1 PYTHONDONTWRITEBYTECODE=1
export TMPDIR="$HOME"
trap 'rmdir "$HOME"' EXIT
python3 -m unittest discover -s examples/replay
python3 -m unittest discover -s examples/batch_restart -v
)
```

## Try an installed executable

Set `BINARY` and `CONTROL` to absolute paths of independently trusted,
self-contained Exograph executables. Choose an ordered-batch build and a
same-version build without that command. The control check below expects
0.2.0. Each invocation tests exactly one
selection. No lookup on PATH, download, build, account or service is needed.

```sh
(set -eu
export HOME="$(mktemp -d)" PYTHONNOUSERSITE=1 PYTHONDONTWRITEBYTECODE=1
export TMPDIR="$HOME"
trap 'rmdir "$HOME"' EXIT
python3 -m examples.batch_restart --binary "$BINARY" --temp-parent "$TMPDIR"
status=0
control=$(python3 -m examples.batch_restart --binary "$CONTROL" --temp-parent "$TMPDIR") || status=$?
test "$status" -eq 1
printf '%s\n' "$control" | python3 -c '
import json, sys
report = json.load(sys.stdin)
print(report)
sys.exit(report != dict(version="0.2.0", outcome="hold", stage="capability",
                        seed_writes=0, batch_writes=0))'
)
```

The optional parent must permit execution. The example creates and removes
a private subdirectory, pins a copy of the selected executable (128 MiB
maximum) and uses fresh homes and explicit synthetic stores. It passes only
`HOME` and `TMPDIR` to each CLI process. It never accepts a configured store.
Version is descriptive. Missing ordered capture/check help yields exit 1,
`stage=capability`, `outcome=hold` and zero seed or batch writes. Check
those fields on the control. Other failures return an incomplete hold with
no claim about how many writes occurred. No hold permits a retry.

## What a verified run measures

The supervisor uses the [synthetic team](../../workers/append_recovery/__main__.py)
and [lease clock](../../workers/leases.py). Each case gets one separate seed
with the same text as the batch. After a complete read, the first launcher
captures the real baseline, binds it, saves a private checkpoint and either
sends one conditional batch with stdout discarded or stops before sending.
It exits before any replacement starts. No append receipt enters recovery.

| Case | Replacement | Outcome | CLI calls | Recovery appends |
| --- | --- | --- | ---: | ---: |
| Lost reply | Expired lease | hold | 0 | 0 |
| Lost reply | Current lease, revoked approval | hold | 0 | 0 |
| Lost reply | Current and approved | matched | 4 | 0 |
| Lost reply | Capture removed after match | hold | 0 | 0 |
| Dropped before send | Current and approved | unchanged | 4 | 0 |

Each replacement runs in a fresh interpreter. The four commands are help,
status, batch check and a detailed read as the original writer. The checker
uses physical line numbers to distinguish repeated IDs. A separate test
observer compares the raw note and journal before and after recovery. It
requires exactly one new write linking both checksums and three ordered
occurrences (`stated`, `inferred`, `stated`) or the original seed alone in
the dropped case. It also compares file names and bytes in the store,
capture and checkpoint across each restore. The observer never supplies
evidence to the checker. Command counts come from Python subprocess audit
events in the launchers and exclude setup and subprocesses inside Exograph.

## Use at the existing handoff

Follow [the restart workflow](../../integrations/exograph/batch_recovery/README.md#carry-the-capture-through-a-launcher-restart).
Keep the selected build, capture and checkpoint in trusted private storage
outside the store and worker workspace. The supervisor must supply the same
delivery, caller, destination and approved request independently to both
launchers. Check current ownership and approval at capture, save and send.
Supply fresh callbacks to `Checkpoint.restore` and release only the scoped
outcome to a current, approved owner. A match stops delivery. Only a
complete, corroborated negative read supports `unchanged`. An in-flight
write could still land. Missing evidence or authority means hold. Never
change identity or inspect raw storage to bypass a denial.

This example trusts the selected path and uses fixed synthetic policy and a
serial local filesystem. It simulates reply loss after a successful command,
lease expiry and approval withdrawal. It cannot sandbox an executable,
detect transient changes reversed between snapshots or prove recovery from
power loss, uncontrolled replacement, hosted transport or a real crash.
Only runs with explicitly supplied binaries exercise real CLI behavior.
Other platforms and builds require separate verification.

## Try two replacements

Add `--competing` to either installed executable command above. For example,
inside the same temporary environment run

```sh
python3 -m examples.batch_restart --competing --binary "$BINARY" --temp-parent "$TMPDIR"
```

The verified report includes the pinned executable's SHA-256 digest and six
independent trials. Each pair swaps launch and release order. The first
reads may finish in either order.

1. After the sender exits, the supervisor expires its lease. Two processes
   start with the same replacement assignment. They independently restore
   the original checkpoint and report privately over separate pipes. Each
   blocks until the supervisor has both observations.
2. The supervisor advances the lease clock and claims the next generation
   for just one process. It releases and joins the processes one at a time
   in the reported order. Both try to restore again. The stale process gets
   `hold` before opening the checkpoint or invoking the CLI.
3. The supervisor checks ownership again before releasing a decision.
   Both provisional observations must agree with the current authorized
   read. Disagreement or missing evidence means hold. Only the supervisor
   sees both reports. Never pass private observations to the expired owner.

| Setup after one seed | Writes | New occurrences | Both before transfer | Current after transfer | Can recommend a send |
| --- | ---: | ---: | --- | --- | --- |
| Original batch, reply discarded | 1 | 3 | matched | matched | Neither |
| Sender stopped before submission | 0 | 0 | unchanged | unchanged | Current only, with separate clearance |
| Reordered fixture instead of original | 1 | 3 | hold | hold | Neither |

The conflicting fixture writes `inferred`, `stated`, `stated` before either
replacement starts. The checkpoint always binds the original order. The
observer repeats the note and journal count and compares all store, capture
and checkpoint files at the barrier and after each release. Any unexpected
result or file change fails the exercise with an incomplete hold. The only
recovery writes expected outside these files are local lease bookkeeping
and temporary process data. The checker never appends.

At the [handoff](#use-at-the-existing-handoff), collect provisional results
in one trusted supervisor per delivery. Keep checking approval and owner
generation through release. An `unchanged` read alone cannot authorize a
send. Here the supervisor grants separate synthetic clearance only when it
knows the original launcher stopped before sending. Without independent
confirmation that nothing is in flight and fresh retry approval, leave
`recommend_send` false. No recommendation executes a send.

This exercises overlapping local processes with fixed approvals and a
controlled handoff. The pipes and decision live only for one trial. It
cannot fence a separate supervisor or a writer that races the final
heartbeat. A real sender still needs atomic ownership enforcement at the
write boundary. The storage and transport limitations above still apply.
