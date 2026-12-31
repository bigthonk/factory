# Inspect a pool of held workers

Before recommending more starts, take the active holds from the
[dispatcher observer](../dispatch_observer/) to the current owner. Keep
every hold in place. Ask for the authorized worktree, attempt, generation
and [current export](observe.md) for each worker the same reader can
inspect. Run separate batches for separate access boundaries. This
command cannot discover workers or authenticate a producer.

From a trusted Factory root outside the observed worktrees, run on local
POSIX with Python 3.9+. Set `ROSTER` to the private roster file and `NOW`
to the current whole Unix minute from an independent clock.

```sh
python3 -B -m operations.worker_progress.batch --roster "$ROSTER" --minute "$NOW"
```

## Prepare the roster

Use a caller-owned regular UTF-8 JSON Lines file (mode 0600, one link,
up to 64 KiB and 32 lines). Keep it and the separate owner exports under
trusted parents outside the checkouts. Protect stdout equally. Each line
is one set of arguments to [the observer](observe.md), for example

```jsonl
{"workspace":"/sample/one","owner":"/exports/one","attempt":"a","generation":2}
{"workspace":"/sample/two","owner":"/exports/two","attempt":"b","generation":1,"common":"/sample/base/.git"}
```

Supply each worktree once. Use normalized absolute physical paths from
the trusted handoff. Include `common` only for a linked worktree whose
shared Git directory is separately authorized. Never derive inputs from
task contents or expand access to cover gaps. The command reads only the
roster and the observer's authorized metadata. It runs no Git commands,
contacts no services and cannot release, retry, signal or clean up work.

For exact job grouping the producer may add one optional field to the
owner export's `ci` object. For example, add the following member alongside
`run_id` and `head` in the [check example](observe.md#what-the-owner-exports).

```json
{"job": {"repository": "sample", "run_attempt": 1, "job_id": 7}}
```

Use a stable opaque repository ID unique across providers in this roster
(same syntax as attempt IDs), a positive integer run attempt and a positive
integer immutable job ID. Bind the status to that exact job in the same
atomic export. Omit `job` if only the run is known. This extension is local
to this directory. The single-worker report stays unchanged.

## Read the report

Use one-based roster line numbers to look up workers privately. Read the
[status and advice](README.md#interpret-the-report) before acting.

- `ranked` shows oldest confirmed progress first, with roster order breaking
  ties. Only a dated artifact, HEAD change or completed check counts.
  Heartbeats, ownership replies and running polls never reset the clock.
- `empty` has complete stage coverage but no event. Its quiet minutes run
  from stage entry. Investigate long empty stages too.
- `missing` contains unrankable observations, including changed owners,
  missing coverage, invalid inputs, exhausted limits or unavailable readers.
  Repeated observations of a bound workspace are flagged as duplicates.
  Keep one per device and inode, preferring a dated event, then verified
  empty coverage, then a running check with known job over one without.
  Ties retain the first line. Check reports for other gaps such as missing
  heartbeats even when the progress time is known.
- `shared_ci` lists groups of at least two lines with a fresh running
  observation matching repository, HEAD, run ID, run attempt and job ID
  exactly. Check a common wait once. A running check can have missing
  artifact coverage. `unidentified_ci` lists running lines without job
  identity. An empty group list cannot rule out shared waits.

Ask the owner for missing evidence or a blocker update. Silence cannot
establish exit, a stall or spare capacity. Recheck ownership before any
decision. Each observation has its own consistency checks and the
[adapter's limitations](observe.md#what-counts) apply. The pool is not an
atomic snapshot.

## Bounds and verification

Each roster entry has up to 256 path opens and artifact stats combined,
with the observer's 64 KiB cap per file read. One daemon thread per line
keeps a stuck input from holding up healthy peers. The default and maximum
observation budgets are 1000 ms per entry and 5000 ms total including
roster loading. Lower them with `--entry-ms` and `--total-ms` (positive
integers). Deadlines use elapsed monotonic time. Late observations are
discarded. An in-flight filesystem call can linger until the command exits.
These are collection deadlines, excluding interpreter startup, scheduling
delays, formatting and output. Use the one-shot CLI with trusted local
filesystems. A report exits 0 even when incomplete. An unavailable, blank
or oversized roster or invalid command arguments exit 2 without a report.

Run the [offline tests](README.md#replay) with Git 2.28+ on the default
path. At minute 20 the mixed disposable pool ranks lines 4, 5, 2 and 7
at 17, 15, 2 and 2 quiet minutes. Lines 2 and 5 share one running job.
Line 6 has an empty stage. Lines 1, 3 and 8 lack the workspace, expected
generation or artifact coverage respectively. Separate tests block a
reader under each deadline and change ownership during collection.
