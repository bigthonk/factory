# Did the same browser assertion fail after a shared repair?

Run this offline with Python 3.9+ from the repository root. Both commands
read the same [synthetic export](sample.json). Substitute an authorized
local file in the second command to inspect another repair.

```sh
(
  set -eu
  export HOME="$(mktemp -d)" PYTHONNOUSERSITE=1 PYTHONDONTWRITEBYTECODE=1
  trap 'rmdir "$HOME"' EXIT
  python3 -m unittest discover -s examples/replay
  python3 -m unittest discover -s metrics/intervention_followup
  python3 -m metrics.intervention_followup
  python3 -m metrics.intervention_followup metrics/intervention_followup/sample.json > /dev/null
)
```

The example follows the Back button from a detail view to a list. The
synthetic repair preserves the list in browser history when opening a
detail. A test exercises the change with an in-memory history stack.

| Observation | Before | After |
| --- | ---: | ---: |
| Expected opportunities | 3 | 7 |
| Matching executions | 3 | 3 |
| Executed reruns | 1 | 1 |
| Assertion failures | 3 | 1 |
| Distinct issues with failures | 2 | 1 |
| Subsequent verified acceptances among executed issues | 0 of 2 | 1 of 2 |

Issues 1 and 3 shared the failure. After the repair, job 14 passed on
issue 1 and job 15 skipped the assertion on issue 3. Both issues later
reached verified acceptance. Only issue 1 has a confirmed recheck.
Job 16 on issue 2 shows a regression even though job 17 passed on retry.
One skipped job, one changed test definition and one missing run account
for the other three gaps. There is **observed** recurrence. These counts
cannot establish how much repair work the change prevented.

## Follow the benchmark Back caption after landing

Use this stricter import for [issue #430](https://github.com/bigthonk/factory/issues/430).
It extends the same report and requires a labeled export. Start with the
[synthetic control](benchmark_back.json) from the repository root.

```sh
python3 -m metrics.intervention_followup --benchmark-back metrics/intervention_followup/benchmark_back.json
```

In the control, the journey opens a benchmark detail, goes Back and
checks that the caption has its original text. Both windows have **one
failure and one success in two comparable executions**. Job 4 repeats the
failure on a checkout whose second parent is the repair. Jobs 5–9 cover a
renamed assertion, unrelated timeout, skip, cancellation and missing motion
setting. None adds an execution. All identifiers, settings and results are
fictional. Actual recurrence is unknown without an authorized export.

### Import a sanitized local export

1. Follow [Prepare one comparison](#prepare-one-comparison) below for
   the existing workflow and job receipts. Use a separate file with
   `"benchmark_back": "sanitized"`. Never mix observations with the
   `synthetic` control. Retain only authorized fields and stable, one-to-one
   identifiers across the join. Omit raw logs, URLs and personal details.
   The report includes the target suite, case, assertion, source and
   settings. Keep it as restricted as the input. The label describes
   provenance supplied by the exporter and performs no sanitization.
2. Confirm the actual landing of the caption repair identified in #430.
   Use the commit integrated into the target branch (including the squash
   commit if applicable), its ordered parents and its landing time. A PR
   head or green check alone cannot establish landing. Retain the intended
   `checkout` and observed `job.tested_revision` separately. Trace the
   latter through the exported parent graph. Exclude the repair itself
   and later runs on old branches from post-merge exposures.
3. Pin `target` from the original failing execution. Preserve the precise
   Back step, locator, matcher and expected caption in the assertion ID.
   Add `viewport` (positive CSS pixel width and height as `1280x720`, for
   example) and `motion` (effective `prefers-reduced-motion` value,
   `reduce` or `no-preference`) to the target and each bound `job.receipt`.
   Take these from that execution. Never fill unknowns from the target
   or a default browser configuration. Compare each profile separately.
   A renamed assertion or changed test tree breaks comparability, even
   if the repair itself edited the tests. Keep those cases visible as gaps.
4. Set `EXPORT` to the local file outside the checkout and run
   `python3 -m metrics.intervention_followup --benchmark-back "$EXPORT"`.
   The flag rejects an ordinary export. A benchmark label or either
   target setting also enables these checks without the flag. No
   collector or shared format changes are required.

Read `failures` and `successes` over `executions` in each window. Each
observation has one result and a list of unavailable fields
(`missing_fields`). For example, a missing or unbound receipt appears
as `receipt`. A malformed or absent viewport or motion setting cannot
prove execution on matching inputs. Skipped and cancelled jobs need no
execution receipt and appear separately in `gaps` on eligible checkouts.
A timeout alone cannot identify the caption failure. Missing checkout
evidence or unknown ancestry can take precedence in the gap counts. The
row retains a known job `conclusion` and valid `tested_revision` for audit.
Required structural data such as target identity and settings, repair
parents, times and physical job IDs must validate before import. Without
comparable descendants the result is `unknown`, even for a complete
inventory. A measured absence of recurrence never proves a fix.

## Prepare one comparison

These additions are local to this report. Use only a frozen export that
the reader may inspect and join in full. Keep inputs and reports outside
the checkout under the same access controls. They contain issue, job and
revision identifiers. Set `authorized` to true only for that whole join.
An embedded denial or conflicting repository or workflow stops the report.
The tool cannot authenticate the exporter or grant access. It opens only
the named JSON file, contacts no services and makes no workflow changes.

1. Start with a shared failure from [browser ownership](../../integrations/github/failure_ownership/README.md).
   Keep one `repository`, numeric `workflow_id` and exact job `name` including
   matrix and shard. Set `target` from the original full suite, parameterized
   case and assertion IDs, plus the original test directory tree ID in
   `source`. A display digest alone cannot identify an assertion.
2. Identify one independently confirmed landed repair from trusted
   history. Record its commit in `repair` and the UTC landing time in
   `landed_at`. Choose UTC `start` and `end` before inspecting results.
   Windows include their start and exclude their end. Use the
   [failure origin](../../integrations/github/failure_origin/README.md)
   `parents` and `sources` maps with full nonzero lowercase 40-hex IDs.
   Supply the repair's ordered parents. Its first parent defines the
   baseline. Before landing, include that baseline and its descendants
   without the repair. After landing, require a strict descendant of the
   repair. The repair itself is excluded. The walk can stop at the
   baseline, whose own parents may be omitted. The sample makes it
   a known root. Elsewhere supply every parent for each included
   commit, using an empty list only for a known root. Either
   parent can prove descent. Omit unknown edges or source IDs.
3. Build `attempts` from expected work independently of job results.
   For every opportunity supply the original issue number, intended
   `checkout`, and `at` in UTC seconds from execution or, if absent,
   the scheduled opportunity. Attach the matching physical `job` from
   the [rerun comparison](../../integrations/github/rerun_comparison/README.md)
   export or null for a missing run. Include all attempts, even skipped
   jobs and earlier failures. Use the actual `tested_revision` from
   checkout evidence, which can differ from the checked head `revision`.
   Bind a single instrumented `receipt` by job ID. Omit ambiguous receipts.
   Mark `complete` true only for an exhaustive inventory through the end,
   including all expected opportunities. Leave it false for missing
   schedules, checkouts, task bindings or gaps in the export.
4. Run `python3 -m metrics.verified.report --format json` on the corresponding
   [independent acceptance records and GitHub outcomes](../verified/README.md).
   Copy `as_of`, this repository's entry in `repositories` and its
   `issues` into `verified`. The sample retains just the consumed fields.
   Set `independent` true only for independently verified evidence and
   `outcomes_complete` true only for exhaustive acceptance records.
   Use null for an unavailable report. A watch for regressions alone
   cannot establish acceptance coverage.

## Read the results

- Inspect `excluded`, `inventory_gaps`, and each period's `observations`
  and `gaps`. A changed source tree, even from unrelated test edits,
  prevents comparison. An absent edge that prevents classification leaves
  ancestry unknown. A green job without a matching receipt proves nothing.
  Both case and assertion need explicit passed or failed results. A case
  can fail after this assertion passes. A passed case with a failed
  assertion is inconsistent. Only the assertion determines recurrence.
- Each distinct matching job counts once. Each further observed execution
  within the same workflow run counts as a rerun, regardless of verdict.
  A missing earlier attempt cannot prove a rerun. Runs must retain one
  issue, head and checkout. `tasks` lists executed issues and
  `affected_tasks` the subset with failures. Redeliveries of the same
  job count once. With no physical job, one issue, intended checkout
  and scheduled second identify a single missing opportunity. If those
  fields cannot distinguish multiple omissions, mark the export incomplete.
- A matching failure on both sides establishes observed recurrence even
  with gaps. `no_observed_recurrence` requires an observed baseline failure,
  complete inventory, at least one matching follow-up execution and no
  gaps or failures after landing. Otherwise recurrence is `unknown`.
  A negative applies only to the observed window and eligible checkouts.
- `downstream` counts each executed issue's first standing acceptance
  strictly after its first matching execution and before the period ends.
  `previously_blocked` follows all baseline failures from landing, including
  issues without a recheck. Acceptances at or before the starting instant
  count separately. Missing, unclear or non-independent evidence stays
  unknown. A negative requires an issue record and complete observation
  through the window end. Retain `verified_as_of` since late evidence
  can change results.
- Job selection, environment, task mix, window length, other changes and
  reverts can affect observations. The tool trusts supplied bindings,
  repair history and completeness. It cannot detect silent omissions,
  prove the fix persisted or infer causality. Reports with gaps exit 0.
  Invalid input, duplicate JSON keys, conflicting jobs and cyclic history
  exit 2 without a report.
