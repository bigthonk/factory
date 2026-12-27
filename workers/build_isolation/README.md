# Check the binary produced by this build

Run from the repository root on Linux with Python 3.9+, executable sealed
memory files, procfs and an executable temporary filesystem. The script
fixture needs only the standard library and a POSIX shell. If a system
`cc` is available, the suite repeats the race with compiled C binaries.

```sh
(
  set -eu
  export HOME="$(mktemp -d)" PYTHONDONTWRITEBYTECODE=1
  export TMPDIR="$HOME"
  trap 'rmdir "$HOME"' EXIT
  python3 -m unittest discover -s examples/replay
  python3 -m unittest discover -s workers/build_isolation -v
)
```

Two concurrent builders each measure a private output named `probe`.
The first publishes `alpha`. An event at the launch boundary releases the
second to replace the shared path with `bravo` after capture. The unpinned
control prints `bravo` and exits 1 when asked to check `alpha`. The sealed
copy still checks `alpha` successfully. A late capture expecting `alpha`
is refused and a fresh check of `bravo` passes. The tests also inject an
in-place edit and a same-content replacement **during** capture.

## Use in a worker attempt

Opt in from a trusted local harness before [pre-review](../pre_review/).
Only use authorized public synthetic artifacts. Have the builder record
SHA-256 **before publishing** from its exclusive staging directory, together
with the exact target and immutable source revision. Transfer those three
fields together over a trusted channel. Never derive the expected digest by
reading a contested path or relying on a version string. If the build
cannot supply this binding, leave the check unknown.

```python
from dataclasses import asdict
from workers.build_isolation import Artifact, result_for, run

def check_probe(path, build_sha256, build_target, build_revision):
    expected = Artifact(build_sha256, build_target, build_revision)
    evidence = run(path, expected, ["alpha"], access="public-synthetic")
    return result_for(expected, evidence), asdict(evidence)
```

Pass a `pathlib.Path` to the regular executable and arguments for its own
self-test. Use lowercase nonzero hex for SHA-256 (64 digits) and a full Git
revision (40 or 64 digits). Use a public target identifier up to 128 ASCII
characters beginning with a letter or digit and containing only letters,
digits, dots, underscores, plus signs or hyphens. Include the build variant
in that identifier if relevant. The caller authenticates this metadata and
enforces access before invoking the runner or reading results. The label
alone cannot grant access. The runner verifies bytes and cannot infer source
or target from them.

Keep the observation with the same authorized attempt and check arguments.
Before using it, call `result_for` with the current trusted build identity.

- `passed` and `failed` require a complete match and normal self-test exit
  0 or 1 respectively. Only use programs that reserve 1 for a negative test.
- `incompatible` means the recorded digest, target or revision differs.
  A stable digest mismatch at capture also returns `incompatible` for the
  requested identity in `refused_for`. No test ran and no details about the
  unexpected binary are exported. For another request that refusal is
  `unknown`. Obtain the correct build and repeat the check.
- `unknown` covers missing evidence, access refusal, invalid provenance,
  changed or unavailable files, timeout, unexpected exit and cleanup errors.
  Inspect `reason` locally. If cleanup also fails after a timeout, the
  timeout takes precedence. Never count an unknown as a pass or a failure.

This is a local Python interface. No hooks, shared caches, worker settings,
events or review decisions change.

## Limits

The runner opens the final component without following symlinks, checks
file identity, size, mode and modification and change timestamps around
capture, then uses only the sealed, digest-verified descriptor. Each call
copies at most 128 MiB in 1 MiB chunks. Reads and metadata checks detect
observable changes. They cannot prove that the name never changed between
observations. The trusted digest remains essential.

Run trusted single-process checks only. The child receives the descriptor,
an empty private working directory as both `HOME` and `TMPDIR`, no other
environment entries and discarded standard streams. The 30-second wait
limit covers the direct child. Closing the descriptor releases the copy
after the last reference closes. The runner removes only its own empty
directory. Leftover files require separate inspection by the owner.

Use trusted parent directories, interpreter, temporary storage and local
filesystem. This isolates ordinary competing builds. It provides no sandbox
against hostile code or same-user interference. It does not pin dynamic
libraries, interpreters, adjacent resources or further programs, supervise
descendants, authenticate evidence, or guarantee cleanup after forced
termination. If local policy prevents executing memory files, the check
stays unknown with no fallback. No production workspace or remote service
is exercised.
