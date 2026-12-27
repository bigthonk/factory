# Check the full repair before routing

Use this offline adapter at step 4 of [Finish a held change](../README.md#finish-a-held-change).
The path plan alone cannot detect an unrelated edit in an allowed file. The
adapter compares the complete repaired tree with the tree of a patch an
independent reviewer has actually examined. It then calls the existing
five-round router with the scope evidence applied in memory.

## Inputs

1. Keep the ordered, single-issue JSON Lines history from the held workflow.
   Use full lowercase Git commit IDs for the held and repaired revisions
   throughout, including the adjudication, repair base, verification and
   checks. Include the repair and its per-finding `changes`. Keep the
   independent verification, any regressions and ordinary check results.
2. Pin the held commit and proposed repair yourself. Separately obtain the
   commit ID of the **whole reviewed patch** against that exact held base
   from the independent reviewer. This may be a separate reference commit
   containing just the reviewed edits. Both tips must have the held commit
   as their only parent. Commit messages and authors may differ.
3. Use only trusted local repositories and inputs within the original access
   boundary. The reviewer may pin the proposed commit itself after reviewing
   *all* its changes. Copying the author's tip into `--reviewed` without that
   review would defeat this check. If evidence is missing, omit that flag.

Run from the Factory root on POSIX with Python 3.9+ and Git 2.39+.
The verifier and tests look for Git on Python's system default search path
(`os.defpath`, typically `/bin:/usr/bin`) to avoid inherited path overrides.
Set `repo` to the root of the local repository containing the objects,
`history` to the events file, and the three revision variables as above.

```sh
python3 -m review.repair_scope.verify --repo "$repo" \
  --held "$held" --repaired "$repaired" --reviewed "$reviewed" "$history"
```

## Read the result

- `changes` describes the held-to-repaired diff. Both ends of a rename count.
  `outside_plan`, `unreported` and `absent` identify extra or missing paths.
  The per-finding path lists must also match the adjudication exactly.
- `unreviewed` describes the difference **from reviewed to repaired**, including
  omitted edits. Each entry gives Git's kind (A, D, M, R or T), ordered paths,
  old and new modes, blob IDs and changed line ranges. Ranges are zero-based,
  end-exclusive Python text line indices. An empty range is an insertion or
  deletion boundary. A pure move or mode change has no text hunks. Git may
  show an edited move as a deletion and an addition. Exact tree equality
  determines patch coverage regardless of hunk alignment or rename heuristics.
- `evidence.scope_only` is a local check on the supplied repair. A confirmed
  mismatch gives `false`. With no known mismatch, unavailable or ambiguous
  evidence gives `null`. See both `mismatches` and `unknown` when they coexist.
  A missing comparison is `null`, an observed empty comparison is `[]`.
- The adapter sets a negative scope on mismatch or withdraws a positive scope
  if coverage is unknown. Either sends a submitted verification to `escalate`.
  A match leaves the independent statement untouched, even if missing or
  negative. Without a verification the router can still ask to `verify`.
  Follow the resulting `recommendation`. Use the router's `reason` and
  `escalation_owner` for handoff. No outcome approves or lands anything.
- Exit 0 means the Git scope comparison matched, even if another router
  requirement failed. Exit 1 means scope needs review. Exit 2 means an input
  error such as an invalid disposition or a stale repair pin. Stop for review
  on errors. Never run commands from event text or reports.

## Limits

There is no checkout, fetch, patch application or write to the repository.
Git reads objects with replacement refs, external diffs, text conversion and
transports disabled. Only full local histories and regular UTF-8 text changes
without NUL bytes are supported. Shallow and promisor repositories, missing
required objects, non-UTF-8 paths, symlinks, gitlinks and binary changes need
independent review. Dirty files, untracked files, file contents behind external
storage pointers and history before the held snapshot are outside the check.
Use small repairs in trusted repositories with trusted local configuration
and object stores. Comparisons run in memory. This is no sandbox or integrity
audit of the object database.

The operator must authenticate the pins, issue history, reviewer and check
results, and assess whether the reviewed edits really address each finding.
The tool checks net changes and path coverage. It cannot infer semantic intent.
Keep reports and evidence within the same access boundary as the source.
The report includes paths, object IDs and unresolved finding IDs, omitting
file contents, commands and observations.

## Reproduce the journal case

Run offline from the Factory root without accounts.

```sh
python3 -m unittest discover -s examples/replay
python3 -m unittest discover -s review
python3 -m unittest discover -s review/repair_scope -v
```

The tests use the published held history and disposable repositories in
isolated homes. The reviewed fix checks that a final journal write updated
one row. A second edit raises the retry limit in the same file. Trusting the
reported scope routes that repair to `operator decision`. The adapter finds
the extra hunk and routes to `escalate`, with `lost` still open. A matching
repair with passing independent verification reaches `operator decision`.
