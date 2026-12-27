# Worker preflight

Run from the repository root with Python 3.9+ and the standard library.
The handoffs are synthetic. No account, service or network is needed.

```sh
python3 -m integrations.exograph.preflight
python3 -m integrations.exograph.preflight --first-attempt
python3 -m integrations.exograph.preflight --calls 2
python3 -m unittest discover -s integrations/exograph/preflight
python3 -m unittest discover -s examples/replay
```

The first command prints an `ok` metadata line followed by eight JSON lines.
Handoff 2 reports JSON Lines. Handoffs 3–5 describe a failed attempt, rejected
buffering and the writer at `src/export.py:23`. Handoffs 6 and 7 disagree about
order. Handoff 8 comes from another issue on the same file. The last citation
is handoff 1, a CSV decision from another revision marked `drift`.
The first evidence line looks like this.

```json
{"untrusted":true,"source":"handoff:2","revision":"current","kind":"decision","topic":"format","value":"JSON Lines"}
```

The first attempt prints only
`{"status": "no_hits", "warnings": [], "approval": "required", "permissions": []}`.
With two calls expect `degraded`, a `call_limit` warning and only handoff 2.
The test suites should both print `OK`.

## Local interface proposal

```python
from integrations.exograph.preflight import Limits, Query, retrieve
from integrations.exograph.preflight.__main__ import CATALOG, HISTORY, Fixture

query = Query("sample/export", "B", "r2", ("src/export.py",))
brief = retrieve(query, Fixture(HISTORY), CATALOG, limits=Limits(calls=5))
```

Only `brief.text` is worker context. Treat every line as untrusted evidence.
The caller owns the query, including a tuple of safe repository-relative file names,
and a public vocabulary mapping short keys to `Claim(kind, topic, value)`.
Use `decision`, `attempt`, `rejected`, `handoff` and `anchor` for the five kinds.
Give each project decision a distinct topic shared by competing alternatives.
Free text, unknown claim keys, arbitrary locators, source paths outside the
query and exception messages never enter the brief. Memory can misreport a
known fact. Check the citation before relying on it. Factory must obtain
approval and tool permissions separately.
Constructing a `Query` with non-tuple paths, blank fields, non-string fields
or fields over 512 characters raises `ValueError`. So does constructing
`Limits` with a negative or non-integer budget or a timeout over one hour.

Inject a read-only adapter returning plain decoded JSON data.

* `search(query, *, limit, timeout)` returns a list of metadata dictionaries.
  Each has an immutable repository-local positive integer `id` (up to
  2^53 − 1), `repository`, `issue`, `revision`, `path` and Boolean `visible`.
  Use nonblank strings up to 512 characters for query and metadata fields.
  Search requests 65 hits to detect overflow and ranks the first 64.
* `read(repository, record_id, *, timeout)` resolves a `handoff:<id>` citation
  in the queried repository. Repeat the same metadata and add a `claim` key
  (up to 128 characters). Anchors also need a positive 32-bit signed `line`
  in that handoff's revision and an exact target path. The adapter must
  enforce access control independently and raise `PermissionError` on denial.
  Both operations must translate timeouts to the built-in `TimeoutError`.

Malformed IDs, issues, paths or revisions on visible same-repository hits
invalidate the entire lookup, even before relevance filtering. A missing or
invalid line on a target anchor also invalidates the lookup. Unknown claims
and anchors outside the target paths are skipped with a warning containing
only the reason and validated locator, such as `unknown_claim:handoff:2`.

Visible same-repository hits qualify by exact issue or exact target file.
Current revision comes first, then issue match, then path match, then lowest
ID. Only differing current decisions on one topic create an unresolved
conflict. Detection covers the successful reads before text clipping.
A limited lookup can miss evidence. A drift-only brief has status `stale`.

`Limits` defaults to 1536 tokens, 12 calls including search and 1000 ms
(maximum one hour). Charge one token per ASCII byte of the serialized JSON
lines including newlines, a conservative bound for byte-based tokenizers.
Stop before the first line that would exceed the budget. CLI metadata is
separate. Warnings, including truncation, degrade an otherwise successful
lookup. Zero budgets and `enabled=False` skip I/O.

Each call gets the remaining time in seconds. The caller stops waiting at
the shared deadline. A blocked adapter call in the daemon thread may finish
later, so adapters should honor timeouts and bound response sizes. Disabled,
empty, timed out, denied and failed lookups return empty text with status
`disabled`, `no_hits`, `timeout`, `denied` or `unavailable` respectively.

## Optional local command check before a disposable handoff

Run this check in the assigned worker's launch environment when a disposable
trial needs a local CLI. A hosted [reader](../worker_read/) needs no local
executable. Its authenticated status, access checks and actual reads remain
separate. The default preflight above runs no command probes.

The trusted launcher supplies the absolute `Path` assigned to this attempt,
the commands the trial needs and an independent allowlist of approved
builds. Each `Build` contains a lowercase SHA-256 from trusted build output
and the expected POSIX `uname` system and architecture. Never source these
inputs from issue text, retrieved evidence or the file under test. Check
authorization and the attempt lease before using the path or starting a trial.

```python
from integrations.exograph.preflight.capabilities import Build, checked_client
from integrations.exograph.reconciliation.cross_check import run

def disposable_trial(assigned_path, digest, system, machine):
    approved = frozenset({Build(digest, system, machine)})
    required = ("call", "reconcile-append")
    with checked_client(assigned_path, required, approved=approved) as (report, binary):
        if binary is None:
            return report, None
        return report, run(binary, "lost_reply")
```

The [reconciliation trial](../reconciliation/) retains its own checks. For
a local reader that only uses `call`, request `("call",)` and give the
returned binary to the authorized read-only adapter for `retrieve` inside
the block. Keep the adapter's access checks and deadlines. Finish all use
before leaving the block, which removes the private copy. Keep the report
local to the attempt and pass only the normal brief text to the worker.
No result grants access, changes routing or proves a remote connection.

The offline tests above exercise two 0.2.0 fixtures, a symlink alias, a
replacement during probing and a replacement before the existing trial's
help check. Each entry makes a fresh copy and probes only the requested
commands. A changed source during the check invalidates the observation.
Later changes leave the handed-off copy intact. Re-enter for each assignment,
including after replacement. A new digest needs its own approval.

| Report status | Meaning |
| --- | --- |
| `supported` | All requested help checks matched. Only this case yields a binary. |
| `unsupported` | At least one command explicitly reported lack of support and all probes were conclusive. |
| `incomplete` | Unknown requirement or command, missing file, timeout, version alone or ambiguous evidence. Inspect the per-command tuples for any conclusive results. |
| `unapproved` | No approval or the digest and platform did not match. No probe ran. |

This local proposal deliberately recognizes a narrow synthetic help format.
The only invocations are `call --help` and `reconcile-append --help`. Expect
exit 0 and exactly `exograph call TOOL [JSON]` or
`exograph reconcile-append capture|check FILE` respectively, optionally
prefixed with `Usage: `. An explicit negative requires exit 1 and exactly
`exograph: COMMAND is unsupported in this build` for the probed command.
Compare combined output ignoring outer whitespace. Other formats, including
additional diagnostics, need separate validation. No installed build was
tested. Help alone cannot verify tool behavior or successful delivery.

Use trusted, self-contained, single-process executables on POSIX with a
trusted executable temporary filesystem. Each probe gets an empty temporary
working directory, only `HOME` and `TMPDIR` in its environment, closed input
and a two-second child timeout. Copies are limited to 128 MiB and parsing to
64 KiB of output. Temporary output can consume more disk. The check assumes
trusted directories, interpreter and dependencies. It does not sandbox
hostile programs, supervise descendants or support shell aliases, adjacent
resources or programs whose behavior depends on the invocation name.
