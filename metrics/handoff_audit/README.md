# Where did a worker handoff break?

Run this read-only audit from the repository root with Python 3.9 or newer. It uses the standard library, reads one authorized export and writes JSON to standard output. It never connects to a service.

```sh
python3 -m metrics.handoff_audit --export metrics/handoff_audit/sample.json --project demo --start 0 --end 11 --as-of 12
python3 -m unittest discover -s metrics/handoff_audit
python3 -m unittest discover -s examples/replay
```

The [fictional example](sample.json) has **one** accepted issue, two changes and two attempts. The first failed. The second worker opened the correction at minute 5 and acted on the old decision at 6. An independent checker confirmed the edit survived acceptance at 10. The issue reopened at 12. Only one attempt has a bill. The recorded subtotal is 50,000 millionths of a dollar.

## Coverage gap for this installation

No authorized real export was supplied. **Real cohort size, loss rates, elapsed time and spend are unknown.** The repository has synthetic traces. Running the test against the [reconciliation export](../../integrations/exograph/reconciliation/fixtures/report) through minute 61 gives two accepted issues, four attempts and four eligible handoffs. Two opened the evidence and one cited it. Delivery, observable use and verification in accepted work are missing for all four. Those logs also lack explicit connection outcomes, reasons never recorded, targeted requests, repeat investigations, repeat questions and review rework. A lookup outage is visible. The failure of a check alone cannot identify a failed worker.

For a local run, the operator needs the following authorized extracts. Keep them and the output outside the repository. Do not include prose, prompts, links, secrets or transcripts. Use stable opaque names for joins and unify aliases for the same person or worker before export.

1. A complete project history through the observation cutoff in [scorecard format](../scorecard/README.md), including acceptance evidence mapped to changes, default-branch landings (including stack parents), reopens, starts, stops, failures, reviews and any per-attempt cost increments. Include failed and replaced work and earlier history, even outside the selection window. Use a reopen when a reversal invalidates acceptance. The audit never guesses a reversal from another landing.
2. When available, the [memory sidecar](../memory/README.md) including assignments on both arms, prior writes, eligibility snapshots, lookup outcomes, opens and citations. The reconciliation demonstration's `job.jsonl` and `memory.jsonl` already have these formats. Use the same clock and the same issue, attempt and evidence names throughout.
3. Where authorized records support them, the local observations below. They can come from an independent inventory, adapter receipts, work artifacts and an acceptance review. These are proposed export fields only. Omit anything unknown. No change to a logger or memory service is required.

### Bundle and window

Make one JSON object keyed by project. Each value holds `events` and optional `memory` and `audit` arrays. Put each decoded JSONL object in the corresponding array unchanged. For example, to package the **synthetic** reconciliation pair and print only aggregate counts, run

```sh
scratch=$(mktemp -d)
python3 -c 'import json, pathlib; p = pathlib.Path("integrations/exograph/reconciliation/fixtures/report"); print(json.dumps({"demo": {k: list(map(json.loads, (p / f).read_text().splitlines())) for k, f in [("events", "job.jsonl"), ("memory", "memory.jsonl")]}}))' > "$scratch/demo.json"
python3 -m metrics.handoff_audit --project demo --export "$scratch/demo.json" --start 0 --end 61 --aggregate
```

Each array has its own ID namespace. Use nonnegative integer minutes from a shared origin. Optionally add `captured` to any row for the minute first recorded. It defaults to occurrence. The audit includes captures through `--as-of` (default `--end`), orders by occurrence with array order breaking ties and ignores identical redeliveries. Keep that order for tied events. Later captures can revise a past cohort. Preserve capture times and quote the cutoff. Unknown fields, conflicting IDs and invalid histories fail with status 2.

The cohort includes **every** issue whose first completed acceptance falls in `[start, end)`. Completion requires an explicit acceptance and all its named changes reaching the default branch. The last of these events sets the position. A reopen before completion cancels the pending acceptance. Ties go to the first acceptance record. A later reopen stays attached to that delivery, even after a repair. This is historical verification. It says nothing about current validity.

Count attempts that ran by completion under the scorecard rules. Include later bills and stops for those attempts through the cutoff. Leave subsequent repair attempts out. Compare only completely assigned issues with one arm and one model, grouped by identical task, size, risk and model, with both arms present. `matched` uses the memory report's model labels. Unmatched issues stay in the overall totals. Assignment, prior experience and which issues reach acceptance can all bias these observations. They do not establish a cause or savings.

### Local observations

Use the same `id`, `issue`, `attempt`, `kind` and `minute` as the memory format, with distinct IDs for new observations. Here `minute` is when an assessment was made. Supply one final assessment per key. Keep any later capture time on that row. Use the scorecard's plain names for all references.

* **`outcome`**, once per attempt. Optional booleans are `failed` for the recorded worker outcome and `connected` for whether the adapter established a connection during this attempt including preflight. A report of no connection conflicts with a successful lookup, including an empty result or any returned evidence. Optional nonnegative counts are `repeat_questions`, `repeat_investigations` and `review_rework`. Count recurrences of a previously answered question or completed investigation and revisions explicitly requested in review. Use independently linked records. A second review or similar wording alone proves none of these.
* **`handoff`**, once per attempt and expected `evidence` name. Name the responsible `writer`. Identify relevant evidence independently of search results or success, including expected reasons never written. Optional `recorded` says whether the writer recorded the reason before work. `false` requires a confirmed omission at start. If delivery or later observations show the item existed, include a corroborating `wrote` during the attempt through completion and no later than assessment. The write must precede the first availability, return, read, citation, verification or action. Memory array order breaks minute ties within memory. A linked action requires a strictly earlier write. Without corroboration omit the ambiguous `recorded` field. Optional `request` is the memory ID of the targeted lookup under study or `false` for an observed absence of a request. Preselect the first targeted request if retried. Optional `delivered` requires a receipt at the worker boundary.
* Optional `actions` on a handoff is a complete list of independently linked, observable uses of this evidence in that attempt. The audit excludes uses after completion, even when the attempt continued. Actions outside the attempt are invalid. Each needs an artifact reference `id`, action `minute` and `change`. An empty list confirms non-use. Omit the list if unobserved. Supply a link only when the artifact explicitly attributes the action to the evidence. Timing, a lookup, a citation or matching files alone cannot establish use.
* On each action, omit `superseded` for unknown decision status. Use `false` for checked current or `{"minute":4,"correction":"new"}` for an authoritative correction already effective before the action. Use separate evidence names for versions. Omit ambiguous same-minute reversals. Optional `check` is an independent assessment of **that action in the accepted change**, for example `{"minute":10,"by":"checker","retained":true}`. It must be at or after completion. A named acceptance includes children carried by that stack at landing. An unnamed acceptance leaves membership unknown. The action must predate or coincide with its own landing and the checker cannot be the worker or a known writer. A generic memory `verified` row lacks the action and accepted change link.

### Reading the result

* A handoff is one evidence item per started, assigned memory-on attempt from another worker. Take the union of the independent inventory and the last complete `available` snapshot at or before start (at start means preflight). For snapshot-only items require a strictly earlier `wrote` from a different worker. Exclude own evidence and unknown authors, counting them separately. When there is no evidence of a record at start, a worker who writes the item before first observed contact gets no cross-worker credit, even when another writer was expected. Missing inventories can hide entire opportunities. `project_gaps` counts unmatched rows across the project. It also counts request references that cannot resolve to a joined lookup for the same attempt through the capture cutoff. The aggregate keeps these project-wide counts. `coverage` counts assignments, starts, stops and snapshots across cohort attempts and excluded or unlinked items.
* Each stage stands alone. `positive / observed` is its fraction, `missing` is outside the denominator. For conditional failures this includes inapplicable cases. A null means unknown or inapplicable. Treat each recorded memory stage as a complete list across its rows, including explicit empty lists. Use reads and explicit citations during the attempt through completion. Only handoffs with an observed action enter the stale-action denominator. A stale action counts even when the correction went unseen. `stale_after_read` additionally requires a read of that correction from its effective minute strictly before the action. A tie with the action is unknown.
* A recorded omission, available but undelivered evidence explicitly never requested, a healthy targeted lookup missing available evidence, a returned item explicitly undelivered, an unopened delivery and opened but unused evidence are separate observations. They need not be mutually exclusive. Count a retrieval miss only when the evidence was visible at start and in the last snapshot before the targeted lookup, including any intervening visibility changes. The lookup must have status `ok` or `no_hits`. Count a worker as never asking only with a confirmed connection, no lookup returning that item and no recorded open, citation or use. Any lookup can expose a delivery miss, including prefetch. If an open, citation or action shows that the item reached the worker by some route despite an explicit negative delivery receipt, leave the delivery miss unknown. A denied reader (including revocation), a degraded or stale lookup and a timeout/unavailable lookup are counted separately from a confirmed connection failure. A denial alone cannot explain why access was refused.
* `per_attempt` reports recorded totals, medians and coverage. Actual and estimated costs stay separate in integer millionths of USD. `per_issue` includes elapsed minutes from first start to completion and scorecard retries (parallel starts excluded). Reviews and failed checks count recorded events only, so zeros are lower bounds. Missing starts leave elapsed and retries unknown.
* Follow `examples` as **one-based** positions in `issues`, then `attempts`, then `handoffs` where applicable. Row numbers point into the original arrays. `evidence` gives a memory row and list position. For example, `[1,2,1]` in the sample leads to audit row 1 and the second attempt's memory rows. Keep all paths local.

### Share a regression

Add `--aggregate` to emit counts and coverage only. Inspect small cells for disclosure risk before sharing any counts. Never publish the underlying real data or local report. To reproduce a class listed under `examples`, replace all details with its fixed synthetic scenario and run the same audit again.

```sh
scratch=$(mktemp -d)
python3 -m metrics.handoff_audit --export metrics/handoff_audit/sample.json --project demo --start 0 --end 13 --regression stale_after_read > "$scratch/regression.json"
python3 -m metrics.handoff_audit --export "$scratch/regression.json" --project demo --start 0 --end 13
```

The scenario preserves the failure class only. No input names, times, amounts or text are copied. Tests replay each class and check that the same failure is detected.
