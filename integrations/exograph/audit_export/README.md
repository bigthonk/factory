# Measure what reached a worker

Run from the repository root with Python 3.9 or newer. The exporter uses the standard
library and the existing [handoff audit](../../../metrics/handoff_audit/README.md).
It makes no service calls. It writes one new private JSON bundle and prints source
counts, the window and the audit's aggregate counts.

## Offline replay

```sh
scratch=$(mktemp -d)
export HOME="$scratch"
python3 -m unittest discover -s examples/replay
python3 -m unittest discover -s integrations/exograph/audit_export
python3 -m unittest discover -s metrics/handoff_audit
python3 -m integrations.exograph.audit_export --fixture --project p0 --start 0 --end 61 --export "$scratch/base.json"
python3 -m integrations.exograph.audit_export.demo --receipts "$scratch/delivery.jsonl"
python3 -m integrations.exograph.audit_export --fixture --project p0 --start 0 --end 61 --receipts "$scratch/delivery.jsonl" --observations integrations/exograph/audit_export/observations.jsonl --export "$scratch/with.json"
python3 -m metrics.handoff_audit --project p0 --export "$scratch/with.json" --start 0 --end 61 --aggregate
```

Use a disposable shell for the temporary HOME. The first export reads the two
[reconciliation logs](../reconciliation/fixtures/report) unchanged. The demo then
calls the existing [worker](../reconciliation/worker.py) with two synthetic briefs.
The extra [assessments](observations.jsonl) deliberately contradict a shortcut
one could take when reading those logs. The cited item on attempt `7:2` has
confirmed non-use. An uncited item on `7:3` has a linked edit and an independent
check of the accepted change. These are **invented observations** for a test.

Both exports have **2 accepted issues, 4 attempts and 4 eligible handoffs**.
Each cell gives positives / observed and the missing count.

| Stage | Original | With observations |
| --- | --- | --- |
| Available | 4/4, 0 missing | 4/4, 0 missing |
| Delivered | 0/0, 4 missing | 2/2, 2 missing |
| Opened | 2/4, 0 missing | 2/4, 0 missing |
| Cited | 1/4, 0 missing | 1/4, 0 missing |
| Used | 0/0, 4 missing | 1/2, 2 missing |
| Verified | 0/0, 4 missing | 1/2, 2 missing |

## Collect the first authorized sample

1. Before collection, choose one project, a shared zero minute, a consecutive
   acceptance window `[start, end)` and a capture cutoff `as-of >= end`. Record
   the selection privately. Create an operator-only directory outside the checkout
   and set `sample` to it. Use a distinct project label such as `p1` (p followed by
   one to nine digits). Only `--fixture` can load untagged logs, from fixed paths
   for `p0`. Each operator JSONL row in **every** file needs its own
   `"project":"p1"` from the source. Check provenance before labeling.
   Matching labels cannot detect a mislabeled source.
2. Assign stable opaque names under the [scorecard](../../../metrics/scorecard/README.md)
   rules. Unify aliases of each worker, writer and checker. Use the same names
   in the launcher and all extracts. Distinguish attempts and versions of evidence.
   Keep the mapping private. Never supply bodies, prompts, links, secrets or
   transcripts. Unknown fields are rejected, including nested ones. The exporter
   replaces names throughout with project-scoped SHA-256 digests. Only schema
   labels, decimal costs, counts, times, booleans and nulls pass through directly.
   Small domains can be guessed. Keep even the digests and reports private.
3. At the worker boundary, opt in to the writer below. Preserve the full
   project history through the cutoff in `job.jsonl` using the scorecard events,
   including prior starts, stopped, failed and replaced attempts, costs, reviews,
   explicit acceptance with change IDs, landings and reopens. In `memory.jsonl`
   use the [memory sidecar](../../../metrics/memory/README.md) with assignments on
   both arms, prior writes, preflight availability snapshots and actual lookups.
   Record `read` only from observed opens and `cited` from explicit citations.
   An empty evidence list confirms none for that stage. Omit unobserved stages.
   Keep file order for minute ties and set optional `captured` for late records.
4. Have a reviewer prepare `observations.jsonl` as described below. Use one
   JSON object per line with unique `id` per stream. Retain the same row and
   first capture on retry. Freeze all four files. For a sample covering minutes
   0 through 60, allowing captures through minute 90, run this single command.

```sh
python3 -m integrations.exograph.audit_export --project p1 --start 0 --end 61 --as-of 90 \
  --job "$sample/job.jsonl" --memory "$sample/memory.jsonl" \
  --receipts "$sample/delivery.jsonl" --observations "$sample/observations.jsonl" \
  --export "$sample/cohort.json"
```

5. Check `missing_sources`, `audit.project_gaps`, `audit.coverage` and each
   stage's missing count before interpreting fractions. Sources count unique
   rows through the cutoff across the project after the delivery exclusions
   below. Omit an optional file's flag if
   unavailable. Empty optional sources also appear as missing. No job history,
   a specified unreadable file, conflicting records, invalid input or an existing
   output file causes exit 2. Review small cells before sharing any counts.
   For local detail run
   `python3 -m metrics.handoff_audit --project p1 --start 0 --end 61 --as-of 90 --export "$sample/cohort.json"`.
   Rebuild from the original files for another cutoff. Each combined assessment
   uses the later minute and capture of its components. The bundle is a snapshot
   and cannot reconstruct earlier partial coverage.

## Record delivery at the boundary

[demo.act](demo.py) shows the insertion point for
[reconciliation's begin](../reconciliation/__main__.py). It calls
`worker.work(ticket, found["brief"])` and records the sources in that exact
brief after a successful return. The launcher's `found` list supplies attribution
only. For a separate worker process, use a trusted receipt of the actual payload
at the receiver. For each item acknowledged, call the following with the same
identifiers as the tagged inputs.

```python
from integrations.exograph.audit_export import record_delivery

record_delivery(path, project=project, issue=issue, attempt=attempt, minute=minute,
                evidence=source, writer=author, delivered=True)
```

Use a dedicated private append file `delivery.jsonl` or pass `None` as the path
to disable. Keep the launcher in control of the file, serialize writes, and
report recording errors locally. An ambiguous send, timeout, lookup result or
prepared brief gives no receipt. Use `False` only for confirmed non-delivery
for that item and attempt. Use the boundary minute and optional later `captured`.
The writer takes no content. It hashes the four names before writing. Pass this
file directly to `--receipts`. One project, issue, attempt and evidence identify
a delivery. Each receipt must fall within the known attempt bounds, even on
retry. For attempts running at first acceptance, later deliveries are excluded.
Job order distinguishes a repair started in the same minute after acceptance.
Repeats keep the first capture. Conflicting delivery results or authors need
operator reconciliation. A real retry of the job has a new attempt.

## What needs human review

Use the [audit observation schema](../../../metrics/handoff_audit/README.md#local-observations)
plus the project label. Reserve `delivered` for the separate boundary file.
Keep one final `outcome` per attempt and one final `handoff` per attempt and
evidence item. Omit unknown fields. Explicitly inventory expected evidence,
including omissions, independently of retrieval. Confirm the responsible writer,
any targeted request, failures, connection status and recurrence counts from
linked records. A failed check alone leaves the worker outcome unknown.

For use, inspect artifacts for explicit attribution to that evidence. Supply
the complete `actions` list with distinct artifact IDs, minutes and changes.
Use `[]` only after confirming no use. Review supersession separately. Have
someone independent of the worker and writers inspect each linked action in
the accepted revision at or after completion before adding a `check` with
`by`, `minute` and `retained`. A generic memory verification gives no such
credit. Under the audit rules, confirmed non-use or an action excluded from
the accepted changes can establish a negative even without a checker.
Positive verification requires the independent check. Nothing in the files
authenticates an observer or proves causal impact. Real coverage remains unknown.
