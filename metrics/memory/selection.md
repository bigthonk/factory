# Briefing selection audit

Which relevant references would the title miss, and what would it cost
to use declared ownership instead? Run this offline from the repository root
using Python 3.9+ and the standard library.

```sh
(set -e
export HOME="$(mktemp -d)" PYTHONNOUSERSITE=1
trap 'rmdir "$HOME"' EXIT
python3 -m unittest discover -s examples/replay
python3 -m unittest discover -s metrics/memory
python3 -m metrics.memory.selection --fixture
)
```

## Frozen protocol v1

Freeze these [rules](brief_rules.py) before constructing the synthetic holdout.
Use one authorized local snapshot and the same task and reference inventory
for both arms. Evaluate every fully observed task once. No tuning, ranking,
clipping, lookup or assignment changes.

1. Replay the current title-only selector's captured matches before audience
   filtering. This checkout has no runnable title-only briefing selector.
   For the synthetic baseline, match any configured keyword against whole
   case-folded alphanumeric words of the title. Punctuation and underscores
   separate words.
2. When both the task and reference list paths, replace that reference's
   title match with a test for any ownership overlap. Use the dispatcher's
   case-sensitive write declarations against literal repository filenames.
   Otherwise retain its title match. Never infer a rename or match a basename
   alone. A known empty list differs from an unknown input.
3. Intersect both sets with the exact pre-approved references for this task.
   Count would-be scope violations blocked here separately from any violations
   in the final sets. Neither selector can authorize an audience.
4. Score the final sets against separately supplied complete labels. Count
   missed relevant and falsely included references per task, and sum rendered
   reference bytes once per selected reference per task. Report coverage
   and the same measures by fixed challenge (vague title, shared filename,
   renamed code, irrelevant keyword or other). Publish only aggregates.

## Synthetic holdout

The rules were committed in `250b876` before the [snapshot](fixtures/selection.json)
and [handwritten labels](fixtures/selection_labels.json). These ten invented
tasks have eight relevant task/reference pairs. All ten were scored.
Each cell gives title then path. Sizes simulate rendered UTF-8 byte counts.

| Challenge (two tasks each) | Missed | False inclusions | Bytes | Blocked | Scope violations |
| --- | ---: | ---: | ---: | ---: | ---: |
| Vague title | 2 / 0 | 0 / 1 | 0 / 345 | 0 / 2 | 0 / 0 |
| Shared filename | 1 / 0 | 0 / 1 | 105 / 455 | 0 / 0 | 0 / 0 |
| Renamed code | 1 / 1 | 0 / 0 | 90 / 130 | 0 / 0 | 0 / 0 |
| Irrelevant keyword | 0 / 0 | 2 / 0 | 340 / 105 | 1 / 0 | 0 / 0 |
| Other | 0 / 0 | 0 / 0 | 100 / 100 | 2 / 2 | 0 / 0 |
| Total | 4 / 1 | 2 / 2 | 635 / 1135 | 3 / 4 | 0 / 0 |

Path matching recovered four references and lost one for 500 extra bytes.
The rename row hides a swap. An old path missed a useful title match,
while a reference already indexed at both locations was recovered. The
two irrelevant keyword matches disappeared. A broad write declaration and
two different findings about the same file added two false inclusions.
The selection count rose from six to nine. No rule wins on every measure.

## Replay a local snapshot

This is a local input proposal. It runs beside the existing [memory
report](README.md). Selection cannot establish delivery, reading, citation
or usefulness in completed work.

1. Have the trusted launcher verify audit access **before** collecting
   anything. Partition by project, repository, service, vault, revision,
   time and reader access. Freeze one complete inventory per partition
   with an opaque, unique `snapshot` name shared by both files. Keep
   files and reports private and outside the checkout. Small groups may
   identify individual tasks. The audit cannot authenticate the files,
   detect omissions or check later withdrawals.
2. Use only reviewed references visible to the auditor. For each task,
   independently resolve the exact `eligible` allowlist. Check current
   [brief candidate](../../integrations/exograph/brief_candidates/) approval
   and source visibility, revision, expiry, all required tags, issue or
   capability restrictions and any additional access policy. An approved
   proposal alone grants no access. If eligibility is incomplete, use
   `null` for the whole task's allowlist. Never derive access from title,
   paths, labels or previous delivery.
3. In `references`, assign a distinct `id` to each evidence version.
   Supply whole-word `keywords`, literal repository-relative filenames
   in `paths` and positive `bytes` measured as
   `len(rendered_line.encode("utf-8"))` including its newline. Keep the
   text out of the snapshot. Include known rename aliases only if
   available at selection time. Freeze metadata before labeling. Omit
   no records based on either selector. An incomplete inventory cannot
   establish a miss rate.
4. In `tasks`, use one row per `issue` with its original `title`,
   [declared writes](../../dispatcher/conflicts/paths.py) and `eligible`
   reference IDs. Set `baseline` to `captured` and include `title_hits`
   for **every** task from the existing title-only matcher on this
   inventory before gating. Never substitute a clipped or delivered brief.
   For the offline keyword model set `baseline` to `keywords` and omit
   `title_hits` everywhere.
5. Have a reviewer blind to both outputs judge the full eligible set
   from task requirements and evidence. Supply a separate `labels` row
   per `issue` with all `relevant` IDs and one fixed `case` as in the
   example. The synthetic judgments are manual examples independent of
   the matching code. They have no external validation.

After authorizing both local files, run

```sh
python3 -m metrics.memory.selection --authorized --snapshot "$sample/selection.json" --labels "$sample/selection_labels.json"
```

The flag confirms the caller's own authorization check. Without it the
command refuses custom files before opening either. Only aggregate JSON
goes to stdout. No task paths are opened. No reference goes to a worker.
The tool has no access to dispatch or the review store.

- Missing label rows and `null` values for title, writes, eligibility,
  captured hits or relevance exclude that task from both arms. `missing`
  counts each reason, so one unscored task can contribute several.
  `overall` is null when none were scored. An absent case has no scored
  tasks. Empty lists are observed empty sets. Unknown reference sizes
  (`null`) make only affected byte totals null and increment `unknown_sizes`.
- Repeated fields, duplicate IDs, conflicting scope and relevance,
  mismatched snapshots, dangling references, invalid paths and unreadable
  files exit 2 without a report. Use the fixtures for required field names.
- `blocked` counts raw matches outside eligibility. `scope_violations`
  checks the final selection against eligibility. Neither counts as a
  relevance label. Bytes exclude shared prompt overhead and any later
  truncation. These small synthetic results cannot predict production
  selection quality, cost or behavior after dispatch.
