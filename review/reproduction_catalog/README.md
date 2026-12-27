# Plan a local reproduction

Use the [finding history](../finding_history/README.md) before independent
adjudication. The catalog covers one public synthetic case from the journal
example for #118. In review `r5`, the final write reports success even
though the pending attempt disappeared. The planner produces data only.

## Try the journal example

Run from the repository root with Python 3.9+ and its SQLite module.
No accounts or network are needed.

```sh
python3 -m review.finding_history.ledger review/finding_history/fixtures/pr118_journal.jsonl |
  python3 -m review.reproduction_catalog.plan pr118-journal b1-final-write rev-5
```

The three arguments are the issue, canonical finding ID and reviewed
revision, in that order. Pin these independently. The complete ledger on
standard input must show one open target, its matching independent report
with reproduction evidence and a completed changes-requested review on
that head. The brief shows the head and report ID but omits the rounds
and finding history needed to check the reviewed revision and evidence.
A new head needs a new catalog entry and matching evidence.

Exit 0 returns this JSON, reformatted for readability.

```json
{
  "issue": "pr118-journal",
  "finding": "b1-final-write",
  "revision": "rev-5",
  "report": "r5",
  "status": "open",
  "reproduced": null,
  "plan": {
    "test_id": "review.reproduction_catalog.test_journal.Persistence.test_deleted_attempt",
    "fixture": {"id": "deleted-attempt-v1", "attempt": 1, "delete_before_finish": true}
  }
}
```

Exit 1 returns a fixed refusal for missing evidence,
unknown or ambiguous mappings, stale revisions, invalid arguments or
unreadable input.

```json
{
  "plan": null,
  "reason": "need one approved mapping and matching open report with evidence",
  "reproduced": null
}
```

Keep the hold. For example, replace `rev-5` with `rev-6`
or the finding ID with the single quoted string `'journal-test --deleted-attempt'`.
Neither selects a test. Never substitute reviewer text into a shell.

## Check the observation

After separate authorization, use a trusted checkout and the fixed
`unittest` cases below. Match the returned ID and fixture against the
maintained pair in [plan.py](plan.py). Do not interpolate output into
commands, use it to import code or pass it as fixture overrides.

```sh
python3 -m unittest review.reproduction_catalog.test_journal.Persistence.test_deleted_attempt
python3 -m unittest review.reproduction_catalog.test_journal.Persistence.test_guard_refuses_missing_row
python3 -m unittest review.reproduction_catalog.test_journal.Persistence.test_ordinary_save
python3 -m unittest discover -s review/reproduction_catalog -v
python3 -m unittest discover -s examples/replay
```

Each test uses one row in a fresh temporary SQLite database, commits the
write and reopens the database to inspect persistence. These are simulations
of the failure condition, with assertions on the observed behavior.

| Passing case | Acknowledged | Rows updated | Completed attempts after reopen | Meaning |
| --- | --- | --- | --- | --- |
| Deleted attempt | Yes | 0 | 0 | Defect reproduced in the model |
| Same deletion with a row-count guard | No | 0 | 0 | Negative observation in the guarded model |
| Ordinary save without deletion | Yes | 1 | 1 | Unrelated green check |

A missing run or runner error leaves the outcome unknown. Record the
observed facts separately for the [held review](../README.md#finish-a-held-change).
No plan or passing test resolves a finding, grants approval or starts another
review round. These checks establish nothing about the real #118 checkout.

## Boundary and maintenance

Use one authorized, synthetic, single-issue ledger in its original access
boundary. Keep the output there too. Give the JSON Lines history to the
ledger tool. It drops commands, claims and observations. The planner reads
one ledger object as UTF-8 JSON up to 128 KiB with unique keys and refuses
explicit authorization or authentication denials in that object.
It checks the pinned review directly even if a later review is incomplete.
The planner checks the selected records, ignores unrelated
test outcomes and emits only catalog values and fixed diagnostics. It cannot
authenticate a ledger, detect omissions or verify a checkout.

Maintainers approve mappings through source review of `CATALOG`, `FIXTURES`
and the corresponding local tests. Keep one mapping per issue, finding and
revision. Add a registered test and bounded typed fixture together. The
current fixture permits only a single deleted attempt numbered 1. Other
scenarios need their own validation and controls here. No runtime catalog,
fixture paths, command arguments or shared schema changes are supported.
