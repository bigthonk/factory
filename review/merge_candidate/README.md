# Check a reviewed repair in a local merge candidate

Run after [held verification](../README.md#finish-a-held-change) and the
[whole-patch check](../repair_scope/README.md), before the operator decides.
Keep any earlier escalation in force. This read-only report cannot grant
approval, clear findings, restart review, run commands or create a merge.

## Inputs

1. Independently pin full lowercase commit IDs in a trusted local repository.
   Use the same held revision, repaired head and independent review reference
   as the whole-patch check. Both tips must be direct, single-parent children
   of the held revision and have identical trees. Obtain an **existing local
   candidate commit** with exactly the current base first and the repaired
   head second. A bare tree cannot establish parentage.
2. Revisit the [base comparison](../base_drift/README.md) with the original
   reviewed base, **repaired** head as the proposal, and current base. The
   original base can differ from the held head. Supply its location rows in
   the local plan below. Use one-based inclusive lines on the indicated side.
   Prefer the complete post-repair range on `proposed`. For `reviewed_base`
   the mapper must find a unique counterpart. Repeat an ID for multiple
   locations. Include related tests and every edit that supports the repair.
3. Supply stable check IDs from trusted policy. Map each upheld ID from
   `required_verification.repair` to its targeted checks, and include all
   ordinary candidate checks. Each list must be nonempty with distinct names
   of 1–100 ASCII letters, digits, periods, underscores or hyphens. Keep the
   mapping to actual commands outside the report. The checker requires the
   same finding IDs in both inventories. It cannot detect an omitted finding
   or check if the operator leaves it out of the inputs entirely.

Save this synthetic example as `plan.json`.

```json
{
  "locations": [
    {"id":"lost","side":"proposed","path":"journal.py","start":2,"end":2}
  ],
  "repair_checks": {"lost":["journal-zero","journal-one"]},
  "candidate_checks": ["integration"]
}
```

From the Factory root on POSIX with Python 3.9+ and Git 2.39+, run

```sh
python3 -m review.merge_candidate.check --repo "$repo" \
  --held "$held" --reviewed "$reviewed" --repaired "$repaired" \
  --reviewed-base "$original" --current-base "$latest" --candidate "$candidate" \
  --path journal.py --path archive.py plan.json
```

Use only authorized literal paths, including possible move destinations.
All locations share this search area. Run separate reports for different
access boundaries. Omit a missing pin to record unavailable evidence.
Never invent a review reference from the author's head.

## Hand off the result

- Check `bindings` for parent and tree comparisons from commit headers.
  False means mismatch, null means unavailable. Even matching headers need
  readable snapshots. See `unavailable` for missing pins, missing objects or
  unsupported snapshots. A mismatch or gap blocks all location conclusions.
  A null comparison differs from an observed empty list.
- Inspect each entry in `locations`. Follow `base_comparison.required_review`
  for the recomputed base comparison and `required_review` for the candidate.
  A directly supplied proposed range can survive even if repeated neighbours
  prevent mapping it back to the original base. The base review still stands.
  Competing base locations can block a match.
  `preserved` means unique exact text and matching file mode within the search
  area. Check `moved` and `adjacent_changed` for context changes.
  `altered` indicates a bounded replacement, deletion in scope or mode change.
  `unlocatable` indicates insufficient evidence, such as repeated text,
  competing locations after base movement or an anchor that does not cover a
  complete reviewed edit. Inspect the reason and reconstruct before relying
  on the location. No status establishes that the behavior is correct.
- Review `uncovered_edits` separately. The checker compares held and reviewed
  files by path with LF-based line matching. Each nonempty changed range
  needs a single located anchor covering it. Here `after` uses zero-based,
  end-exclusive indices. Pure deletions have an empty range. Mode-only and
  empty-file changes have no text range. These changes require manual
  inspection, as do the deletion sides of renames. Inspect `differs_from_both`
  for files whose content or mode differs from each parent, even when a
  repair line survived. This can include legitimate combined edits.
- Obtain fresh evidence for every ID in `renew` against the candidate commit
  and `candidate_tree`, including independent scope and regression inspection.
  The candidate is a separate test target even if every location survived.
  Keep this evidence separate from the held-head events. If a pin changes,
  repeat the comparison. General revision binding (#128) remains separate.
  `approval` is always false. Exit 0 means a report was produced, including
  incomplete results. Exit 2 means invalid input. Neither authorizes landing.

## Limits and verification

Use small, complete local histories with trusted configuration and object
stores. The tool uses the existing restricted Git reader on the system
default path. No network, checkout, ref change or patch application is
needed. Only listed regular UTF-8 files without NULs are supported. Shallow
or partial histories, symlinks and gitlinks require independent review.
Keep inputs and reports within source access controls. Paths, ranges, IDs
and pins are visible. No file contents or Git diagnostics are included.

The operator must authenticate pins, history, access and the review. This
checks supplied locations within the authorized set. It cannot audit the
entire candidate, prove ancestry beyond the parent checks, infer intent or
reconstruct a merge algorithm. A move with edits can look like deletion,
and a surviving copy can look like a move. Inspect the full diff separately.

Run offline from the repository root. Tests use isolated temporary homes,
synthetic commits and no accounts.

```sh
python3 -m unittest discover -s examples/replay
python3 -m unittest discover -s review/merge_candidate -v
```

On Python 3.12.3 and Git 2.43.0 the example run passed 4 replay tests and
12 candidate tests. The unrelated base edit and unique move preserved the
targeted line. Silent loss and a changed resolution were altered. A competing
copy was unlocatable. Every candidate report withheld approval.
