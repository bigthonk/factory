# Why has a required check not started?

After the [GitHub reader](../README.md) identifies the PR head, compare the
required checks on that head and the current test merge commit. Use the
diagnosis alongside the [check pressure report](../../../metrics/check_pressure/README.md)
when a gate says `missing` or `queued`. Run from the repository root with
Python 3.9 or later. The example is synthetic and uses only the standard library.

```sh
(set -e
HOME="$(mktemp -d)"
export HOME PYTHONNOUSERSITE=1
trap '([ ! -f "$HOME/checks.json" ] || unlink "$HOME/checks.json") && rmdir "$HOME"' EXIT
d=integrations/github/check_waits
python3 -m unittest discover -s integrations/github/check_waits
python3 -m integrations.github.check_waits.collect "$d/jobs.json" "$d/snapshot.json"
for ref in head merge; do
  python3 -m integrations.github.check_waits.collect "$d/jobs.json" "$d/snapshot.json" --checks "$ref" > "$HOME/checks.json"
  python3 -m metrics.check_pressure.pressure "$d/jobs.json" "$HOME/checks.json"
done)
```

## Read the replay

The first command inside the temporary home gives a reason and next check for
each wait. The loop runs the existing pressure report twice with the same
[job export](jobs.json). It accepts one target SHA per PR, so `--checks merge`
puts the test merge SHA in the mapping's `head_sha` field. Job SHAs never
change. The report calls all other SHAs obsolete **relative to that target**.
Do not add the two reports together.

* On `topic`, both matrix jobs succeeded. Job 2 waited 300 seconds before
  starting and ran for 120 seconds. Three other required checks have no job.
* On `merge-new`, four gates remain. Job 5, `test (b)`, is queued with no idle
  eligible runner. Its final wait is unknown. The other three appear as
  missing in pressure. The collector shows the path exclusion for `links`,
  approval wait for `render` and concurrency queue for `build`.
* Job 3 passed on `merge-old`. The collector marks that revision superseded
  using the observed ref change. Neither pressure report counts job 3 as
  required. No job cancellation cause is inferred.

## Prepare a local snapshot

Use only already authorized records from one frozen observation. Keep the
files and output private. Reports include names, labels and identifiers.
This reader prints JSON to standard output. It has no GitHub client, account
lookup, writes, reruns, approvals or merge authority.

1. Use the [CI usage export](../../../metrics/ci_usage/README.md#local-export-format)
   covering the PR activity of interest. Include every run requested in
   `[start, end)`, all retries and attempt-specific job pages, with exact
   `head_sha`, `workflow`, job `name`, `status`, labels and timestamps where known.
   Preserve attempts with no jobs. An observed empty page has `total_count: 0`
   and `jobs: []`. Missing pages or totals leave coverage unknown. Pressure
   also warns on explicitly empty attempts. Leave `complete` false for partial
   inventories or denied Actions access. Use null for an unestablished PR link.
2. In [snapshot.json](snapshot.json), use one entry per repository and PR.
   Take `head_sha` and `merge_sha` from the same PR snapshot. Recheck both after
   export and discard mixed revisions. Only set `previous_merge_sha` for a
   confirmed replacement. An unavailable merge SHA yields an unknown row,
   suppresses supersession and prevents `--checks merge` output.
   Take `required` from trusted policy,
   including the stable workflow identifier and full matrix job name.
   Null or missing policy means unknown. An empty list means none required.
   Both targets use the same policy.
3. Supply `suites` for these revisions and the same window, including the
   suite ID, SHA and independently established workflow. Link a run using
   `run_id` on the suite or `check_suite_id` on the attempt. Use a consistent
   one-to-one association. Include suite status if known. Set
   `suites_complete` true only with full Checks visibility and unambiguous
   attribution for both targets. If denied, omit the list or set the flag
   false. A visible job still provides direct evidence. Missing jobs then
   remain unknown. Never substitute a broader account to fill gaps.
4. Add the following optional **local** evidence only when verified for the
   same observation. Use JSON booleans for hold flags, or omit unknown flags.
   No shared schema changes are needed.

| Field | Evidence needed |
| --- | --- |
| `path_filtered` on the PR | List of SHA and workflow pairs excluded by comparing the actual event's changed paths with the applicable workflow filters. A missing run alone cannot establish the cause. |
| `approval_required` or `concurrency_blocked` | True on a pending job for a confirmed approval gate or occupied concurrency group. Before the job exists, use the attempt or its suite for a workflow-wide hold. Include pending status on the attempt, or on the suite if no run exists. |
| `eligible_idle_runners` on a queued job | Count of idle online runners accessible to that job after all label and group restrictions. Supply zero only with full visibility. Omit for unknown capacity. |

## Limits

Matching uses repository, PR, exact SHA, workflow and exact job name. Within
one run the latest attempt containing that job wins. A completed partial
retry preserves siblings. An unfinished retry could still publish a missing
sibling. Multiple matching runs, duplicate names within the selected attempt,
unmapped PRs, additional unfinished runs and suites with unobserved runs
can all leave the diagnosis unknown even if pressure already sees a match.
Missing attempts, incomplete coverage and unconfirmed
queue causes give `unknown`. Conflicting identities reject the export.
A job conclusion, even skipped or cancelled, records completion without
proving execution. A suite alone cannot prove a job ran.

`absent` is scoped to the export window. The collector cannot detect silently
omitted records, independently evaluate triggers, determine policy precedence
between revisions, or resolve legacy statuses or ambiguous producers.
The pressure mapping carries required contexts only. Consult the diagnosis
for coverage and cause, and the original report for timing and warnings.
