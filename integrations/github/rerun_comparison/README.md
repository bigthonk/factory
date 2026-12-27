# Did the failed browser case pass on the same inputs?

Run this synthetic example from the repository root with Python 3.9+ and the
standard library. The two files are separate so a latest-only view can never
overwrite the [initial failures](initial.json) with the [rerun](rerun.json).

```sh
(set -eu
test_home="$(mktemp -d)"
trap 'rmdir "$test_home" || echo "Temporary home retained for inspection" >&2' EXIT
export HOME="$test_home" PYTHONNOUSERSITE=1
python3 -m unittest discover -s examples/replay
python3 -m unittest discover -s integrations/github/failure_clusters
python3 -m unittest discover -s integrations/github/failure_origin
python3 -m unittest discover -s integrations/github/rerun_comparison
d=integrations/github/rerun_comparison
python3 -m integrations.github.rerun_comparison.compare "$d/initial.json" "$d/rerun.json"
)
```

All four rerun jobs are green. Only one has evidence of a pass on the same
observed inputs. Overall coverage is partial.

| Initial job | Later job | Observation |
| --- | --- | --- |
| 12 | 22 | Same case and assertion executed and passed on matching inputs |
| 13 | — | Partial rerun omitted this shard |
| 14 | 24 | Browser build changed on the same head |
| 15 | 25 | No case receipt |
| 16 | 26 | Case skipped |

## Use during triage

1. Start with the head in [GitHub outcomes](../README.md). Save the original
   attempt from the authorized [cluster export](../failure_clusters/README.md)
   before a rerun replaces the visible checks. Use the failed job ID and
   assertion from [failure origin](../failure_origin/README.md) to select
   the evidence. Save the later attempt separately. Keep each snapshot
   immutable and rerun the comparison for each pair of interest.
2. Prepare UTF-8 JSON like the samples. Use one GitHub.com repository,
   workflow run and access boundary. Include only jobs from the indicated
   attempt, excluding carried-forward jobs. If an attempt is unavailable,
   use the same repository with `"jobs": []` and `"complete": false`.
   A latest-only export cannot reconstruct missing failures. Leave unknown
   observations out. Never broaden access to fill gaps.
3. Substitute those two files in the command. Read the JSON and follow the
   job links under existing permissions. Keep inputs and reports outside
   the checkout within the original access boundary. The command reads only
   those files in memory, makes no requests and changes no checks. Repository
   slugs, job references and revisions remain visible. Names, environment
   values, raw logs and supplied URLs are never copied to the report.

## Local additions to the job export

Use `repository` (owner/repo) and the cluster fields `complete` and `jobs`.
Mark the inventory complete only if all relevant jobs in that attempt are
accounted for. Include positive integer `run_id`, `run_attempt` and `job_id`,
checked head `revision`, `conclusion`, `kind` and stable `name` including
matrix and shard. Only `browser` jobs pair, by exact name. Aggregates and
other shards cannot substitute. Include the following for each browser job.

- Use the origin export's `tested_revision` for the actual checkout and
  add `tested_tree` for the full Git tree actually exercised. Use nonzero
  40-character lowercase hex Git IDs. Do not infer either from the head.
- Supply an `environment` map of observed strings. Include exact `runner`
  image, `toolchain` versions, `browser` build and `selection` identifying
  the effective test set and filters. Compare extra observations too, such
  as dependency versions. An extra key on only one side leaves a gap.
  Extra fields appear collectively as `environment.other`.
- Bind one focused `receipt` to the physical `job_id` on each side. Use
  the [test receipt](../../../review/test_receipts/README.md) suite ID,
  parameterized case ID and its explicit checks entry for `suite`, `case`
  and `case_result`. Obtain `assertion` and `assertion_result` from
  instrumentation for that same execution. Use a stable identifier unique
  to the full assertion, including frame, matcher, locator and expectation.
  Never infer execution from a suite pass, log silence or a truncated
  display digest. Repeat with separate files for other failing assertions
  in the same job. Omit ambiguous evidence, including unresolved retries.

## Interpret the evidence

Each original failed job or failed receipt gets a row, even without a later
match. Initial jobs with other conclusions such as timeouts or unknown
values remain linked with a gap. Both jobs must have a `success` or `failure`
conclusion for a complete comparison. Both the original case and assertion
must have `failed`. Only `passed` and `failed` prove later execution. Skipped,
ignored, cancelled, filtered, absent or unknown results leave gaps.

- `identical_observed_inputs` means all compared inputs match with explicit
  execution. `passed_on_same_inputs` is true if both case and assertion
  passed, false for an observed failure. The case may fail after the focused
  assertion passes. That is still a failed case. A passed case with a failed
  assertion is inconsistent and leaves a gap. A case can pass in a failing
  job or fail in a green one. Inspect the separate job conclusions.
- When `comparison` is `known_changes`, the `changes` array lists observed
  differences, even alongside gaps.
  `incomplete` means gaps prevent comparison with no known change.
  Both leave `passed_on_same_inputs` null.
- Check `coverage` and both global and per-pair `gaps`. Inventory gaps limit
  overall coverage. They do not erase individual observations. No initial
  failure observed leaves coverage partial.

The report trusts normalized exports, receipt provenance and inventory
claims. It cannot detect hidden environment changes, verify the checkout
or identify a cause, fix or flaky test. Required checks still apply.
Reports exit 0 even with gaps. Invalid repository or cluster identity,
mixed or reversed attempts, ambiguous browser names, conflicting duplicate
jobs, reused job IDs, duplicate JSON keys and unreadable files exit 2.
Identical repeated deliveries count once. No shared interfaces change.
