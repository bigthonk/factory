# Does the briefing gain survive a fixed budget?

At **256 bytes and two references per task**, the hybrid kept all four
recoveries from the [earlier comparison](../selection.md) and retained the
title match lost after a rename. It spent 585 more bytes than title alone
and included one more irrelevant reference across ten synthetic tasks.
On seven new tasks it recovered one and displaced one against title alone.
A tighter budget cut the original four recoveries to two.

## Reproduce offline

Run from the repository root with Python 3.9+ and the standard library.

```sh
(set -e
export HOME="$(mktemp -d)" PYTHONNOUSERSITE=1
trap 'rmdir "$HOME"' EXIT
python3 -m unittest discover -s examples/replay
python3 -m unittest discover -s metrics/memory
python3 -m unittest discover -s metrics/memory/hybrid
for fixture in existing holdout; do
  python3 -m metrics.memory.hybrid --fixture "$fixture"
  python3 -m metrics.memory.hybrid --fixture "$fixture" --bytes 128 --items 1
  python3 -m metrics.memory.hybrid --fixture "$fixture" --bytes 512 --items 4
done
)
```

All runs scored every task, with eight relevant task/reference pairs in
the existing sample and six in the new one. T/P/H means title, path and
hybrid. +/− counts relevant pairs recovered and displaced relative to the
named comparator. All final scope violation counts were zero.

| Sample | Bytes / items per task | Missed T/P/H | False inclusions T/P/H | Bytes used T/P/H | Hybrid vs title +/− | Hybrid vs path +/− |
| --- | ---: | ---: | ---: | ---: | ---: | ---: |
| Existing | 128 / 1 | 4/3/2 | 1/1/2 | 525/640/855 | 2/0 | 1/0 |
| Existing | 256 / 2 | 4/1/0 | 2/1/3 | 635/895/1220 | 4/0 | 1/0 |
| Existing | 512 / 4 | 4/1/0 | 2/2/4 | 635/1135/1460 | 4/0 | 1/0 |
| Held out | 128 / 1 | 5/5/4 | 1/2/3 | 214/352/566 | 1/0 | 1/0 |
| Held out | 256 / 2 | 2/3/2 | 1/3/2 | 702/832/750 | 1/1 | 2/1 |
| Held out | 512 / 4 | 2/2/0 | 1/3/4 | 702/968/1358 | 2/0 | 2/0 |

The caps match across arms. Actual use varies with candidates and fit.
The largest budget clips nothing here and reproduces the earlier path
result of four recoveries, one loss and 500 extra bytes against title.
At the default budget the [held-out tasks](fixtures/selection.json)
illustrate why net change alone can mislead.

- In **b** only the title finds an old path. In **c** the known rename
  alias recovers a reference the title misses.
- In **d** three records share a file. Agreement keeps the 136-byte
  expiry record ahead of two 128-byte records that fill the path budget.
- In **a** and **f** the 96-byte cache match leaves too little room for
  the relevant 176-byte queue record. This costs a path hit in **a** and
  a title hit in **f**.
- In **e** a withdrawn source still matches both ways. It is absent from
  eligibility and consumes no budget. **g** has a known empty audience.

## Rules and accounting

[Rules](rules.py) and budgets were fixed in `2664de3` before the new
[labels](fixtures/selection_labels.json) and examples. The original cases
were already public. Both samples use the v1 synthetic keyword baseline.

1. Replay [v1](../brief_rules.py) on the same frozen inventory. Use captured
   title hits when supplied under the v1 captured mode. Otherwise use
   whole-word keywords. The path arm matches declared writes against
   literal filenames and falls back to the title match when either side
   has no paths. Agreement can therefore include a fallback.
2. Apply the same exact task allowlist before ranking. Form the hybrid
   from the union of allowed hits. Count a reference version ID once per
   task and arm. Rank hybrid hits present in both sets first. Within a
   tier and in each single arm, order by increasing rendered size, then
   case-sensitive ID. Skip a whole reference if it cannot fit and keep
   scanning. Reset both limits for every task and arm. Zero is a valid cap.
3. Score against the separate labels. For each task count relevant IDs
   gained and lost in each comparison, missed relevant IDs and selected
   irrelevant IDs. Sum rendered UTF-8 line sizes including newlines.
   `blocked` counts distinct denied matches, `over_budget` counts eligible
   matches omitted by either cap and `scope_violations` checks final
   selections. Reports contain totals and fixed case groups only.

## Use alongside the existing audit

Follow the [snapshot and label workflow](../selection.md#replay-a-local-snapshot).
Keep one complete, authorized project, revision, time and audience partition
per run. The trusted launcher must verify audit access before collection
and resolve current per-task `eligible` IDs, including source visibility,
approval, expiry and revocation. A withdrawn source may remain in the
inventory only if the auditor can still see it. Rebuild stale snapshots.
Freeze the inventory, line sizes and unclipped title hits before independent
labeling. Keep inputs and reports private outside the checkout. Small groups
can identify tasks.

```sh
python3 -m metrics.memory.hybrid --authorized --snapshot "$sample/selection.json" --labels "$sample/selection_labels.json" --bytes 256 --items 2
```

- The flag confirms the caller's check. Without authorization custom input
  is refused before reading. Malformed or contradictory inputs, including
  invalid allowlists, exit 2 without a report. Fall back to no selection.
- Use `null` for unresolved eligibility. That task gets no selection.
  Missing task inputs, missing label rows, null relevance or an unknown
  size among eligible hits exclude the task from all scores. An unknown
  size cannot safely be ranked or budgeted. Empty lists are observations.
  `missing` counts reasons, `unscored` counts tasks and `overall` is null
  when none can be scored.
- This read-only replay cannot authenticate files, detect a stale grant,
  prove completeness or estimate prompt overhead. Sizes and judgments
  are simulated. It neither changes dispatch nor establishes delivery,
  reading, citation, worker outcomes or production costs.
