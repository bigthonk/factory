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

## Reconcile a referral after round five

Keep the original case inputs, candidate and reserved decision ID from
`check`. Run `reconcile` once per case with a current trusted head pin,
fresh eligibility, policy and the actual [held review
events](../README.md#finish-a-held-change) after the referral. A candidate
recommendation alone cannot prove that someone decided the case. This
command repeats the referral check from its inputs in memory.

From the repository root, replay the synthetic [clearance](fixtures/clear.jsonl)
with the same five reviews and receipts as above.

```sh
(set -eu
export HOME="$(mktemp -d)" PYTHONNOUSERSITE=1 PYTHONDONTWRITEBYTECODE=1
export TMPDIR="$HOME"
trap 'if test -f "$HOME/receipt.json"; then unlink "$HOME/receipt.json"; fi; rmdir "$HOME"' EXIT
d=review/held_case_check/fixtures
python3 -m review.test_receipts.receipt "$d/inventory.json" "$d/report.json" > "$HOME/receipt.json"
python3 -m review.held_case_check.reconcile "$d/history.jsonl" "$d/metadata.json" "$d/inventory.json" "$HOME/receipt.json" --candidate arbiter --decision-id decision --eligible arbiter --policy review/disposition_state/policy.json --follow-up "$d/clear.jsonl"
)
```

Omit `--follow-up` to see the original hold. The additional input is one
ordered JSON Lines file with zero or one adjudication and optional check
events. Use the existing event fields and IDs in the same namespace as
the case. Minutes cannot go backwards. File order breaks ties. Include
the original decision rows with reason and command/observation evidence.
For a fix include the [ledger retest fields](../finding_history/README.md#local-export-fields).
A new revision or review invalidates this comparison. Use the separate
held workflow for repairs, verification, checks and any landing decision.

The example returns `cleared`. Look up `findings.empty.reports` to trace
`empty` from `r1` to `zero` in `r5`. Its `source` points to the row named
`zero` in event `decision`. The separate `width` dismissal traces back to
`r1`. These event and row IDs locate the exact reason and evidence without
copying the text. A source on a pending row only identifies submitted
material. Only the existing held handoff can validate the whole disposition.

* Exit 0 means the finding hold was cleared on this revision. Even with
  zero outstanding findings, clearance requires an explicit `clear` with
  an empty decisions list. It grants no approval and says nothing about
  whether the head checks passed.
* Exit 1 keeps the case held. Read `status` and `reason` for the first gap
  in export pins, review and test evidence, authority or disposition.
  `missing` includes no available adjudication. `stale` identifies changed
  pins or outdated evidence. `refused` means a prerequisite or binding
  failed. `partial` identifies missing rows or proof by canonical ID.
  These leave all known IDs pending. An accepted `reject` gives `rejected`
  and an accepted repair plan gives `repair`. In both cases the individual
  actions are visible and upheld findings remain outstanding.
* Exit 2 gives no report for unreadable, malformed, conflicting or
  inaccessible inputs. Blank reasons, commands and observations are
  malformed. Absent or null values in those fields identify missing
  evidence. The checker validates event IDs, delivery order within each
  file and recursive access restrictions even on incomplete referrals.
  Keep IDs and results inside that boundary. On incomplete exports the list of known
  findings may itself be incomplete.

The tests replay alternative snapshots of the case. Never combine partial
decisions into one clearance. Identical deliveries count once, conflicting
uses of an event ID are invalid and multiple dispositions are refused.
For a disputed advisory item the first gap is `disputed_rating`. The held
format only accepts decisions on open blockers and should-fixes. Recheck
the underlying rating with the responsible reviewer.

Use one authenticated PR history per run. The policy binds the start event,
issue, head, fifth review, disposition and adjudicator. If a follow-up also
carries a local `case` field it must match the start event ID. With no policy,
only an independently confirmed eligible human qualifies. As in `check`,
supply canonical identities upstream when there is no owner map. The tool
cannot detect relabelled records, omitted changes or reuse across separate
exports with colliding IDs. It stores no history, casts no votes, updates
no routing state and performs no live actions.
