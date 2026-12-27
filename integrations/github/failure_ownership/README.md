# Route shared browser failures

Use this offline report to decide where to investigate a failed check.

## Start with exported job logs

Use `attempts` when you have separate text files from completed jobs. It runs
the [cluster parser](../failure_clusters/README.md) and owner lookup together.
From the repository root with Python 3.9+ and the standard library, replay
the [synthetic workflow](example/workflow.json) in an isolated home.

```sh
(set -eu
test_home="$(mktemp -d)"
trap 'rmdir "$test_home" || echo "Temporary home retained for inspection" >&2' EXIT
export HOME="$test_home" PYTHONNOUSERSITE=1
python3 -m unittest discover -s examples/replay
python3 -m unittest discover -s integrations/github/failure_clusters
python3 -m unittest discover -s integrations/github/failure_origin
python3 -m unittest discover -s integrations/github/failure_ownership
sample=integrations/github/failure_ownership/example
python3 -m integrations.github.failure_ownership.attempts "$sample/workflow.json" "$sample/tested-owners.json"
)
```

Jobs 11 and 12 hit the same Back assertion at line 24 on two distinct
checkouts. Both route to the fictional issue `example/site#1072`. The image
assertion in job 11 at line 38 has no mapping. Gate 19 appears once in
`aggregate_failures`. Attempt 2 passed without erasing either failure.

### Prepare the local export

1. Start with the failing head in [GitHub outcomes](../README.md). From
   existing authorized exports, select one GitHub.com repository, workflow
   and access boundary. Keep the files and report together in a private,
   trusted directory outside the checkout. Include every relevant job and
   attempt, even successes. Leave gaps where access is missing.
2. Save UTF-8 JSON like [workflow.json](example/workflow.json). Use the
   [cluster job fields](../failure_clusters/README.md), including the checked
   head in `revision`.
   Supply `repository` and `workflow_id` once at the top level. Mark
   `complete` true only for a full inventory. Take `kind` from the workflow
   definition. Use a stable `name` unique within each run attempt, including
   matrix and shard. For each browser job, record the actual checkout in
   `tested_revision` from trusted checkout evidence. A tested merge can
   differ from the head. Use full lowercase 40-hex commit IDs and omit
   unknown checkouts. Never guess from a branch tip or log text.
3. Save each failed browser job's plain UTF-8 log beside the inventory as
   `<run_id>-<run_attempt>-<job_id>-<tested_revision>.txt`. Record the
   lowercase SHA-256 of the exact bytes as `log_sha256` at export time.
   Set `log_complete` true only after confirming a complete download for that
   job. A digest catches subsequent swaps or truncation. It cannot establish
   origin or completeness. The command ignores arbitrary paths, inline log
   fields, unrelated files and aggregate output. It reads no archives.
4. Use a separate [reviewed snapshot](example/tested-owners.json) following
   the ownership rules below. For this command, review the signature against
   the **tested commits**, enumerate those commits in `revisions`, and set
   `revision_basis` to `tested_revision`. An old head-based snapshot lacks
   that review and disables routing. Omit the registry argument if unavailable.
5. Substitute your inventory and registry paths in the command. Follow the
   job, attempt, tested commit and issue URLs under existing permissions.
   Check the owner is still open before sharing any evidence.

### Read the report

`shared_failure` is `observed` for an exact signature on multiple tested
commits. Without such a group, only `coverage: complete` returns `no_match`.
Any gap, including a missing or unreviewed registry, makes that result
`unknown`. Inspect `coverage`, `gaps` and
`ownership_gaps` even with a match. Missing attempts, empty inventories,
conflicting metadata, unavailable or unverified files and unsupported
failures limit coverage. An intact observation survives unrelated gaps.
An owner decision uses the tested commit even for single-revision groups.
`head_sha` preserves the checked head. Aggregate gates have no inferred
checkout. A later success must share the run, logical job and checkout.

### Trace a green summary back to its first failure

Use the same `attempts` command above. Under `chronology.histories`, find
the green job by ID or `job_url`. Each history covers one run, tested commit
and exact job name (including case, matrix and shard). Only a digest of the
name is printed. Compare `head_sha` and `tested_revision` before interpreting
a new run. Attempt numbers start over in each run.

1. Read the history's `first_failure_job_id`. In its ordered `attempts`,
   find the row with that `job_id` and follow its `job_url` under existing
   permissions. In run 101, job 11's `first_assertion` matches the redacted
   signature at line 24 in `candidates`. The first numbered failure block
   in file order determines this field. An unavailable log or unsupported first block
   leaves it null even if another block parses.
2. Read the remaining outcomes through `latest_job_id` and `latest_outcome`.
   Job 20 succeeded on attempt 2. A job success says nothing about whether
   the same assertion ran, was fixed or is flaky. Unsupported outcomes are
   `unknown`. Across both histories, `chronology.failed_jobs` counts two
   observed failed browser jobs. Repeated exports, multiple assertions per
   job and aggregate gate 19 add no extra failures.
3. Check coverage before drawing conclusions. First and latest refer to
   observed jobs only. A null first failure with `complete` history coverage
   means no failed job in that history. With `unknown` coverage it is
   inconclusive. Counts can then be lower bounds.

`missing_attempt_ranges` gives inclusive pairs from 1 through the last
observed attempt of the run. A `missing_run_attempt` gap means no validated
job supplied those numbers. A history can also lack coverage when a
different checkout or job ran, including a selective rerun. A run gap
affects that run. Gaps without a validated run ID affect all histories.
This includes rejected job metadata even if the row claimed a run ID. Mark a
truncated export with `complete: false` to get `incomplete_inventory`.
The command cannot detect a silently omitted tail. Empty histories or
any incomplete history make chronology coverage unknown and prevent a
`no_match` result. Registry gaps alone affect routing and overall coverage,
leaving the job history usable.

This local format adds no shared fields. The command buffers inputs in memory
and prints redacted JSON only. It never executes log text, contacts GitHub,
posts comments, reruns jobs or changes checks. Only the exporter can verify
the inventory, roles, checkout and original download. Keep the export
directory stable while reading. The parser supports numbered Playwright
locator failures with matching frames. Interleaved, silently incomplete or
custom output may be missed. Positions, digests, scope and links remain
sensitive. Reports exit 0 even with gaps. Invalid inventory scope, missing
job IDs, duplicate JSON keys, malformed active mappings or unreadable named
JSON files give a generic error and exit 2.

## Start with prepared inline jobs

The original `ownership` command below uses **checked heads** for both
grouping and review. Keep its registry separate from checkout mappings.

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

### Use during repair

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

### Interpret each failed job within each signature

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
