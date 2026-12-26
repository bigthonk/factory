# Preview a landing order

Run from the Factory root with Python 3.9+ and the standard library.

```sh
python3 -B -m review.landing_order < review/landing_order/sample.json
python3 -m unittest discover -s examples/replay
python3 -m unittest discover -s review/landing_order
```

In the [synthetic queue](sample.json), consider **schema → api → docs** together.
Keep that tested order. The older notes change also touches `guide.md` and
waits. Client depends on api, producer and consumer failed together despite
disjoint paths, and retry has a flaky required check. The preview estimates
**one invalidated integration check versus three for FIFO** on the next base
advance. These are simulated counts.

## Use after review, before an operator decision

1. Assemble one authorized export per repository and base from the same
   observation. Use complete file lists as in [path preflight](../../dispatcher/conflicts/README.md),
   including both sides of renames. Check [review evidence](../README.md)
   for the exact revision and apply the operator's independent review policy.
   A router recommendation alone cannot satisfy that policy. The
   [GitHub outcomes adapter](../../integrations/github/README.md) lacks
   required-check policy and complete path data. Keep missing data unknown.
2. Include existing [composition reports](../composition/README.md) for
   the same repository and trusted integration suite. The report format
   does not identify either, so the exporter must enforce this boundary
   and retain all unresolved failures. Never supply commands or raw logs.
3. Obtain a fresh comparison from the trusted source and pipe the JSON to
   the preview. Inspect `next_group`, its pinned revisions, `deferred` in FIFO
   order and the first blocker for each `held` branch. Refresh on any change,
   including after landing a dependency. Never continue down an old queue.

Only stdin and stdout are needed. The CLI cannot fetch, run checks, merge,
approve, or update state. Keep input and output inside the original access
boundary. Names and revisions can be sensitive. The preview cannot authenticate
exports, detect omitted facts or catch changes after observation. Use only
synthetic data here.

## Local input contract

These fields extend the workflow locally. No shared schema changes.

- `snapshot` and `current` each give `repo`, base branch `base`, a string
  `generation` and `revisions` mapping the base and every queued branch to
  distinct tips. Advance the generation on any evidence or policy change.
  Obtain `current` independently. A different repository or base branch
  gives `scope_mismatch`. A moved tip or generation gives `stale_snapshot`.
  Both, like missing or inconsistent inventories, yield no order or estimate
  (exit 1).
- `heads` is oldest first, one row per `branch`. Require literal
  `mergeable: true` and `review` with current `revision` and explicit
  `requirements_met: true` covering required reviews and unresolved findings.
  `required_checks` lists every required name including `integration`.
  `checks` pins the base **tip** and head `revision`. Each required name
  in `results` must be `passed`. Preserve `failed`, `pending` or `flaky`
  until resolved by policy. Missing or unrecognized results are unknown.
- `depends_on` lists outstanding prerequisites. Remove a name only after
  confirming it landed on this base. Open dependencies, including cycles,
  wait. An absent parent is unknown. `paths` lists nonempty, canonical,
  case-sensitive repository-relative filenames. Shared files and
  file/directory overlaps prevent grouping even with a clean receipt.
- `reports` is an array of unmodified composition results. Use `[]` for a
  known empty inventory and `null` for unavailable data. Match base and
  participating tips for each trial, including diagnostic subsets.
  Duplicate tips invalidate the entire report. Ignore
  stale trials after validating their status and any claimed clean exit.
  An unpinned inconclusive report contains only `status` and `reason`.
  An inconclusive result supplies no verification. Any current
  failure or conflict holds all its participants even alongside a clean
  result. In a hold, `report` indexes the array from zero and `trial` is
  zero for the full run or one plus the subset index. This conservative
  rule can hold innocent participants until the exporter resolves the failure.

An evaluated preview exits 0 even if empty. Holds distinguish `blocked`,
`unknown` and `stale` in order of composition failure, mergeability, review,
checks, dependencies and paths. Missing or null snapshot fields give
`unknown_snapshot`. Malformed JSON, duplicate keys or tips, a supplied
non-null snapshot or inventory of the wrong type, missing or duplicate
head names, invalid head rows or invalid receipt structure exit 2 without
a preview.

## Ordering and cost model

Take the largest clean, independent group of eligible heads, breaking ties
lexicographically by the members' FIFO positions in tested order. Without
one, take only the oldest eligible head. Never infer a larger set from pairs,
reuse a prefix of a longer trial, or reorder a receipt. A deferred branch
needs separate consideration because of overlap or missing joint evidence.

FIFO gets the longest independently verified exact prefix of the same
eligible queue, falling back to one head. Both estimates subtract group
size from eligible count. Assume one base-sensitive integration result per
eligible head and a workflow that accepts the exact composed group in one
base advance. Other checks, future advances, and held heads are excluded.
A host that requires a new run after every merge may save nothing. A clean
composition covers only its selected check and cannot prove compatibility
under another merge strategy or authorize bypassing any required check.

Recompute once per fresh export. `work` counts head evaluations and pinned
trial inspections, including stale trials. Unpinned inconclusive reports
only increment `inconclusive`. Each candidate compares the paths of its own
members. There is no generated subset search or retry loop. The large replay
evaluates 508 heads and one supplied trial. This bounds work by the export
and its path data, without optimizing later groups or maintaining a cache.
