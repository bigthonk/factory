# Shared browser failures

Use this offline report during CI triage to compare a failing browser job with
jobs on other revisions. Run from the repository root with Python 3.9+ and the
standard library. The [example](sample.json) is synthetic.

```sh
(set -e
export HOME="$(mktemp -d)" PYTHONNOUSERSITE=1
trap 'rmdir "$HOME"' EXIT
python3 -m unittest discover -s examples/replay
python3 -m unittest discover -s integrations/github/failure_clusters
python3 integrations/github/failure_clusters/clusters.py integrations/github/failure_clusters/sample.json
)
```

The sample produces one candidate. Jobs 11, 12 and 13 on three revisions hit
the same Homepage Back assertion at line 24. Job 17 succeeded on attempt 2
of run 102. Job 14 hit the same locator at line 41 and stays separate.
Job 15 has a truncated log, so coverage is partial. Aggregate job 16 repeats
the error but contributes no assertion.

## Use with the existing workflow

1. Start with the failing head revision in the [GitHub outcomes](../README.md)
   report. Compare it with other revisions in a chosen review window. The
   adapter keeps check evidence by revision and reports the latest verdict.
   It lacks the individual job logs and attempt history needed here.
2. Prepare a local UTF-8 JSON file like the sample from already authorized
   job exports. Use one repository, workflow and access boundary per file.
   Keep it outside the checkout. Include all relevant attempts, including
   successes. Never expand permissions to fill a gap.
3. Substitute that file for the sample argument. Read `coverage` and `gaps`
   before interpreting empty results. Use the reported `run_id`, `run_attempt`
   and `job_id` to find the original job in the export or in the repository's
   Actions run under your existing access. Compare its frame with the change
   on the reported revision before deciding how to investigate.

The command reads only the named file, buffers it in memory and prints JSON.
It fetches nothing, writes no state, posts no comments, retries nothing and
cannot skip or change a check. The report gives no merge or retry authority.
No shared interface changes are required.

## Local export

- Set `complete` to true only for a known complete job inventory for the
  selected window. Use false or omit it if attempts could be missing.
- In `jobs`, give each job positive integer `run_id`, `run_attempt` and
  `job_id` values. Use the immutable checked head SHA (40 lowercase hex
  characters) as `revision`. Use a stable `name` unique to the logical job
  within the run, including matrix dimensions and shard.
- Supply `kind` from the trusted workflow definition. Use `browser` for the
  producing job and `aggregate` for a downstream gate even when it copies
  the full error. Supply the job's `conclusion` (`failure` or `success`).
  Other conclusions become gaps with job references. Missing or invalid
  run, revision, name or kind metadata leaves only a job ID in the gap.
- For a failed browser job, put the plain per-job log text in `log` as a JSON
  string. Set `log_complete` to true only for a complete log. Omit unavailable
  logs and mark truncated ones false. No paths in the data are opened.
- Repeat deliveries with identical job IDs and contents count once.
  Conflicting copies, missing or invalid job IDs, duplicate JSON keys,
  unreadable files and malformed records fail with exit 2 and a generic error.
  A report, even a partial one, exits 0.

## Reading the evidence

The parser recognizes numbered Playwright failures like the sample. It uses
the bracketed project, suite chain, test, `expect(locator)` matcher (including
negation), locator, optional expected line and assertion file, line and column.
The header file must be relative and the first `at` frame must match it
directly or as the suffix of an absolute runner path. Color codes, UTC log
timestamps, runner roots, timeout durations and title padding are ignored.
Repeated errors or Playwright retries count once per signature per job.
One job can contribute to multiple signatures.

`candidates` need two or more distinct revisions. `single_revision` retains
the controls. Each failed job lists observed successes with the same run,
revision and job name and a higher attempt number. An empty list means none
observed. A passing job may have exercised different tests. Neither a match
nor a later success establishes fault, a fix, revision independence or
flakiness.

Only interpret an empty candidate list as no shared match in the supported
export when `coverage` is `complete`. Missing inventory, missing evidence or
unsupported failure blocks make coverage partial. Numbered titles beginning
with a project bracket or containing a source position followed by `›`
start blocks. Numbered HTML diagnostics are ignored. Intact blocks can still
contribute alongside a gap. Only the exporter can attest completeness.
The parser cannot reliably detect silent truncation, interleaved output,
unmarked failures, flaky summaries or custom reporters. Helper frames and
multiline assertions may be unsupported. Moved lines can split related
failures and identical locations can hide behavioral changes.

Log-derived text fields are SHA-256 digests truncated to 24 hex characters
by default. Matching uses the full fields. IDs, revisions and source
line and column numbers remain visible. Filenames are hashed. Digests can
be guessed and linked across reports.
Add `--show-signatures` only for authorized local inspection to see parsed
text including potentially sensitive selectors and expected values. Keep
both inputs and reports within their original access boundary.
