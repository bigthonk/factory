# What can we still say during an Actions outage?

Replay the [synthetic export](sample.json) from the repository root with
Python 3.9+ and the standard library. The command reads UTF-8 JSON from
standard input and prints one JSON array. It needs no account. The final
`rmdir` checks that the test home stayed empty and leaves any unexpected
files in place for inspection.

```sh
(set -eu
test_home="$(mktemp -d)"
export HOME="$test_home" PYTHONNOUSERSITE=1
python3 -m unittest discover -s examples/replay
python3 -m unittest discover -s operations/github_coverage
python3 -m operations.github_coverage.report < operations/github_coverage/sample.json
python3 -m operations.github_coverage.report < operations/github_coverage/rollup.json
rmdir "$test_home"
)
```

| Through (s) | Gaps / endpoints | PR 7 head checks | Actions runs seen / expected | Queued runs | Evidence |
| ---: | ---: | --- | --- | --- | --- |
| 100 | 0 / 2 | pending | 2 / 2 | 1 | Run 8 failed |
| 120 | 1 / 2 | passed | 0 / unknown | unknown | Rate limited. Last complete read is 20 seconds old |
| 200 | 1 / 2 | passed | 2 / 3 | unknown | Page two truncated. Run 10 queued and run 9 failed. Run 8's failure is 100 seconds old |
| 240 | 0 / 2 | passed | 3 / 3 | 0 | Confirmed failures 8 and 9. Run 10 is in progress |

The head's observed checks passed at 115. That evidence survives the quota
outage. It cannot establish required policy, issue acceptance, landing or
merge permission. The repository run listing may include unrelated work.
Only literal `queued` runs count toward `queued_runs`. A zero leaves open
other states such as `waiting`, `requested` and `pending`. A run listing
cannot count queued **jobs** inside runs. Use separate
[attempt and job evidence](../../metrics/check_pressure/README.md)
for that question.

## Connect retained responses

1. Start with one authorized, frozen [GitHub reader](../../integrations/github/)
   scope. Map each repository to a stable local alias (`p` and 1–9 digits,
   no leading zero). Use a single PR number and exact head SHA per repository
   from the reader's pulls. Start a new history when the head, listing
   filters, access boundary or alias mapping changes. Combine only repositories
   sharing a quota and visible together. Enforce access before replay, including
   access to historical rows. Exclude revoked data even if cached.
2. Prepare the local envelope shown in the sample from already retained
   responses. The reader checkpoint alone lacks Actions listings, response
   times and retry headers. This report adds no collection or shared schema.
   Keep exports, alias maps and results private outside the checkout. Strip
   free text, links, account details and unrelated headers. Replace check
   names with stable aliases that preserve equality if needed.
3. Pipe the export to `python3 -m operations.github_coverage.report`.
   Read the final array element for the latest snapshot. Older entries
   reconstruct what was knowable then. A gap still exits successfully.
   Invalid input such as a foreign REST head, conflicting copies, duplicate JSON
   keys or out-of-order times exits nonzero with a generic error.

Each snapshot ends at `through`. Supply one traversal per observed endpoint
in `reads`, using the actual completion time `at` after the previous cutoff
and through this one, in whole Unix seconds. A missing alias, omitted
endpoint or null read means unobserved. Never redate an old export. For a
multi-page traversal, age is since completion. Earlier pages can be older.

- `check_runs` covers the specified commit's check runs. Keep `id`, `name`,
  `head_sha` (40 lowercase hex digits), `check_suite.id` if present, `status`
  and `conclusion`. The [existing verdict](../../integrations/github/outcomes.py)
  uses the latest ID per suite and name. Empty checks mean `missing`.
  Incomplete checks mean `unknown` even if all visible rows passed.
- `workflow_runs` covers the fixed repository Actions listing. Keep `id`,
  `status` and `conclusion`. For both endpoints use positive integer IDs,
  `completed` with a conclusion or `requested`, `queued`, `waiting`, `pending`
  or `in_progress` without one. Failure IDs record observed completed rows
  outside success, neutral and skipped, including superseded checks.
- For each page retain the reader's `status`, lowercase `headers` and parsed
  `body` fields. Supply the actual one-based `page` and set `end` to false
  for a whole page with a known successor, true for a verified whole final
  page and null for truncation or uncertainty. Retain `total_count` and
  the endpoint array, keeping only intact rows. Stop at the first error
  (status 0 for interruption). Retain only the three numeric quota headers
  shown in the sample as strings. Retry-After can also be a dated value
  with timezone. For a message-only throttle use `{"message":"rate limit"}`
  as the error body.

## Add a saved PR rollup during an outage

The second command that runs the report uses [two synthetic GraphQL
pages](rollup.json). At second 120, the PR observation is five seconds old.
Both contexts are present. The build failed on job 32 and one annotation
points to line 9 of `src/widget.py`. More annotations exist. Remove the
second page and the failure remains visible with one missing context.
In both cases Actions is forbidden, the repository queue and total remain
unknown, and no retry is proposed. The REST check read is absent, so its
head verdict stays `unknown` even with the observed GraphQL failure.

1. Use only previously authorized responses within the same frozen scope.
   Add `name_with_owner` to the corresponding repository entry. Retain the
   same spelling in `repository.nameWithOwner` and the permitted Actions
   link. Use consistent aliases for sensitive names, paths and repository
   coordinates. These metadata fields can themselves contain user input.
   Review them before replay. Keep the report within the same access boundary.
2. Add a sibling `rollup` to the endpoint reads with completion time `at`
   and ordered `pages`. Omit it or use null when unobserved. For each saved
   GraphQL response keep `data`, mark any nonempty `errors` with `[{}]`,
   and add the actual `after` used for `contexts(first: …, after: …)`,
   starting with null. Keep the PR number, `headRefOid`, and the single
   `commits(last: 1).nodes[].commit` with `oid` and `statusCheckRollup`.
   Preserve missing data and pagination flags. Never join different reads.
3. Keep the rollup state, context total, page info and nodes as in the
   example. Include `__typename` and stable node `id` for both CheckRun and
   StatusContext. Retain only the first annotation page per check, with
   its total, next-page flag and locations. Omit prose, logs and raw details.
   The report accepts only same-repository GitHub Actions run links in
   `detailsUrl` with optional attempt and job segments and no query or
   fragment. Other links and unavailable IDs appear as null. Node IDs,
   cursors, status targets, messages and error bodies stay out of the report.

Read `repositories.p1.rollup` separately for each snapshot. Its `coverage`,
`seen`, `expected`, `missing` and `gaps` describe only that PR's contexts.
Pages with a different repository, PR, head or commit contribute no rows.
A null rollup, GraphQL errors, missing fields, broken cursor chain, changing
state, duplicate IDs or inconsistent counts leave coverage incomplete.
Matching copies count once. Conflicting copies invalidate the export.
Only an intact traversal with zero contexts gives `confirmed_empty`.
The reported states are observations, even on partial pages. A context's
`failed` is null for pending or unknown results. For check runs the same
acceptable conclusions apply as above. Annotation coverage is independent.
An unavailable connection gives `unknown`, while a partial page or redacted
location gives `incomplete`. Null coordinates indicate unavailable fields.
Paths may include punctuation such as `@` and `+`. Use printable relative
Git paths without colons, backslashes or empty, `.`, `..` or `~` components.
Other paths are suppressed while available line and column numbers remain.

The importer cannot establish required checks, see hidden jobs, or detect
changes between pages that leave the metadata consistent. It never updates
the REST verdict, totals, gap history or recovery plan. Inspect earlier
array elements for older observations. No additional collection is enabled.

## Interpret gaps and recovery

`gaps` counts endpoint/repository pairs without a complete traversal.
Confirmation requires contiguous pages, a known end, distinct IDs and
consistent totals matching rows seen. A verified zero is `confirmed_empty`.
`missing` gives the positive shortfall against a stable advertised total,
zero for complete coverage and null when unresolved. Empty ID arrays
describe only what was seen. Never add `last_complete` to partial counts.
It retains the earlier observation and age. `failures_during_gap` records
the first and latest observation times and ages of failed IDs absent
from that baseline's failures. Each ID appears once even if seen repeatedly.
These observations cannot date the actual failure or distinguish attempts
with the same ID. A whole traversal replaces the baseline.

A 429 or a 403 with Retry-After, exhausted quota or rate-limit message
means `rate_limited`. Other 403s and 401s are `forbidden`. Other non-200
responses below 500 are `unavailable` (a 404 may hide private data).
Interruptions, server errors and broken pagination give `incomplete`.

`recovery` is at most one proposed page-one read for the first incomplete
or throttled listing in alias and endpoint order. Reassess from a fresh
export before any further action. No plan is proposed for an unobserved
endpoint. After denial or unavailability, a subsequent readable first page
(200) is required to propose recovery, even if the traversal is incomplete.
`not_before` honors the latest cutoff, Retry-After and applicable quota
resets across the history. Even a successful response can exhaust quota
or carry an explicit retry delay. Both constrain the plan without turning
that response into a throttle.
A throttle without timing uses the reader's 60-second fallback. At 120
the reset at 190 wins over 118 + 60. This is advisory only. The report
never fetches, retries, changes credentials, writes state or issues workflow
commands. It trusts source attribution, timestamps, authorization and page
annotations. It cannot detect silent omissions, changing data between
pages, hidden caps or omitted repositories. No live workflow was tested.
