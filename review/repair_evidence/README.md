# Derive scope for a held repair

Use this local wrapper at step 4 of [Finish a held change](../README.md#finish-a-held-change).
The [Git verifier](../repair_scope/README.md) can veto a supplied scope
statement. This wrapper accepts a history **without** that statement. It
derives it from the verifier's whole-tree inspection and an independent
review record, then replays the history through the unchanged held router.
Invoke the wrapper directly for this step. Running the raw router alone
still trusts a caller's scope claim.

## Run from the Factory root

Use Python 3.9+, POSIX and Git 2.39+ on the system default search path.

1. Pin the held and proposed commits independently of the history. Use full
   lowercase commit IDs throughout. Export one ordered router JSON Lines
   history through the repair, including its adjudicated plan and changes.
   Keep the original results, regressions and ordinary checks. In the
   synthetic journal example replace revisions `a` and `b` and base `a`
   with the corresponding IDs. Omit `scope_only` from the verification.
   Keep any dissent on hold. Never remove an actual negative review to
   obtain a favorable recommendation.
2. Obtain a separate JSON record from the independent verifier. For the
   journal case, replace the three placeholders below with full commit IDs.
   The verifier must inspect the **entire** patch against the held base and
   pin the commit containing exactly the reviewed edits. This may be the
   proposal itself after full review. Both tips must have the held commit
   as their only parent. The operator must authenticate the record, actor,
   history and pins. An author's copy of the proposal ID cannot establish
   independent review.

```json
{
  "issue": "journal",
  "held": "<held commit>",
  "repaired": "<proposed commit>",
  "reviewed": "<independently reviewed commit>",
  "decision": "d",
  "repair": "edit",
  "verification": "v",
  "reviewer": "checker",
  "changes": [{"id": "lost", "paths": ["journal.py"]}]
}
```

3. Set `repo` to the trusted local repository root, `held` and `repaired`
   to your pins, and `history` and `review` to the two export paths.
   Omit `--review "$review"` when the independent record is unavailable.

```sh
python3 -m review.repair_evidence.recommend --repo "$repo" \
  --held "$held" --repaired "$repaired" --review "$review" "$history"
```

The record links the disposition, repair and verification by event ID.
Use one immutable ID per event and one canonical ID per finding. The
reviewed paths must match the plan for each upheld finding. The reviewer
must match the verifier and have authored no revision, including the repair.
The router trims and case-folds actor names. Use the
[finding history](../finding_history/README.md) separately to prepare the
history and [test receipts](../test_receipts/README.md) separately to
compare executions. This wrapper cannot infer a test pass, a clean regression
check, a verdict or a disposition from a matching patch.

## Read the recommendation

| Field | Meaning |
| --- | --- |
| `diff_scope` | Actual Git comparison against the plan, declared changes and reviewed snapshot |
| `review_binding` | The record's event, actor, revision and per-finding path links, including presence of a reviewed pin. Git validates the pin in `diff_scope`. |
| `scope_only` | Value derived in memory for a submitted verification |

Only two true observations establish scope. A known mismatch gives false.
Otherwise missing or inconclusive evidence gives null. Neither can clear a
hold. Missing verification can still yield `verify`, missing ordinary checks
can yield `check`, and a failed test can yield `escalate` even with true scope.
Use `reason` and `escalation_owner` for handoff. Exit 0 returns a next
step, 1 returns `escalate`, and 2 means an input or
access error with no report. Keep the hold on errors. No result approves,
merges, runs event commands or writes evidence. Zero review rounds remain.

Use small, authorized exports and a trusted full repository in one access
boundary. Keep the output there too, since finding IDs remain visible in
the reason and unresolved list.
Any nested `authorized` or `authenticated` flag other than true refuses input.
Duplicate JSON keys and caller `scope_only` or `coverage` fields are invalid.
The [verifier's limits](../repair_scope/README.md#limits) apply, including
regular UTF-8 text changes only. This checks committed snapshots. It cannot
detect a moved branch without fresh pins, fabricated evidence, hidden aliases,
or a reviewer who missed an unrelated edit in an allowed file. Rerun on
each new proposal.

## Reproduce offline

```sh
python3 -m unittest discover -s examples/replay
python3 -m unittest discover -s review
python3 -m unittest discover -s review/repair_scope
python3 -m unittest discover -s review/repair_evidence -v
```

The tests create real commits in disposable repositories with isolated homes.
The reviewed journal fix reaches `operator decision`. Adding an unrelated file
while keeping the same declared proof or letting the repair author verify
it leads to `escalate` with `lost` still open.
