# Check whether a held PR still needs adjudication

Run from the repository root with Python 3.9+ and the standard library.

```sh
python3 -m review.disposition_state.state review/disposition_state/events.jsonl --issue grid --head g1 --eligible arbiter
python3 -m review.disposition_state.state review/events.jsonl --issue late-blocker --head a2 --eligible reviewer-2
python3 -m unittest discover -s review/disposition_state
python3 -m unittest discover -s examples/replay
```

In the [synthetic held export](events.jsonl), round one reports `empty`
and round five adds `width`. The first six lines leave both unresolved.
The last line explicitly dismisses both on `g1`, so the first command
reports `cleared`. Change the pin to `g2` to see both reopen with
`decision` under `superseded`. In the existing router sample the independent
fix at `e17` clears `wide-names`. The author at `e24` cannot dismiss
`empty-input`, so the second command reports `unresolved`.

## Use alongside the review router

1. For a PR in the queue, obtain an authorized, de-identified
   [review JSON Lines export](../README.md) with the entire ordered history
   of authors, reviews and decisions. Use one PR per issue in a single
   access boundary. Select the issue with `--issue`. Never combine replacement
   PRs, different audiences or unrelated exports. PR text, search hits,
   check results and author repair claims cannot supply decisions.
2. Pin the exact latest revision separately with `--head`. Use full immutable
   IDs, never prefixes or moving branch names. Supply `--eligible` once per
   independently trusted actor allowed to resolve findings. Without that
   list nobody can close a finding. Authenticate identities and events
   upstream. The tool compares names ignoring case and surrounding spaces.
   It cannot detect impersonation, aliases for people or omitted records.
3. Read `requires_adjudication`. Keep `true` in the queue and investigate
   `null` or input errors before drawing conclusions. Only `false` removes
   the finding hold. Recheck if the pin moves. Continue to follow the
   [held workflow](../README.md#finish-a-held-change) for repair scope,
   verification and check requirements. This report grants no approval.
   It reads a local file, never executes evidence and makes no GitHub calls.

## How to read the evidence

- `unresolved` means a reported in-scope blocker or should-fix lacks a
  qualifying resolution, an adjudicator upheld it, or five reviews have
  occurred without an eligible decision on the current revision. Earlier
  claims survive omissions, downgrades, clean reviews and new revisions.
- `cleared` requires an explicit current resolution for each such finding.
  `reports`, `judgments` and `superseded` give source event IDs per finding.
  Superseded decisions on other revisions cannot close anything, even if
  the supplied pin matches an earlier revision in the file.
- `ambiguous` keeps the hold when current judgments disagree about whether
  to uphold a finding or a later report contradicts a resolution. Dismissal
  and a verified fix both close it. A repair or rejection disposition also
  keeps the PR in the queue. Consult `objections` and the source history.
- `no_blockers` records an observed absence. `missing` has a null queue
  answer. For example, a non-author's explicit empty review before the limit
  differs from an absent review or omitted findings list. Known holds still
  count when data is incomplete. Inspect `missing`, `incomplete_events` and
  `ignored` alongside the status.

## Input rules and limits

Use the router's original fields and order, including unique event IDs.
The [finding history](../finding_history/README.md) conventions for short
opaque labels, identical redeliveries and `same_as` aliases apply. A review
with explicit findings may omit its verdict in the original format. An
explicitly unknown verdict cannot confirm a fix. Before or at round five a
non-author listed in `--eligible` can report `fixed` with command and observation on a
newer revision. When supplying extended retest fields, include a true
`passed`, `retest_of` pointing to the latest independent reproduction of
the original command at the current severity, the same command and a
changed observation. Evidence-free repeats preserve this reference.
Router evidence counts unless `reproducible` is false or unknown explicitly.
Use the ledger for deeper reproduction
checks. Verification can report regressions here. Repair results alone
cannot carry a clearance onto a new revision.

After five reviews an adjudicator must be eligible and must have no role
as author, reviewer or verifier on the PR. Ordinary decisions name a finding, action and
reason. A `fixed` decision needs evidence. The router's held format also
requires a link to the complete independent fifth review on that head,
a disposition and evidence for each decision. A partial decision leaves
omitted findings open. Conflicts remain visible regardless of order.
This projection tracks findings, without enforcing the router's full
one-repair protocol or inferring a verdict from prose.

Only give this tool inputs the recipient may read. Local optional flags
can restrict the trusted export further. Any `authorized` field other than
true refuses the whole export. An explicit `authenticated` other than true
prevents a review or decision from closing findings and invalidates a
revision's attribution. Neither field grants access. Keep reports under
source permissions because they expose opaque IDs. Missing actor IDs,
invalid histories, duplicate JSON keys, conflicting event IDs and denied
access exit 2 without a partial report. Exit 0 means a report was produced.
