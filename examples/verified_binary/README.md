# Which probe did the test check?

Run from the repository root on Linux with Python 3.9+, a POSIX shell,
procfs, executable sealed memory files and executable temporary storage.
The tests use synthetic artifacts, private temporary homes and no accounts.

```sh
(
  set -eu
  export HOME="$(mktemp -d)" PYTHONDONTWRITEBYTECODE=1
  export TMPDIR="$HOME"
  trap 'rmdir "$HOME"' EXIT
  python3 -m unittest discover -s examples/replay
  python3 -m unittest discover -s examples/verified_binary -v
)
```

Two executables called `probe` report version `1.0` for the same target and
source revision. Their SHA-256 digests differ. One test replaces the path
after capture just before the real subprocess call. Another waits for the
running probe to signal over a private pipe, publishes the replacement,
checks the shared path and releases the waiting probe.

| Observation | Expected result |
| --- | --- |
| Shared path after the switch, checking for alpha | Prints bravo, exits 1 |
| Pinned alpha checking for alpha | Passed for alpha only |
| Same passing attempt reviewed against bravo | Incompatible |
| New capture expecting alpha at the replaced path | Incompatible before launch |
| Fresh bravo checking for bravo | Passed for bravo only |
| Matching alpha checking for bravo | Failed assertion |

## Use at review handoff

Before pre-review, obtain the builder's [artifact](../../workers/build_isolation/)
from trusted staging metadata. Measure the executable **before** publishing
it to the contested path. Independently pin the test owner's expected digest,
target, immutable revision, fresh run ID and required output. Use public
identifiers accepted by the [receipt generator](../../review/test_receipts/).
The reviewed build may change between observation and handoff.

```python
from examples.verified_binary import TestPlan, observe, verify
from workers.build_isolation import Artifact

def check(path, builder_artifact, test_digest, test_target, test_revision,
          run_id, reviewed_artifact):
    claim = Artifact(test_digest, test_target, test_revision)
    plan = TestPlan(run_id, claim, "alpha")
    attempt = observe(path, builder_artifact, plan, access="public-synthetic")
    return verify(reviewed_artifact, attempt, access="public-synthetic")
```

Pass a `pathlib.Path` and use `Artifact` for both builder and reviewed
identities. The single Linux case `probe / emits:alpha` calls the pinned
program with `--check alpha`. The trusted probe checks its own output,
reserving exits 0 and 1 for pass and assertion failure. The runner discards
streams. The harness records UTC times around the call and supplies the
required case independently of discovery.

Keep the frozen attempt together within the original access boundary.
Its local JSON record pairs the test owner's artifact claim with an
unchanged per-case receipt. **A raw passing receipt has no credit on its
own.** At each handoff, call `verify` with the current trusted build and that
same attempt. It compares both identities with the runner's evidence and
regenerates the exact record from that build, run, case, timestamps and exit.
The local encoding is exact, so reformatting a record also withholds credit.

- `passed` or `failed` returns the matching artifact and receipt. Only
  these decisions support a corresponding check observation for this run.
- `incompatible` means a build or claim mismatch, including a stable digest
  mismatch at capture. Obtain the correct build and rerun.
- `unknown` includes unavailable provenance, denied access, missing or
  substituted records, execution errors and receipt generation errors.
  Leave both withheld outcomes pending. Neither indicates a failed test.

Keep using the existing [repair comparison](../../review/test_receipts/README.md#verify-a-bounded-repair)
only with eligible receipts and its own binding and inventory checks.
This example changes no shared schema, writes no review events and cannot
retract a previously published check.

## Limits

The caller must authorize the source, metadata and recipient before either
call. The access label grants no permission. Keep identifiers public and
restrict attempts and decisions like their inputs. Use a trusted local
harness and single-process synthetic programs only. The fixture pipes are
temporary synchronization aids outside the child's empty home. The runner
is no sandbox and does not pin the shell, dependencies or adjacent files.

Independence here comes from separate test expectations and builder metadata.
The exit status is the observation. This example cannot authenticate a
producer, detect a consistently rewritten attempt, enforce run ID uniqueness,
infer the target or revision from bytes, or establish full suite coverage.
It exercises no remote service, live build or production access.
