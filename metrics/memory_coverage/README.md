# Is memory working on jobs that pass?

Run from the repository root with Python 3.9+ and the standard library.

```sh
(set -e; export HOME="$(mktemp -d)" PYTHONNOUSERSITE=1; trap 'rmdir "$HOME"' EXIT; python3 -m unittest discover -s examples/replay; python3 -m unittest discover -s metrics/memory_coverage; python3 -m metrics.memory_coverage.demo; python3 -m metrics.memory_coverage.demo --summary)
```

The [offline replay](demo.py) creates runtime snapshots and audit receipts
in a temporary directory. All 17 synthetic jobs pass. One client has a
reader outage, a mixed release hour, a cached fallback and then fresh reads.

| Hour | Eligible | Failures / observed | Absent telemetry | Evidence | Event |
| --- | ---: | ---: | ---: | --- | --- |
| 0 | 3 | 3/3 | 0 | 1 credential failure, 2 transport failures, 1 additional worker opted out | warning |
| 1 | 3 | 2/2 | 1 | Too few observations | |
| 2 | 3 | 1/3 | 0 | 1 older server release, 1 fresh delivery, 1 empty lookup | |
| 3 | 3 | 3/3 | 0 | 3 deliveries from stale cache | |
| 4 | 4 | 0/4 | 0 | 3 fresh deliveries, 1 empty lookup | recovery |

## Collect one authorized project

This local interface proposal connects two existing sources. The
[runtime status](../../integrations/exograph/runtime_status/) projection
omits attempt IDs. The [audit writer](../../integrations/exograph/audit_export/)
omits client, opt-out and job result. The trusted launcher must associate
them before discarding its private mapping. No hook is installed.

1. Independently inventory every completed assignment including skipped
   lookups. Give each attempt a unique name. Select one project alias
   (`p` plus 1–9 digits) per authorized scope and a stable client alias
   (`c` plus 1–9 digits) per client within it. Keep different access scopes
   separate even if they share a repository. Retain enabled and final
   checks-passed booleans independently of memory.
2. At worker ingress take a single-target runtime snapshot using the
   actual target and its same-session `capture` receipts, including failures.
   Use the boundary time `at` in whole Unix seconds for `report(now=at)`.
   Never redate old observations. Keep the existing age policy and scope
   checks. Use `None` for an absent snapshot. The worker hook's final JSON
   alone cannot prove freshness. Retain only a fixed failure label from
   the [supervisor](../../workers/memory/) if available. Use `credentials`
   for confirmed credential failure, `denied` for generic denial,
   `timeout` or `unavailable` for transport/service outages and
   `other_failure` for other confirmed failures such as cooldown.
   Use `None` when unobserved or successful. Set `cached=True` only for
   an observed stale fallback. A release mismatch alone cannot show caching.
3. Use the existing `record_delivery` JSONL directly. Record each actual
   boundary result with the same project, issue, attempt and `minute=at//60`.
   Use `captured` for late recording. Omit ambiguous sends. For existing
   relative-minute logs use the same clock origin for **all** timestamps.
   Keep one boundary per attempt. After job completion, append one JSON
   object per line to a private launcher file, for example

```python
import json
from metrics.memory_coverage import job

row = job(project=project, client=client, issue=issue, attempt=attempt,
          at=at, enabled=enabled, passed=checks_passed, cached=stale_fallback,
          runtime=snapshot["workers"][0] if snapshot else None, failure=failure)
print(json.dumps(row), file=private_jobs)
```

4. Freeze both files for the same full history. Run outside dispatch with
   `sample` pointing at an operator-only folder outside the checkout.

```sh
python3 -m metrics.memory_coverage --project p1 --jobs "$sample/jobs.jsonl" \
  --receipts "$sample/delivery.jsonl" --minimum 3 --failure-pct 50 --missing-pct 50
```

The job helper uses the audit writer's project-scoped digests. The join
requires matching project, issue, attempt and boundary minute. Exact job
replays and repeated item receipts count once. Conflicts, orphan receipts,
mixed projects, wrong minutes, extra fields and invalid inputs exit 2.
Omit `--receipts` if unavailable. An empty jobs file yields an empty
timeline. A missing jobs file is an error.

## Read the timeline

Each row covers one client and hour (`at//3600`). Only passed attempts
contribute outcomes. Disabled inventory or runtime wins over other signals
and stays outside both denominators. Each remaining attempt counts once,
regardless of evidence volume. The audit column counts positive, negative,
partial (both results across items) and missing receipts separately.

- Explicit stale cache and failure observations take priority. Runtime
  failures, incompatibility, stale runtime (age, release or evidence) and
  partial lookups also count as failures. A confirmed in-scope hit with
  negative or partial delivery counts as a delivery failure.
- An authenticated latest `no_hits` with no positive delivery is a valid
  empty result. A fresh hit requires a current runtime row with confirmed
  delivery and positive audit evidence. Unconfirmed results, including
  a successful hit missing its audit, count as `absent_telemetry`. The
  runtime delivered flag alone cannot prove a negative.
- A warning opens if failures / observed or absent / eligible reaches its
  inclusive integer percentage (1–100), with at least `minimum` attempts
  in that denominator. Observed excludes absent telemetry. The table uses
  the defaults. Zero counts may be omitted from the outcome and audit maps.
- Each client has one warning per incident. Further breaches, gaps, small
  samples and empty lookups alone leave it open. Recovery requires at least
  `minimum` fresh deliveries in one hour with no failures or unknowns.
  Match events by project, client and `incident_start`. Hours without jobs
  have no rows. Replay the full history to preserve open incidents.
  The report writes only to stdout and sends no notifications.

Keep all inputs and reports private. Digests can be guessed and small
counts can identify people. The launcher must authenticate sources,
verify authorization, include every job and correctly attribute receipts.
This tool cannot detect omitted jobs, missing individual items in an
otherwise positive batch, mislabeled scopes or failures hidden by retries.
It measures delivery, without establishing use or impact. It never changes
access, fallback, approval or dispatch decisions. No live system was tested.

## Check overlapping incidents

For a recurring check, freeze the same full history and run

```sh
python3 -m metrics.memory_coverage --project p1 --summary --jobs "$sample/jobs.jsonl" \
  --receipts "$sample/delivery.jsonl" --launches "$sample/launches.jsonl" \
  --providers "$sample/providers.jsonl"
```

Either new file implies `--summary`. Omit either or both if unavailable.
Without those flags the existing passed-job timeline is unchanged. Keep
the required jobs file empty if no assignments completed. Use the same
threshold flags as above. Keep reports private and compare open stages
between runs. This is a read-only replay with no saved alert state.

The synthetic `demo --summary` uses `minimum=1` for six attempts. Four have
passing jobs. The other two have launch evidence only in the inventory.

| Hour | Reader evidence | Provider outcome | Open alerts at end of hour |
| ---: | --- | --- | --- |
| 0 | Fresh confirmed delivery, no completed job | Quota exhausted | Provider |
| 1 | Expired credential during a passing build | Quota exhausted | Reader, provider |
| 2 | Receipt aged 90 seconds under a 60-second limit | Succeeded | Reader |
| 3 | Current hit without delivery audit | Succeeded | Reader |
| 4 | Verified no match | Succeeded | Reader |
| 5 | Stopped before preflight | Unknown | Reader, launch |

### Local exports

The trusted launcher supplies two optional JSONL projections. These fields
are local to this report. Use one stable client alias per independently
monitored reader and provider route within a project. Give every retry or
route change a new attempt. Do not export raw provider replies or requests.

1. Record one launch even when no job finishes. Use the same arguments
   as `job` above, replacing `passed` with `preflight`. Supply `reached`
   for confirmed entry, `not_reached` for a confirmed stop before entry,
   or `unknown` when uncertain. For a stop use its observation second as
   `at`, no runtime, failure or delivery, and `cached=False`. Keep opt-outs
   disabled. A matching completed job must agree on every boundary field.
2. Project only the [provider Outcome](../../providers/contract.py) status
   for the exact launch or job. The dispatcher must verify the association
   before discarding the request and route mapping. Use the observed
   outcome second, at or after the boundary. Omit unobserved outcomes.

```python
from metrics.memory_coverage.incidents import launch

start = launch(project=project, client=client, issue=issue, attempt=attempt,
               at=at, enabled=enabled, runtime=worker, cached=stale_fallback,
               failure=failure, preflight=preflight)
print(json.dumps(start), file=private_launches)

identity = {k: start[k] for k in ("project", "client", "issue", "attempt")}
print(json.dumps(dict(identity, at=outcome_at, status=outcome.status)),
      file=private_providers)
```

Exact retries count once. Conflicts, foreign rows, extra fields, orphan
outcomes and invalid times exit 2. Receipts can match a launch without a
job in summary mode. For the original timeline supply only receipts for
completed jobs. An omitted source is marked false in `sources`. A missing
launch or provider row counts as unknown. `without_job` counts launches
without matching job rows and cannot distinguish incomplete work from
an incomplete export. Attempts absent from both inventories are invisible.

### Read one summary

The report has three fixed stages and bounded outcome vocabularies.
Counts cover the full history. It emits no per-client or per-attempt list.
Hours use the boundary time for launches, reads and missing observations,
and the outcome time for known provider results.

- **Launch** compares confirmed stops with confirmed preflight entries.
  Opt-outs and stops stay outside reader denominators. A missing receipt
  alone cannot prove a stop.
- **Reader** uses the same classifications and thresholds as the timeline,
  including `stale_runtime` for aged receipts and `absent_telemetry` for an
  unaudited hit. It checks both all eligible attempts and the passing subset
  so extra launches cannot hide an outage on green builds. Either breach
  opens one alert. Recovery requires enough fresh deliveries on passing
  jobs and no failures or unknowns across eligible reads that hour.
- **Provider** compares the contract's `FALLBACK_CAUSES` with `succeeded`.
  Quota unavailable can mean the allowance was unobservable. Cancellation
  and operator stops are separate outcomes. For both launch and provider,
  apply `failure_pct` and `minimum` to successes plus failures. Missing
  observations alone never open these alerts. Recovery requires at least
  `minimum` successes and only successes that hour, excluding launch opt-outs.

Each stage tracks warnings independently per client. First failure and
unknown hours can precede the first warning. `first_recovery_hour` is the
first later hour when all open alerts for that stage have cleared. Null
means no such transition. Check `open_clients` and `open_since_hour`
(earliest remaining warning) for recurrences. Quiet hours cannot recover.

`reader_on_passed` and `reader_on_provider_failure` count the corresponding
subsets. `provider_failures_after_fresh` requires a verified fresh delivery
on that same attempt and a strictly later provider failure. Ties cannot
establish ordering. Overlap cannot establish cause. Accurate clocks,
complete exports and trusted attribution remain operator responsibilities.
Output size is independent of history length apart from integer widths.
Replay memory use grows with input size.
