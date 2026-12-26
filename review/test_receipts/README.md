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
