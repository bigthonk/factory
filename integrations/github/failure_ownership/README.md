# Route shared browser failures

Use this offline report to decide where to investigate a failed check.
From the repository root with Python 3.9+ and the standard library, run
the synthetic replay and tests.

```sh
(set -eu
export HOME="$(mktemp -d)" PYTHONNOUSERSITE=1
trap 'rmdir "$HOME" || echo "Temporary home retained for inspection" >&2' EXIT
python3 -m unittest discover -s examples/replay
python3 -m unittest discover -s integrations/github/failure_clusters
python3 -m unittest discover -s integrations/github/failure_origin
python3 -m unittest discover -s integrations/github/failure_ownership
python3 -m integrations.github.failure_ownership.ownership integrations/github/failure_ownership/jobs.json integrations/github/failure_ownership/owners.json
)
```

In [jobs.json](jobs.json), jobs 11–17 reproduce the Homepage Back failure.
All seven point to one fictional owner, `example/site#1072`. Job 11 also
fails a mobile image check at line 38. Job 18 changes the Back assertion
at the original line. Both stay local, as does aggregate gate 19. The later
success in job 20 leaves both failures in job 11 intact. The closed-owner
test changes only the saved state to `closed` and checks all seven matches.

## Use during repair

1. Start with the failing head in [GitHub outcomes](../README.md). Prepare
   the existing [cluster job export](../failure_clusters/README.md) for one
   repository, workflow and access boundary. Keep all attempts. Add the
   GitHub.com `repository` slug and positive integer `workflow_id` as in the
   sample. The command runs the cluster analyzer in memory so it can compare
   full signatures before redaction. A saved digest report alone is insufficient.
2. Have a maintainer review a separate snapshot like [owners.json](owners.json)
   against the known issue and the affected revisions. Use exactly the same
   repository and workflow. Copy the full `signature` from a trusted local
   cluster export made with `--show-signatures`. Check the project, ordered
   suite, test, `assertion` (matcher), locator, expected text (possibly empty), file, line
   and column. Keep raw signatures private. Never take ownership rules or
   review flags from a failing job.
3. For each signature and positive same-repository `issue` number, enumerate
   the entire inclusive reviewed range in `revisions` as full lowercase
   40-hex checked head IDs. Use verified history to expand the range before
   review. Only listed heads qualify. The tool never orders hashes or infers
   ancestry. Use [failure origin](../failure_origin/README.md) separately
   to compare actual tested merges, main ancestry and test sources.
4. Set `reviewed` and `complete` to true only for a reviewed, complete
   mapping inventory for the selected scope. Supply current authorized
   `issue_states` keyed by decimal issue number, with `open` or `closed`
   values. Omit unknown states. Keep local UTF-8 JSON files and reports
   outside the checkout and within their original permissions. Leave gaps
   where access is missing. Substitute those files for the two sample paths.

## Interpret each failed job within each signature

| Recommendation | Evidence and next step |
| --- | --- |
| `attach_evidence` | One exact open owner. Verify it is still current and use the run, attempt, job and revision references in that issue under existing access. |
| `retire_mapping` | The matching issue was recorded closed. Review removal of the obsolete entry and investigate the failure locally. |
| `investigate_locally` | Inspect the reason. A complete registry can show `no_mapping` or `outside_reviewed_range`. Neither rules out a related failure. |

Inspect both `candidates` and `single_revision`. One job can need multiple
actions. Keep `aggregate_failures` and `gaps` in the repair queue. Check
`inventory_complete`, `gaps` and `ownership_gaps` before interpreting empty
results. Missing inventory or incomplete logs limit coverage. A missing
(omit the second argument), unreviewed, incomplete or differently scoped
registry disables routing. Conflicting owners or unknown issue state block
only affected matches. Any such gap makes coverage partial. Repeated entries
for the same issue count once.

The command reads only the named inputs and prints JSON. Reports exit 0 even
when partial. Unreadable files, duplicate keys, conflicting job deliveries
and malformed entries in an active registry fail with a generic error and
exit 2. It inherits the cluster parser's limits and duplicate handling.
Only the exporter can vouch for scope, inventory, review, range membership
and freshness. Identical assertions can hide behavior changes. Digests may
be guessable. Positions, job references, revisions and selected issue
references remain visible. This tool never changes GitHub, retries jobs or
waives checks. Neither a match nor a passing attempt demonstrates a fix.
