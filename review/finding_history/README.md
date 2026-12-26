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
