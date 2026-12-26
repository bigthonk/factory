# Audit proposed ownership after landing

Run from the repository root with Python 3.9+ and the standard library.

```sh
python3 -m dispatcher.ownership_audit dispatcher/ownership_audit/sample.json
python3 -m unittest discover -s dispatcher/ownership_audit
python3 -m unittest discover -s examples/replay
```

The [synthetic cohort](sample.json) scores all 15 pairs of six issues.
Two pairs had overlapping write declarations. Only one shared a changed
file, giving **1/2 precision (50%)**. There was **one missed collision**.

| Issues | Evidence | What to reconsider |
| --- | --- | --- |
| alpha, beta | Sibling scopes `src/a` and `src/ab` missed `manifest.json` in both PRs and reviews | Declare each view file and the shared manifest. Rerun preflight before scheduling similar changes together. |
| guide, move | `docs/` overlapped `docs/api`, but the guide edit touched neither side of the rename | Narrow the guide to `docs/start.md` and reconsider the unused `notes` claim. Both reviews mentioned `docs/style.md`. |
| patch, remove | Editing and deleting `legacy/helper.py` confirmed a conflict | Keep the shared path visible. Review overlap is unknown. |

The other 12 pairs were disjoint on observed writes. The results are
advisory. The command never changes scopes, issues or scheduling decisions.

## Prepare one local export

1. Save the [planner](../README.md) task rows used for a single dispatch
   cohort. Include proposals held for conflicts if you want to measure
   unnecessary holds. Select comparable work in **one repository and one
   access boundary**. Use the original declarations, including the actual
   claim scopes if they superseded the queue. Keep a consistent issue ID.
2. After verifying landings and associations, for example with the
   [GitHub outcomes](../../integrations/github/README.md) workflow, join
   the corresponding final PR inventories by issue. The outcomes adapter
   doesn't supply file or review paths. Supply them separately from an
   authorized export of the same revisions. Never infer a landing from a
   passing check. Exclude ambiguous associations or leave the PR absent.
3. Use the local fields below and pipe the JSON to
   `python3 -m dispatcher.ownership_audit -` or pass a file as above.
   Inspect `pairs` alongside `issues` before adjusting future declarations.
   Exit 0 means a report was produced, including when evidence is missing.
   Invalid input exits 2. No shared interface changes are required.

| Field | Meaning |
| --- | --- |
| `repo` | One project name like `demo/catalog`, or `local`. Run separate audits for different projects. |
| `generated` | Explicit project scopes for generated outputs to ignore, or `[]` to retain all. Use trusted project policy. |
| `tasks` | Planner tasks or just `issue`, `reads`, `writes`. As in [conflicts](../conflicts/README.md), missing or null scopes or two empty lists mean unknown ownership. |
| `landed_prs` | At most one row per issue, with `issue` and a unique positive `number`. Missing or null means no inventory available. Split cohorts with multiple landings per issue or reconcile them upstream. |
| `files`, `files_complete` | PR file rows as in conflicts. Only an explicit `true` with an array confirms completeness. Use `false` for partial pages and omit unavailable lists. A verified empty array with `true` means zero writes. |
| `review_paths` | Optional complete list of literal paths raised during that PR's review, including related files. Use `[]` for no paths and null or omission for unavailable or partial review data. Supply no comment text or identities. |

The audit opens only its input. It cannot check permissions, detect silent
omissions or retrieve missing pages. Omit restricted data and mark the
affected lists incomplete. Reports include issue IDs, PR numbers, scopes
and paths, including excluded generated paths. Keep them under the same
access controls as the inputs.

## Interpret the evidence

- Matching reuses `dispatcher.conflicts` for whole components, globs and
  literal filenames. Paths are case sensitive. Dot components and repeated
  separators collapse. No symlinks or rename histories are followed.
  A deletion counts as a write. A rename counts both names, and a missing
  old name makes the list incomplete. Copies count only the destination.
  Unchanged entries do not count. Generated rules filter each endpoint
  and reviewed path separately. Predictions retain the original scopes,
  so a claim solely for ignored output can look over-broad.
- `outside_writes` shows observed edits the issue failed to declare.
  `unused_writes` lists claims covering no observed edit. For complete
  inventories, `suggested_writes` gives the tightest plain file list for
  those observations, including overlooked files. It is null if the
  planner cannot represent a name safely. Check enclosing directories,
  generated outputs and future needs manually. Preserve necessary reads.
- Each unordered issue pair counts once. `predicted_writes` gives example
  paths where declared writes intersect. `shared_writes` gives actual common
  edits. A prediction with any shared edit is confirmed, even if that edit
  was elsewhere. Check individual scope misses too. A prediction without
  a shared edit is over-broad. A shared edit without a prediction is missed.
  Precision is confirmed divided by confirmed plus over-broad, or null
  with no predictions. Incomplete declarations or file lists yield
  `unknown` and stay out of the score. Known hits survive, but absent
  evidence cannot establish an empty intersection.
- `hard_conflicts` also shows read/write warnings from preflight. PRs
  cannot verify actual reads. `review_overlap` lists paths mentioned in
  both reviews, and `review_outside_scope` flags paths outside an issue's
  reads and writes. Review evidence is separate from the write score.
  Null means unavailable and an empty array means verified empty.
  Shared paths need not imply simultaneous work or a merge conflict.
  The comparison is quadratic in issues and intended for small cohorts.
