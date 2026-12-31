# Hand off a test run

From the repository root, use Python 3.9+ and the standard library. The four
reports are simulated. The first command deliberately exits 1.

```sh
d=review/test_receipts
python3 "$d/receipt.py" "$d/fixtures/inventory.json" "$d/fixtures/cargo.json" "$d/fixtures/discovery.json" "$d/fixtures/shard.json" "$d/fixtures/rerun.json"
python3 -m unittest discover -s review/test_receipts
python3 -m unittest discover -s examples/replay
```

Expect `incomplete` with 3 passed, 0 failed, 1 skipped, 2 absent, 1 filtered
and 1 cancelled. The Cargo report marks one case ignored. Python discovered
nothing despite finishing. The browser shard selected `pay` but supplied no
result for it, and excluded `confirm`. The interrupted rerun preserved a
pass and an explicit cancellation.

## Use in review

1. Before testing, pin the required cases independently of discovery, along
   with the expected run ID, immutable revision and platform in a trusted
   [inventory](fixtures/inventory.json). Give every rerun a fresh run ID,
   even on the same revision. Use separate receipts for different platforms.
2. Have the local runner export one structured report per suite in the
   format below. Supply those files explicitly after the inventory. Omit a
   missing report to record an absent suite. Never fill gaps from an earlier
   run or infer a selection from which cases produced results.
3. Retain the inventory, reports and JSON output together within the original
   access boundary. A new reviewer can rerun the command, compare the
   revision against the reviewed snapshot and cite a case precisely, e.g.
   run `run-2`, revision `rev-b`, JSON pointer
   `/suites/browser:checkout/checks/pay`. Check the corresponding
   [report](fixtures/shard.json) for the original selection.
4. For the [review router](../README.md), record a `passed` or `failed`
   observation only for that verdict on the matching revision. Leave an
   incomplete or invalid run pending and request fresh evidence. The router
   cannot represent missing coverage or invalidate a prior pass on the same
   revision from this receipt alone. Check the run ID separately. This tool
   writes no events, makes no approval decision and grants no access.

## Local JSON format

Use UTF-8 objects with unique keys. All IDs are exact and case-sensitive,
using `[A-Za-z0-9._:-]+` as in the [event proposal](../../contracts/events/README.md).
Qualify suite IDs by target or project to avoid collisions. Case IDs need
only be unique within a suite. Use stable, safe aliases for parameterized
names. The inventory's `suites` maps each suite ID to a nonempty list of
required case IDs. An empty inventory is invalid.

Each report, such as [Cargo](fixtures/cargo.json), supplies

- `run_id`, `revision`, `platform` matching the inventory, and `suite`.
- `selection` as `"all"` or the exact list of selected case IDs, possibly
  empty. The complement is filtered. Use separate inventory suites for
  independently reported shards. Duplicate suite reports are ambiguous.
- `started_at` and `ended_at` in UTC (`YYYY-MM-DDTHH:MM:SSZ`). Only a
  cancelled suite may have a null end.
- `state` as `finished`, `failed` (including a runner failure) or `cancelled`.
- `results` mapping selected case IDs to `passed`, `failed`, `skipped`,
  `ignored` or `cancelled`. Only explicit results count. An omitted selected
  case stays absent even after interruption. Ignored cases count toward
  skipped totals and retain their own label under `checks`.
- Optional `stdout`, `stderr` and `logs` are discarded. Other fields and
  results outside the selection are rejected.

| Verdict | Exit | Meaning |
| --- | --- | --- |
| `passed` | 0 | Every required suite finished and every required case passed. |
| `failed` | 1 | A case or suite failed. Other coverage gaps remain visible. |
| `incomplete` | 1 | No known failure, but coverage or completion is missing. |
| No receipt | 2 | Invalid or unreadable input. Check stderr and correct the source. |

This local format assumes normalized reports from a trusted producer.
It does not parse native console output, authenticate results, discover
tests or verify inventory completeness. Include all reported cases in the
inventory. Translate unknown outcomes conservatively and keep runner errors
visible. Use only authorized local files of reasonable size. Inputs are read
in memory and no paths within them are opened. IDs, selections and times
remain visible, so keep sensitive data out of those fields and restrict the
receipt like its sources. No account, network or shared schema change is needed.

## Verify a bounded repair

`verify.py` binds a reported repair to an immutable failing receipt and a
subsequent receipt produced by `receipt.py`, checking stable case identity
(`suite`, `case`), reviewed revision and environment (`platform`). It leaves
all input receipts untouched and emits evidence directly usable by
[review/route.py](../README.md) without editing it.

From the repository root, try the simulated before/after repair fixtures:

```sh
d=review/test_receipts
f="$d/fixtures/repair"
python3 "$d/verify.py" "$f/repair.json" "$f/before_receipt.json" "$f/filtered_receipt.json"
python3 "$d/verify.py" "$f/repair.json" "$f/before_receipt.json" "$f/verified_receipt.json"
python3 -m unittest discover -s review/test_receipts
python3 -m unittest discover -s examples/replay
```

The first command deliberately exits 1 with `verdict: "unverified"`,
`missing_data: true`, `negative_result: false` and `reasons: ["case_filtered"]`:
the runner executed only `parse::small` and reported zero failures, filtering
out the previously failing case `parse::large`. The second command exits 0 with
`verdict: "verified"` and populates `route_evidence` for `review/route.py`.
Omit the third argument (`verify.py repair.json before_receipt.json`) when no
subsequent receipt exists yet to record `missing_subsequent_receipt` without
marking the repair failed.

You can also regenerate the three immutable receipts from the raw reports under
`fixtures/repair/` using `receipt.py` into a disposable directory and pass
those files to `verify.py`.

### Use from the existing review workflow

1. Capture the failing run with `receipt.py` on `base_revision` and keep that
   receipt file immutable within the original access boundary.
2. Create a local [repair binding](fixtures/repair/repair.json) linking
   `repair_id`, `issue`, `base_revision`, `reviewed_revision`, `environment`,
   `failing_run_id` (and optional `subsequent_run_id`), each finding's `id`,
   inert `command` and failing `(suite, case)` pairs, plus any explicit
   `case_mappings` (`suite`, `from_case`, `to_case`, `reason`) when a test case
   was intentionally renamed within the same suite.
3. After the repair, run `receipt.py` on `reviewed_revision` with a fresh run
   ID and pass the binding plus both receipts to `verify.py`.
4. Feed `route_evidence` into [review/route.py](../README.md) without modifying
   the router:
   - **Verified (`verdict: "verified"`, exit 0):** copy
     `route_evidence.review_fixed` into an independent `review` event's `fixed`
     list (ordinary replay), or copy `route_evidence.held_verification_results`
     into the `verification` event's `results` list (`--held`).
     `pinned_inventory_passed` reports whether every case in the pinned failing
     inventory passed, while `head_inventory_verified` is always `false` and
     `route_evidence.check_kind` stays `null`: `verify.py` cannot prove that
     the pinned inventory includes newly added tests on `reviewed_revision`.
     Record the ordinary head `passed` check event in `review/route.py`
     separately only after independently confirming head-inventory completeness
     and observing a passing `receipt.py` verdict on that head inventory.
   - **Negative result (`verdict: "failed"`, exit 1, `negative_result: true`):**
     an explicit failure occurred on the matching `reviewed_revision` and
     `environment` (bound case failed, target suite failed, or a regression
     occurred in a suite from the pinned inventory). A failure
     confined to an unexpected shard does not count as a regression.
     Record `route_evidence.check_kind`
     (`"failed"`), keep `review_fixed` empty, and in `--held` mode pass
     `route_evidence.held_verification_results` when present so the router
     escalates with the failed finding.
   - **Missing data / withheld (`verdict: "unverified"`, exit 1,
     `missing_data: true`, `negative_result: false`):** verification is
     withheld if a bound failing case was filtered, ignored, skipped,
     cancelled or absent, or if its suite was cancelled or absent. A targeted
     rerun may leave unrelated cases or suites unexecuted as long as they
     remain in the receipt inventory. Other reasons to withhold verification
     include a missing subsequent receipt, a rename without explicit mapping,
     wrong shard, different revision or environment, reused run ID, stale
     timestamp, unbound failing case or inconsistent suite/case count.
     Leave `review_fixed` empty, withhold the `--held`
     `verification` event (so the router stays at `verify` rather than falsely
     escalating as a failure), and do not emit a `passed` or `failed` check
     event.

| Verdict | Exit | Meaning |
| --- | --- | --- |
| `verified` | 0 | Every bound failing case passed in a finished suite on the matching revision, environment and shard with consistent suite counts and no regressions. |
| `failed` | 1 | Negative result observed on the matching revision and environment (`negative_result: true`). Any concurrent coverage gaps stay visible in `reasons`. |
| `unverified` | 1 | Verification withheld due to missing data, unexecuted status or binding/count/shard/revision/environment mismatch (`negative_result: false`). |
| No report | 2 | Malformed, internally inconsistent, duplicate-key or unreadable JSON input. Check stderr and correct the source. |

### Access boundaries and limitations

- Original receipts and repair bindings are opened read-only and referenced by
  `run_id`, revision, platform and SHA-256 digest in the output. SHA-256
  digests identify the exact local input bytes that were compared; `verify.py`
  does not verify those digests against an external signature or trusted store,
  so consistently rewritten local JSON is accepted as a new input with a new
  digest. Input filenames, raw logs and parser diagnostics are never echoed
  (including on argument errors). Identifiers (`repair_id`, `issue`, `run_id`, revisions,
  platform/environment, finding/suite/case IDs), counts, statuses, verdicts,
  digests, caller-supplied `command` strings and mapping `reason` strings
  (carried in `applied_mappings` for all applied renames and in
  `mapping_reason` on mapped bound cases) remain visible in the report, so keep
  sensitive data and private paths out of those fields and restrict the output
  like its sources.
- `command` and mapping `reason` fields are inert printable strings carried for
  auditability and `review/route.py` evidence. `verify.py` never executes
  commands, inspects Git or reads paths inside input JSON.
- Verification requires identical suite sets, suite counts and per-suite case
  counts between the failing receipt and the subsequent receipt (accounting for
  explicit 1-to-1 `case_mappings` within the same suite) and completed failing
  suite timestamps (`ended_at` non-null) strictly earlier than subsequent suite
  start times (`started_at > max(before.ended_at)`) so post-repair ordering is
  demonstrable. If a repair also adds brand-new test cases, verify the
  regression rerun against the pinned failing inventory first, then
  independently confirm head-inventory completeness and run the expanded
  inventory before recording a passing head check in `review/route.py`.
- `verify.py` trusts the normalized receipts, timestamps, environment labels
  and explicit rename justifications supplied by the caller. It cannot prove
  semantic equivalence of a renamed test, authenticate runner identity or
  authorize landing a change.
