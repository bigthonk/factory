# Where was this assertion first seen?

Compare failures on a tested PR merge with main jobs in its base history.
Run the synthetic [example](sample.json) from the repository root with
Python 3.9+ and the standard library.

```sh
(set -e
test_home="$(mktemp -d)"
trap 'rmdir "$test_home" || echo "Temporary home retained for inspection" >&2' EXIT
export HOME="$test_home" PYTHONNOUSERSITE=1
python3 -m unittest discover -s examples/replay
python3 -m unittest discover -s integrations/github/failure_clusters
python3 -m unittest discover -s integrations/github/failure_origin
python3 -m integrations.github.failure_origin.origin integrations/github/failure_origin/sample.json
)
```

PR job 12 failed at lines 24 and 41 in the same test. Line 24 also failed in
main job 13 and then base job 11. The first observed match is the commit
beginning with `fff`, even though job 11 sorts first by ID. Line 41 was
observed only on the PR. Jobs 14 and 15 passed on rerun. Both original
failures remain in the report. The example links are illustrative.

## Use during triage

1. Start with the failing head in [GitHub outcomes](../README.md). Find its
   browser job in the [failure cluster](../failure_clusters/README.md) export.
   The latest check verdict alone lacks the attempts and checkout evidence.
2. Prepare a local file like the example using only already authorized
   exports. Keep one GitHub.com repository, workflow, logical browser job
   (including matrix and shard), PR merge and access boundary per file.
   Include all attempts, even successes. Keep inputs and reports outside
   the checkout and within that boundary. Leave gaps when access is missing.
3. Replace the sample argument with your file. The command runs the existing
   cluster analyzer on the combined jobs. It joins both candidates and
   single-revision groups by job ID, preserving full-signature comparisons
   before redaction. Follow the job and commit links under existing access
   to inspect the evidence. The command only reads the named file and
   prints JSON. It makes no requests, posts no comments and changes no checks.

## Local export additions

Use the cluster export's `jobs`, inline logs, completion rules and metadata.
Set `complete` to true only for a known complete inventory in the chosen
window. These additional fields are local to this command.

- `repository` is the GitHub.com owner/repo slug used to construct links.
  Use full lowercase 40-hex Git IDs for revisions and source trees.
- Record the PR `head`, the exact `base` at test time, the tested `merge`
  commit and the inclusive oldest main commit `start`. For a base-only
  comparison set `start` equal to `base`.
- `parents` maps commits to ordered parent lists. Include the tested merge's
  `[base, head]` and each main commit back to, but excluding, `start`.
  Only the first parent traces main. Side branches and later main tips
  cannot supply controls. Main attempts with a verified checkout outside
  this history remain visible, but their logs and attempt numbers do not
  affect window coverage. Missing edges stop the walk. The report includes
  the requested repository and start even when the walk is incomplete.
- `sources` maps each tested revision (including the merge) to the tree ID
  of the same test directory covering the suite. Omit unknown IDs. Even a
  change to an unrelated file in that tree limits comparison.
- On browser jobs, add `target` and the actual checkout `tested_revision`.
  For `pr`, the cluster `revision` is the checked head and the checkout
  must be the selected merge. For `main`, both identify the main commit.
  A head-only run cannot establish what a merge tested.
- Set `suite_complete` on a main job to true only with evidence that the
  same suite ran fully, including the assertions under investigation.
  A success alone is insufficient. Fail-fast, filters or missing test
  reports can leave this unknown.

## Confidence limits

Read `coverage` and `gaps` before interpreting any observation.

- `pre_existing` means a matching assertion with the same test source
  was observed on at least one verified main revision. The first reported
  match is the oldest **observed** in the window. Earlier failures can be
  missing. A historical match may have disappeared before the base.
  `observed_on_base` is true for a direct match, false for a complete
  negative comparison and null when a gap prevents a negative conclusion.
- `branch_only` means no comparable match was observed anywhere in the
  complete window. Any gap blocks this label, including a missing main
  revision, unconfirmed suite coverage, changed test sources, a missing
  attempt number or an unsupported log.
- `inconclusive` means no verified match and partial evidence. Intact
  matches can survive other gaps. An empty observations list means no
  supported failure on the selected PR checkout was available to compare.

The report trusts the exporter for parent order, job roles, checkouts,
test execution and completeness. It inherits the cluster parser's limits.
Code outside the test tree, dependencies and the environment may differ.
A match or rerun establishes neither fault nor innocence, flakiness or a
fix. All required checks still apply. Log text and job names are omitted,
but digests can be guessed and linked. Repository, revisions, positions
and job references remain visible.

Reports exit 0 even with gaps. Invalid required IDs, conflicting deliveries,
duplicate JSON keys, multiple browser job names or duplicate attempt
numbers in the window, conflicting known checkouts in one run, cycles
encountered during traversal and unreadable files exit 2 with a generic error.
