# From an example check to an installed-client receipt

Use one authorized [compatibility matrix](https://github.com/bigthonk/exograph/tree/main/scripts/example-compatibility)
run to supply the optional receipt in [release coverage](../../../metrics/release_coverage/README.md).
The query's `probe` names **one** workflow. The collector reads local files only.
It never starts a client, searches PATH, fetches an asset or changes access.

## Try it offline

Run from the Factory root with Python 3.9+ and Git 2.29+ on POSIX.

```sh
(
  set -eu
  export HOME="$(mktemp -d)" PYTHONDONTWRITEBYTECODE=1 PYTHONNOUSERSITE=1
  trap 'rmdir "$HOME"' EXIT
  python3 -m unittest discover -s examples/replay
  python3 -m unittest discover -s integrations/exograph/release_receipts -v
  python3 -m unittest discover -s metrics/release_coverage
  python3 -m integrations.exograph.release_receipts.demo
)
```

The demo uses a disposable repository and [synthetic matrix files](fixtures).
It runs the existing coverage report separately for each probe. For v2,
inclusion and artifact verification stay true in every row.

| Probe | Simulated observation | Installed working | Reason |
| --- | --- | --- | --- |
| verify-citations | pass | true | probe_passed |
| installed-handoff | incompatible_response | false | probe_failed |
| recorded-history | skipped test | null | result_missing |
| client-freshness | timeout | null | result_missing |
| codex-workflow | unavailable_command | false | probe_failed |

A skipped test appears as `inconclusive` with the driver as its step. That
shape alone cannot identify why the driver lacked confirmation. Limits
and `missing_prerequisite` also leave the result unknown. A missing required
command or incompatible response is a negative check for this combination.
This includes a failed `--version` response with a null reported version.
That field may be null only for a consistent failure across the whole run
at the binary or version probe. The independently recorded installation
version and matching executable digests are still required. A version
timeout or output limit leaves the workflow result unknown.
A negative check cannot establish a cause or the absence of a decision.

## Prepare the private evidence

1. Check authorization, freshness and revocation for the entire invocation,
   installation, acceptance and release snapshot. Use the existing single-change
   query and releases format. Set `probe` to the exact workflow name above.
   Keep the accepted landing commit in `revision`. Independently approve the
   full Git ID of the clean checkout containing the example drivers. This
   can differ from both the accepted commit and the build's source revision.
2. Obtain an independent installation record. Bind the observed package
   digest (`sha256`) to the executable extracted from it (`binary_sha256`),
   the installed tag, version and exact target including architecture.
   Check that association against trusted installation evidence. A release
   archive and its executable generally have different hashes.
3. Use a trusted run record captured alongside the original matrix stdout.
   The default matrix has **no executable or checkout identity**. If the
   association was never recorded, omit the receipt. Do not reconstruct it
   from the version, a later PATH lookup or the output alone.

For a new, separately authorized capture, follow the matrix prerequisites
in the approved Exograph checkout. Set `BINARY` to a stable, trusted absolute
executable path and `PRIVATE` to a fresh private output directory outside
the checkout. Use one `--binary` per invocation.

```sh
umask 077
: "${BINARY:?Set the approved executable path}" "${PRIVATE:?Set the output directory}"
status=0
python3 scripts/example-compatibility/check.py --binary "$BINARY" \
  > "$PRIVATE/matrix.json" || status=$?
```

For the separate offline Codex double, add `--codex-workflow`. During
capture, independently measure the executable SHA-256, exact platform,
checkout HEAD and clean state. Verify that the executable and checkout
remain unchanged throughout. Record `$status` as an integer and hash the
exact stdout bytes, including the final newline. Preserve the association
in an authenticated record. Exit 0 requires all passes. Exit 1 requires
at least one non-pass but can still include a passing selected workflow.

These two JSON shapes are local to this adapter. Replace placeholders with
full lowercase hex values (64 digits for SHA-256, 40 or 64 for Git).
The driver checkout and release history can use different Git object formats.
The installation record has this form.

```json
{
  "project":"sample", "repository":"example/widgets", "platform":"linux-arm64",
  "tag":"v2", "sha256":"<package>", "binary_sha256":"<installed-executable>",
  "version":"0.2.0"
}
```

The run record binds the observation to the approved scope and matrix.

```json
{
  "project":"sample", "repository":"example/widgets", "platform":"linux-arm64",
  "issue":1, "acceptance_id":"r03", "revision":"<accepted-commit>",
  "probe":"verify-citations", "tag":"v2", "binary_sha256":"<tested-executable>",
  "checkout_head":"<observed-checkout>", "checkout_clean":true,
  "matrix_sha256":"<stdout>", "exit_code":1
}
```

## Supply the receipt

From the Factory root, with `REPO` set to the approved local repository
and `CHECKOUT` to the independently approved driver commit, run

```sh
python3 -m integrations.exograph.release_receipts \
  --query "$PRIVATE/query.json" --installation "$PRIVATE/installation.json" \
  --run "$PRIVATE/run.json" --checkout-commit "$CHECKOUT" --matrix "$PRIVATE/matrix.json" \
  > "$PRIVATE/receipt.json" &&
python3 -m metrics.release_coverage --repo "$REPO" \
  --query "$PRIVATE/query.json" --releases "$PRIVATE/releases.json" \
  --receipt "$PRIVATE/receipt.json"
```

Use stable physical paths to regular UTF-8 JSON files up to 1 MiB each.
Exit 0 emits one receipt, including when `passed` is false or null.
Exit 2 emits no receipt and a fixed diagnostic. Reject incomplete, repeated
or unknown rows, absent installation identity, mismatched scope, digest,
platform or checkout, and multi-binary comparisons. The default run needs
all four default rows. The separate Codex run needs its one row and its
embedded executable digest and checkout HEAD must also match.

If evidence is unavailable, run coverage without `--receipt` for
`receipt_missing`. A different package or tag remains unknown in coverage.
Never widen access to fill a gap. Keep all files private. The caller must
authenticate the records, verify their provenance and decide whether the
workflow exercises the accepted behavior. Matching hashes cannot prove
who ran the check or prevent fabrication of both inputs. The receipt
carries neither checkout information nor client identity, so retain the
run record for audit. A pass covers just that local workflow and caller
context. It says nothing about other clients, hosted connectivity, model
behavior or later releases.
