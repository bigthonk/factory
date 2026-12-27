# Carry findings into the next repair

From the repository root, run offline with Python 3.9+ and the standard library.

```sh
python3 -m review.finding_history.ledger --brief
python3 -m review.finding_history.ledger
python3 -m review.finding_history.ledger review/events.jsonl --brief
python3 -m unittest discover -s review/finding_history
python3 -m unittest discover -s examples/replay
```

In the [fictional export](events.jsonl), both defects affect `table.py`.
Round two omits the crash and confirms only the column fix. Round three
calls the crash `zero`. Round four confirms its repair on revision `c`.
Round five reproduces it on `d` before the review verdict arrives.
The short list for the next repair is

```json
{
  "issues": {
    "table": {
      "revision": "d",
      "unresolved": [
        {
          "id": "empty",
          "severity": "blocker",
          "report": "r5"
        }
      ],
      "last_review_complete": false
    }
  }
}
```

## Use with the review router

1. Take an authorized, de-identified [router](../README.md) JSON Lines export.
   Include the start, revisions and reviews in order, with repairs recorded
   on `revised` events. Keep one access boundary and ID namespace per run.
   Use opaque issue, revision, event and finding IDs of 1–80 ASCII letters,
   digits, underscores or hyphens. Export only material the recipient may see.
2. Run the first command with your export path after `--brief`. The ledger
   resolves aliases and checks evidence **before** applying events to the
   existing router's `Change` tracker. It projects the router's `unresolved()`
   list of open, in-scope blockers and should-fixes, blockers first.
   Include that list and the head revision in the next repair brief.
   Keep this summary separate from the event stream. Running the raw
   export directly through the router bypasses these additional checks.
3. Omit `--brief` to audit a closure. Follow the finding's history by
   `event` and `reported_as` within the source export. For example,
   `empty` closed at `r4` under `zero` using the reproduction in `r3`.
   `closed` records the actual transition even after the item reopens.
   Keep both reports under the source access controls. Neither contains
   names, claims, commands, observations or reasons. IDs are visible.

## Local export fields

The [review yield](../../metrics/review_yield/README.md) conventions apply.
Identical redeliveries count once. Minutes are nondecreasing with file order
breaking ties. Use a new event ID for each new observation.

| Where | Meaning |
| --- | --- |
| Review | Supply `findings` and a `verdict` of `clean` or `changes-requested`. An omitted list has unknown count. An empty list has count zero. A missing or null verdict is unknown. Partial reviews still count and can raise findings, but cannot confirm fixes. |
| Finding | Use `same_as` to link a new ID to an earlier report in the same issue. Either ID works thereafter. Set `reproducible` true with `evidence.command` and `evidence.observed` for a confirmed reproduction. False means reproduction failed. Missing or null means unknown. |
| Revision | Optional `"claimed":[{"id":"zero"}]` records a repair attempt only. |
| Review `fixed` entry or adjudication decision of `fixed` | Alongside the ID and evidence, give `retest_of` (the report event ID) and `passed` (true, false or unknown as above). Record an observed regression as a new finding with the same ID and fresh evidence. |

The first independent confirmation at the current rating pins the command.
Retest the latest independent confirmation of that command in revision
order, with file order breaking ties. A weaker report, a different test,
an author's report or an unconfirmed repeat cannot replace that evidence.
A negative reproduction of a known defect stays in history without changing
its status. A new allegation stays open even without proof. A stronger
rating or a report that reopens a finding needs its own confirmation.
An adjudicator's `uphold` keeps the existing retest target.

`linked` requires a
confirmed reproduction, the same canonical finding, the exact source event
and the same command. `supported` also requires an explicit pass, changed
observation, complete assessment, open finding and an independent check at a
head newer than the last report. Only the router can apply that fix. After
five reviews it requires independent adjudication. Explicit dismissals and
upholds follow the router's decision rules. General checks never close a
finding. In the unextended router sample, `wide-names` stays open because
the explicit reproduction, retest link, outcome and review verdict are missing.

`last_review_complete` is null when the last review is absent or for another
revision. A complete review can still miss a defect. An empty list grants
no approval. The tool trusts supplied identities, links and results. It
cannot prove command equivalence or infer aliases from wording or paths.
It never executes evidence, reads other repositories or contacts a service.
Malformed input, conflicting IDs and ambiguous aliases exit 2 without a
partial report. An incomplete review must still be a valid JSON record.

## Compare findings across revisions

From the repository root, replay the [synthetic history](fixtures/recurrence.jsonl)
and then try the older export without requirement citations.

```sh
python3 -m review.finding_history.recurrence
python3 -m review.finding_history.recurrence review/finding_history/events.jsonl
python3 -m unittest discover -s review/finding_history -p test_recurrence.py
```

The first report counts four distinct findings. Three mentions of `empty`
in `r1`–`r3`, including alias `zero`, concern the same `rows` requirement.
The independent retest at `r4` links to the reproduction at `r1`. The
failure at `r5` on a later revision counts as **one reopening**.
`wide` was never resolved, `heading` was merely repeated and `columns`
is a single report for `cols` despite exactly matching the first claim.
The older export returns null counts and the uncited records in `unlinked`.

1. For your own analysis, copy the authorized JSON Lines history used as
   input to `review.finding_history.ledger`. See the
   [annotated example](fixtures/recurrence.jsonl). Use one PR per issue
   and one access boundary per file. Keep all review rounds,
   revisions, aliases and decisions. In this local copy, add a stable
   `"requirement":"rows"` to each finding, fix and adjudication decision.
   Use one exact opaque label per obligation with 1–80 ASCII letters,
   digits, underscores or hyphens.
   Keep the label stable across revisions only if the obligation is unchanged.
   For a test citation, map the qualified case to its requirement upstream.
   The [citation check](../composition/README.md) can check the run itself.
   A test name, similar prose or a passing check cannot supply this mapping.
2. Run the module with the copy's path. Find an original observation by
   `issue`, `history[].event` and `reported_as`. Follow `retest_of` and
   `reopenings` to compare evidence. Revisions follow the ledger's order.
   Exact redeliveries count once. No command in the evidence is executed.
3. Read counts per issue, one per canonical finding and cited requirement,
   across all ratings. These describe the supplied history only. They never
   change a verdict, current hold, dispatch or approval.

| Category | Meaning |
| --- | --- |
| `reopened` | After a verified closure, the ledger reopens the finding on a later revision through an independent reproduction or an applied, evidence-backed uphold. Multiple cycles retain each link and count once, even after a further fix. |
| `resolved` | Verified closure observed without a confirmed reopening. A later quote alone cannot establish a regression. |
| `never_resolved` | Independent reproductions on at least two revisions with no observed closure or ambiguous repair. This cannot establish what happened outside the export. |
| `repeated` | Multiple reports without a verified closure or independent reproductions spanning revisions. |
| `single` | One report without a verified closure. |
| `uncertain` | Conflicting citations, unsupported decisions, an unverified repair claim, a same-revision contradiction or insufficient observations prevent classification. Inspect `uncertain_events` and `claims`. |

Only a linked fix the ledger actually closed or an applied independent
dismissal with evidence can establish closure. `ledger_closed`,
`ledger_reopened` and `ledger_status` report the ID-only ledger results.
A nit or out-of-scope report cannot reopen a fix. A severity increase
that reopens the ledger without a reproduction is uncertain here.
An unchanged quote with no evidence and no reproduction result stays
in history with `reproducible: null`. It leaves a verified fix `resolved`
and does not by itself set `missing_data`. Missing or inconsistent
citations on that ID withhold classification for all its cited pairs.
Unmatched records appear
in `unlinked` outside counts. A failed reproduction (`false`) stays in
history without adding a report. A failed retest differs from a null
outcome. Neither closes a finding.

Check `missing_data`, `incomplete_reviews` and `head_review_complete`
before interpreting a zero. Counts are null without any observed list or
when all observations lack citations. An explicit empty list can give zero.
Partial counts describe only known pairs. Missing mandatory ledger IDs,
invalid input, unreadable files or any nested `authorized` or
`authenticated` flag other than true cause exit 2 without a report.
Exit 0 means a report was produced. Authenticate the export and check
coverage upstream. The tool cannot detect omitted events, identity reuse
or invented evidence. Keep the output within the source permissions
because IDs, relationships and outcomes remain visible.

## Export a held review

At the five-review limit, use the original JSON Lines history from step 1
above. The brief alone lacks the actors, check events and evidence. The
exporter reuses the ledger's validated events, including canonical IDs,
filtered negative repeats and supported fixes. It calls the existing
[held router](../README.md#finish-a-held-change) in memory. No service,
approval, command execution or additional review is involved.

1. From the same authorized source, supply a separate JSON record like
   [the metadata sample](fixtures/pr118_metadata.json). Pin one issue,
   its latest head and each revision and author in order. For each review
   in order, confirm its event ID, one-based round, reviewer, revision
   and boolean `verdict_complete`. Use the same opaque actor labels in
   both files. Include partial reviews and failed checks. Exact
   redeliveries count once.
2. For a real review, work locally in a private directory outside the
   repository. De-identify IDs and actors consistently before use. Set
   `"access_boundary":{"source":"local","target":"local","redacted":true}`.
   This replaces actors, claims, paths, reasons, commands and observations
   with per-export labels, preserving identity and equality checks. IDs,
   minutes, relationships and outcomes remain visible. Keep all files and
   output inside the original access boundary. Only public synthetic
   fixtures may use the sample's unmasked boundary. The tool checks
   declarations but cannot authenticate sources, detect mislabeled data,
   recover omissions or verify the actual diff.
3. Run `python3 -m review.finding_history.export HISTORY METADATA`.
   The first JSON line lists held facts, missing or conflicting fields and
   next inputs before routing. On a repaired revision, `held` still describes
   round five before disposition, while `head` names the repair. Obtain any
   missing fifth verdict and explicit findings list from the original
   review record. Only a ledger verdict with a list and matching
   completion pin maps to the router's `complete`.
   An empty list records zero findings. A missing verdict leaves fixes
   unconfirmed. Never infer one from a PR, checks or the pin alone.
4. If routed, the second line gives the recommendation and current open
   IDs. To save the exact input for `python3 review/route.py --held HEAD FILE`,
   add `--output FILE` with a new local filename. Redacted commands and paths
   are comparison labels only. Consult the authorized originals for repairs.
   Exit 0 reports a recommendation, 1 holds for gaps or escalation, and 2
   means invalid or inaccessible inputs or output. Check the exit status
   even if the initial facts were printed. A later router or output error
   can leave only that line. On exit 2, ignore the attempted export and
   leave any pre-existing file untouched.
5. Add actual subsequent events with `--follow-up FILE`. Supply one
   independent disposition tied to the fifth event and held revision,
   with a reason and evidence per open blocking ID. Include paths and
   command per upheld repair. Use canonical IDs throughout the repair
   and verification. Update the revision pins and head after a repair.
   The router checks the repair, verification and head checks. Missing
   checks and failed checks remain distinct. A negative scope check is
   present, so it escalates without appearing in the missing inputs.

### Replay the journal hold

[PR #118](https://github.com/bigthonk/factory/pull/118) describes B1,
a final journal write that can report success with zero updated rows,
and S1–S4. The fixtures simulate those failures. All events, identities,
evidence, verdicts and follow-ups are fictional. The earlier rounds are
abbreviated. The public description cannot establish an authenticated
fifth verdict or supply an independent disposition.

From the repository root, try the missing verdict first, then the
separate complete simulation. Each follow-up file includes the preceding
follow-up events.

```sh
(
  set -eu
  d=review/finding_history/fixtures
  case_dir="$(mktemp -d)"
  export HOME="$case_dir"
  cleanup() {
    for file in "$case_dir/partial.jsonl" "$case_dir/held.jsonl"; do
      if test -f "$file"; then unlink "$file"; fi
    done
    rmdir "$case_dir"
  }
  trap cleanup EXIT
  sed '$s/,"verdict":"changes-requested"//' "$d/pr118_journal.jsonl" > "$case_dir/partial.jsonl"
  status=0
  python3 -m review.finding_history.export "$case_dir/partial.jsonl" "$d/pr118_metadata.json" || status=$?
  test "$status" = 1
  python3 -m review.finding_history.export "$d/pr118_journal.jsonl" "$d/pr118_metadata.json" --output "$case_dir/held.jsonl"
  python3 review/route.py --held rev-5 "$case_dir/held.jsonl"
  python3 -m review.finding_history.export "$d/pr118_journal.jsonl" "$d/pr118_metadata.json" --follow-up "$d/pr118_disposition.jsonl"
  python3 -m review.finding_history.export "$d/pr118_journal.jsonl" "$d/pr118_repair_metadata.json" --follow-up "$d/pr118_repair.jsonl"
  python3 -m review.finding_history.export "$d/pr118_journal.jsonl" "$d/pr118_repair_metadata.json" --follow-up "$d/pr118_verified.jsonl"
)
```

| Simulation | Result | Still needed |
| --- | --- | --- |
| Missing fifth verdict | Stops before routing, six open IDs including the unconfirmed `raw-json-strict` fix | `r5.verdict` and consistent `reviewers[4].verdict_complete` |
| Complete fifth review | `adjudicate`, B1 and S1–S4 open, N1 a nit | Independent decisions on those five IDs for `r5` at `rev-5` |
| Synthetic disposition | `repair`, four upheld and S4 dismissed | One scoped revision tied to `adj-1` |
| Repaired head | `verify`, four still open | Independent scope, regression list, targeted results and `rev-6` checks |
| Verified and passing | `operator decision`, zero open | Separate operator policy |

All five cases have zero review rounds remaining.
