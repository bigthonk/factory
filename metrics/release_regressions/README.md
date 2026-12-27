# Will an upgrade preserve this capability?

Compare a baseline and candidate for one approved platform and client
context. The tool runs [release coverage](../release_coverage/README.md#verify-a-capability-across-releases)
once per tag and shows what changed in every required and optional row.
It reads local inputs only. It never downloads, installs or runs a package
or probe.

## Replay offline

From the Factory root on POSIX with Python 3.9+ and Git 2.29+ on the
system default path, run

```sh
(
  set -eu
  export HOME="$(mktemp -d)" PYTHONDONTWRITEBYTECODE=1 PYTHONNOUSERSITE=1
  trap 'rmdir "$HOME"' EXIT
  python3 -m unittest discover -s examples/replay
  python3 -m unittest discover -s metrics/release_regressions -v
  python3 -m metrics.release_regressions.demo
)
```

The cleanup uses `rmdir` so any unexpected writes to the isolated home
remain visible. The [demo](demo.py) extends the synthetic coverage history. Different
builds use the same source commit. The required observer and worker both
pass in v4. The optional summary has no observation throughout.

| Pair | Capability change | Regression | Evidence |
| --- | --- | --- | --- |
| v4 → v5 | confirmed_broken | true | Observer passes, worker fails on the matching build |
| v4 → v6 | newly_missing | null | Only another platform has an asset and receipts |
| v5 → v7 | recovered | null | Worker passes again and all required checks verify |
| v4 → v7 | preserved | false | Both releases verify on the requested platform |

## Use existing inputs and reports

1. Start with the approved capability query used to find the first verified
   tag. Keep the project, platform, acceptances, revisions, probes, row order
   and required flags fixed. Set `tags` to exactly two distinct tags in
   baseline, candidate order. The caller determines release order.
2. Retain the original release exports and receipt arrays for those tags
   only. Combine the two release arrays into one and the two receipt arrays
   into one, without changing records. Supply at most one release per tag,
   one asset per platform on it and one receipt per row and tag. Choose
   one package variant per tag and run separately for other variants.
   Omit `--receipts` if no observations exist.
3. From the Factory root, set `REPO` to the approved standalone repository
   and `PRIVATE` to a private directory outside it. If you saved the two
   single-tag JSON outputs of `python3 -m metrics.release_coverage` in
   capability mode, supply both in the same order.

```sh
python3 -m metrics.release_regressions --repo "$REPO" \
  --capability "$PRIVATE/pair.json" --releases "$PRIVATE/releases.json" \
  --receipts "$PRIVATE/receipts.json" \
  --reports "$PRIVATE/before.json" "$PRIVATE/after.json"
```

Omit the entire `--reports` option to compare the two newly generated
outputs directly. Saved reports must match the replay, including row order,
reasons and summaries. Coverage omits the underlying revisions, scope
identifiers and package digests. Identical findings can therefore come
from different inputs. Only the approved replay inputs bind the comparison
to a particular pair of packages. Keep the original input arrays alongside
each result.

## Read the result

Exit 0 means the comparison ran. Read `after.verified` for the candidate.
A negative required check or withdrawal gives false. In the absence of
negatives, any unknown required check leaves verification null. Optional
rows show their own changes without affecting the capability verdict.

The table applies to the capability, each row and each individual check.
Only a previously verified result can regress. Its `regression` is true
on a negative, false on another verified result and null otherwise.
An unverified baseline always gives null for that field.

| Before / after | true | false | null |
| --- | --- | --- | --- |
| true | preserved | confirmed_broken | newly_missing |
| false | recovered | still_broken | now_unknown |
| null | newly_verified | newly_failed | still_unknown |

`newly_missing` means evidence was lost. Inspect `stages` and both sets of
reasons to distinguish a failed probe from a newly absent revision, failed
artifact check or withdrawal. A negative inclusion check can establish loss
of direct ancestry even when a probe is missing. It cannot rule out an
unreported backport. Only `installed_reason: probe_failed` confirms a failed
installed check. Missing probes, a different digest or platform and unknown
results cannot by themselves establish a regression.

References are zero-based JSON pointers into the exact supplied arrays.
For example, `receipts#/3` identifies the fourth receipt and
`releases#/1/assets/0` the first asset of the second release. Each side
retains `release_ref` and `asset_ref`. Each row side carries `receipt_ref`
for a matched pass or failure, or `unused_receipt_ref` for an observation
that could not establish an outcome. Absent references are null. Reordering
inputs requires a new report.

Follow the [coverage access boundaries and input limits](../release_coverage/README.md#boundaries).
Use authorized physical paths and stable snapshots. The caller checks
access, revocation, provenance, repository bindings and client identity
before use. Keep reports private and use only approved labels. Invalid
files, ambiguous scope and inconsistent saved outputs give exit 2 with a
generic diagnostic. Unavailable Git history can leave ancestry unknown.
This comparison cannot authenticate saved reports, detect unstated
variants or prove probe quality, freshness or upgrade safety.

This local adapter reuses coverage's internal validators to check **both**
tags before either Git read, and its CLI loader and parser for the same
file and diagnostic limits. Those helpers may change. Run the comparison
tests alongside coverage after refactors. A future public validation
entry point could replace the internal calls without a schema change.
