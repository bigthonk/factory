# Check a candidate for a held case

Run this after the fifth review, **before** the first disposition. It reads
one case and prints a recommendation. No command from evidence runs. It
cannot submit a review, resolve findings, change policy or merge.

## Replay offline

From the repository root with Python 3.9+ and no accounts, run

```sh
(set -eu
export HOME="$(mktemp -d)" PYTHONNOUSERSITE=1 PYTHONDONTWRITEBYTECODE=1
export TMPDIR="$HOME"
trap 'if test -f "$HOME/receipt.json"; then unlink "$HOME/receipt.json"; fi; rmdir "$HOME"' EXIT
d=review/held_case_check/fixtures
python3 -m review.test_receipts.receipt "$d/inventory.json" "$d/report.json" > "$HOME/receipt.json"
python3 -m review.held_case_check.check "$d/history.jsonl" "$d/metadata.json" "$d/inventory.json" "$HOME/receipt.json" --candidate arbiter --decision-id decision --eligible arbiter --policy review/disposition_state/policy.json
)
python3 -m unittest discover -s review/held_case_check
python3 -m unittest discover -s examples/replay
```

This variation of the [grid case](../disposition_state/events.jsonl)
uses a synthetic proposed decision and the same routine policy. The result
is `independent_agent` with `empty` and `width` still outstanding. The
acknowledged nit `zero` aliases the earlier blocker `empty`. The last
review omits `width` and the author only claimed a fix. Both cited tests
passed. The ordinary head check and the independent disposition are still
missing, with zero review rounds left.

## Use with an existing export

1. Supply the same ordered JSON Lines history and separately trusted
   metadata as [the ledger exporter](../finding_history/README.md#export-a-held-review).
   Keep one issue and PR, the start event, all revisions and actors, five
   explicit verdicts and finding lists, aliases, fixes and checks. Pin the
   exact head in metadata. Use the exporter's **source** inputs because
   its router file alone omits citations and rating annotations. The check
   prepares that export in memory, keeps the exporter's accepted fixes and
   canonical IDs and joins annotations by event and canonical finding.
2. Include the [final-round fields](../composition/README.md) on the
   original records. Supply a trusted inventory for the same revision, run
   and platform, followed by zero or more [receipts](../test_receipts/README.md).
   In this example rollback is a required test named `grid:layout` /
   `rollback`. List every required test upstream. The checker cannot
   discover an omitted requirement or prove that a test performs a rollback.
3. Independently supply one proposed `--candidate` and an unused
   `--decision-id` reserved for that proposal. Repeat `--eligible` for
   each trusted actor allowed to confirm fixes or decide the case. Repeat
   `--human` for confirmed people. Without a policy only an eligible,
   independent, confirmed person can qualify. Use the original actor labels
   even for local redaction.
4. For automation supply one separately trusted [scoped policy](../disposition_state/README.md#route-an-explicitly-eligible-agent).
   Its disposition and adjudicator must match the proposal. The checker
   passes only those bindings and the actual issue and head to the policy
   check. It never inserts a decision. An agent needs verified routine
   authority, explicit permission, eligibility and distinct ownership
   across roles on every revision. Recheck the policy, identities, scope
   and evidence when anything changes. The caller must authenticate and
   verify all inputs, including owner aliases, freshness and completeness.
5. Follow the [held workflow](../README.md#finish-a-held-change) with the
   real independent decision and rerun the disposition check on the actual
   evidence. An existing adjudication, verification or landing is outside
   this pre-decision check. Check results remain separate from who can
   adjudicate. Even an advisory-only case needs a disposition.

## Read the result

* Exit 0 identifies an eligible candidate's class. `outstanding_ids`
  includes unresolved ledger and disposition IDs plus disputed or held
  findings. See `findings` for source events and acknowledged follow-ups.
  Use `disposition.unresolved` for the router's blocking IDs. A dispute
  about a nit can need attention without becoming a router blocker.
* Exit 1 keeps the hold. A refused agent under human-only policy shows
  `independent_human` as the required class without identifying an eligible
  person. Missing trust differs from a failed verification. An unchecked
  candidate and null class mean the case needs investigation. On export
  gaps only the ledger snapshot is available and IDs may be incomplete.
  Check `export_problems` for pins and missing fields. In `evidence.cases`
  compare the qualified ID, citations and observations. No current receipt
  gives an empty observation list, a missing result gives `absent` and an
  observed failure gives `failed`. Each prevents a recommendation.
* Exit 2 gives no report for invalid, unreadable or inaccessible data.
  Keep **all** inputs and results in one access boundary. Only public
  synthetic fixtures may use the example boundary. For private local
  use follow the exporter's redaction instructions. Nested denials or
  conflicting boundaries reject the entire input. The report still reveals
  IDs, test names, relationships and outcomes. Keep them de-identified.
