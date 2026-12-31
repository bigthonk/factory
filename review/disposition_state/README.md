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

## Route a verified held disposition

At the end of round five, use the same export and pins in one invocation.
For the fictional example, suppose the operator has independently confirmed
that `arbiter` is an eligible human adjudicator.

```sh
python3 -m review.disposition_state.state review/disposition_state/events.jsonl --issue grid --head g1 --eligible arbiter --route --human arbiter
```

The [held router](../README.md#finish-a-held-change) receives the five
reviews and the original `decision` linked to `r5`. It recommends `check`
because no check has been recorded on `g1`. Both findings have a dismissal,
so `unresolved` is empty. There are zero review rounds remaining.

Supply both repeatable lists from trusted sources outside the export.
`--eligible` covers independent actors who can confirm fixes or decide
findings. `--human` identifies confirmed human adjudicators. By default a
held disposition requires a person on both lists who never authored, reviewed
or verified this change. The tool cannot verify personhood. A field in a
review, an author claim or a passing check cannot provide that confirmation.

Routing requires exactly five reviews, an explicit independent `complete`
fifth verdict on the pinned head and **one** linked held disposition covering
exactly the remaining blockers and should-fixes with evidence. Ordinary
adjudications cannot substitute. The adapter reuses the validated events in
memory. It keeps the round count, original event IDs and canonical finding
IDs, passes only blocking reports, accepted review fixes and current checks,
and leaves the repair plan validation to the router. Find the original alias,
proof or planned paths by looking up the source event. No separate finding
ledger export is needed.

Read the **top-level** result when using `--route`.

| Exit | Status | Next step |
| --- | --- | --- |
| 0 | `routed` | Follow the router's recommendation. An upheld finding stays in `unresolved`. Even `operator decision` grants no approval. |
| 1 | `missing` or `refused` | Keep the hold. The recommendation is null. Check `reason` and the source history. All known findings still pending before the disposition remain listed. An empty list here cannot establish an absence of findings. |
| 2 | No report | Investigate input or access errors. |

The nested `assessment` is the original evidence report. Its `cleared`
status alone cannot satisfy the extra routing requirements. A single repair
or rejection can keep that report ambiguous while the router recommends
`repair` or `escalate`. Conflicting judgments, a later dissent, untrusted
events or a changed head prevent the handoff. Try omitting `--human arbiter`
or changing the pin to `g2` to see both pending IDs. For a repair use the
existing held workflow with its own verification and scope checks. This
handoff ends before repair and refuses verification or landing histories.
It cannot update a queue, approve or merge. Keep the report within the
source access boundary.

## Route an explicitly eligible agent

For a second simulation, treat `arbiter` as a verified agent. Run the same
history with the [synthetic policy](policy.json) from the repository root.

```sh
python3 -m review.disposition_state.state review/disposition_state/events.jsonl --issue grid --head g1 --eligible arbiter --route --policy review/disposition_state/policy.json
```

| Policy for this agent | Top-level status | Result on `g1` |
| --- | --- | --- |
| Set `human_only` to true in a copy | `refused` | Keep `empty` and `width` pending |
| Use the supplied routine policy | `routed` | Both dismissed, `check` still required |
| Omit `--policy` | `missing` | Keep both pending until trust is established |

The Python equivalent is `assess(events, issue="grid", head="g1",
eligible=["arbiter"], route_held=True, policy=policy)` with one decoded
policy object. Use the following local fields only for a held route.

1. Obtain an authorized policy separately from the review export. Give
   it an opaque `id` and bind it to the exact `issue`, `case` (start event
   ID), `head`, `review` (fifth event of kind review), `disposition`
   (decision event ID) and `adjudicator`. Scope all IDs to one repository
   and audience upstream. Refresh the policy when anything changes.
2. Set `decision_class` from trusted classification and `human_only` from
   current policy. Only `routine` with explicit false permits an agent.
   `reserved` requires true and a confirmed human. Conflicting settings
   hold even for a human. Use `kind` of `human` with `--human`, or `agent`
   without human confirmation for that actor. Both still require `--eligible`.
3. Map each author and reviewer across all revisions and the adjudicator
   to canonical owner IDs in `owners`. Aliases of one owner must have the
   same value. Actor and owner comparisons trim spaces and ignore case.
   Missing owners hold the route. Owners may repeat within a role, but
   sharing across roles or duplicate normalized actor keys refuses it.
4. Set `verified` to true only after independently verifying the case,
   identities, owner map and current eligibility. A proposal from the
   [held planner](../../scheduling/reviewer_reserve/README.md) can identify
   a candidate. Recheck restrictions, evidence, access and the actual
   decision before supplying policy. A proposal or event field cannot
   grant permission. The adapter cannot authenticate inputs, infer aliases,
   detect revoked policy or verify completeness.

Absent or null required fields mean missing information. Explicit failed
verification, stale scope or a conflicting identity refuse the route.
Supply one file with exactly the fields shown and optional `authorized`.
Duplicate JSON keys, repeated policy flags and denied access stop the CLI
without a report. Access restrictions apply recursively to both inputs.
The routed report includes the policy ID, class, human restriction and
kind alongside the original evidence pointers. Keep it under both inputs'
permissions. A failed check on this clearance recommends `escalate`.
A passing check leaves the decision to the operator. No policy runs tests,
waives checks, approves a PR or changes settings.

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
access exit 2 without a partial report. Without `--route`, exit 0 means a
report was produced.
