# Revisit held findings after a base change

Run this offline before replaying a repair in the [held workflow](../README.md#finish-a-held-change).
It suggests where to look and what to recheck. Every finding stays open.
The report cannot approve a change, close a finding, modify the router's
history or reset its review limit.

## Supply locations and snapshots

1. Take the unresolved IDs from the router or [finding history](../finding_history/README.md)
   for one issue. Pair each with the location from its original report. Group
   locations by reviewed base and PR head. Keep older reports with their own
   pins. The router alone does not provide line coordinates.
2. Save a JSON array like this synthetic `lost` example as `locations.json`.
   Use `side` of `reviewed_base` or `proposed` (the PR snapshot). Ranges are
   one-based and inclusive. Repeat an ID for multiple locations. Use opaque
   IDs of 1–80 ASCII letters, digits, underscores or hyphens.

```json
[{"id":"lost","side":"proposed","path":"src/journal.py","start":2,"end":2}]
```

3. Independently pin the original base, proposed change and latest base by
   full lowercase commit ID. Use a trusted local repository root and list
   only authorized literal file paths with `--path`, including possible move
   destinations. All rows share this search area. Keep separate access
   boundaries in separate runs. Never infer permissions from a finding.
   Omit an unavailable pin to record missing evidence.
4. From the Factory root with Python 3.9+ and Git 2.39+ on POSIX, run

```sh
python3 -m review.base_drift.compare --repo "$repo" \
  --reviewed-base "$original" --proposed "$head" --current-base "$latest" \
  --path src/journal.py --path src/archive.py locations.json
```

## Interpret each location

`counterpart` maps the supplied range to the opposite reviewed snapshot.
`from_reviewed_base` and `from_proposed` separately map those two locations
to the current base. A missing counterpart due to deletion leaves its
projection null. No ambiguous candidate is used for a second mapping.

For example, suppose the PR changes `return True` to a row-count check.
If main independently adds that check, the projections can show `overlap`
from the original base and `untouched` from the proposal. If main later
drops the check, the two states reverse. Both cases require comparing the
edits and repeating the reproduction. Matching text cannot confirm a fix.

| State | Evidence within the listed files |
| --- | --- |
| `untouched` | The exact unique range and immediate neighbours still match at the same coordinates. |
| `adjacent` | The range matches in place but an immediate neighbour changed. |
| `moved` | The exact range has a unique new path or offset, including a shift from an earlier insertion. The original region is empty or contains the match. Check `adjacent_changed` too. |
| `overlap` | The range changed. Its unique immediate flanks or file edges bound a candidate replacement in the same file. |
| `deleted` | No exact match and the original path or bounded region is gone or empty. This also covers PR-only additions mapped back to the base. |
| `insufficient` | Missing data, invalid origin, repeated text, competing edits or uncertain boundaries prevent a reliable mapping. See `reason`. |

`candidates` gives locations only. An empty list records an observed absence
of candidates. Null means unavailable. An insufficient comparison may list
one or several possibilities. Keep them unresolved. Use `required_review`
to prioritize reconstructing uncertain locations, inspecting removals,
comparing edits or checking surrounding code. Recheck the finding even
when all three comparisons are untouched. Return the report to the
independent reviewer within the same access boundary. Reconcile the plan
before repair. Revision binding (#128) and [repair verification](../repair_scope/README.md)
(#212) remain separate steps.

## Limits and checks

- The report includes supplied IDs, paths, ranges and pins. Keep it under
  the source access controls. There is no source text or Git diagnostic
  in the report. Exit 0 means a report was produced, including incomplete
  results. Exit 2 means invalid input, including a repository path without
  a `.git` entry such as a worktree subdirectory. Neither authorizes action.
- The tool reuses the repair verifier's read-only Git helpers and the
  router's path validation. Git runs from the system default search path
  with transports, replacement refs and inherited configuration overrides
  disabled. No checkout, fetch, diff driver, command from a report or
  worktree edit is performed. Use trusted local configuration and object
  stores. This is no sandbox or repository integrity check.
- Use small sets of regular UTF-8 text files without NULs. LF separates
  lines and terminators count in comparisons. Executable-bit changes alone
  do not affect text locations. Review file modes separately. Missing objects, symlinks,
  gitlinks and unsupported files make the affected snapshot unavailable
  for the whole search. Shallow or promisor repositories are unsupported.
  A path absent in a readable tree is different from an unavailable tree.
- This compares three snapshots in memory. It cannot authenticate pins,
  establish ancestry, track intermediate reversions, inspect excluded paths
  or infer semantics. A move with edits may look like deletion, and a
  unique copy may look like a move. A bounded replacement may span several
  edits. Review the surrounding diff and reproduction independently.

Run the synthetic histories with isolated temporary homes from the repository root.

```sh
python3 -m unittest discover -s examples/replay
python3 -m unittest discover -s review/base_drift -v
```
