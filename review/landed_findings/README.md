# Audit review findings after landing

Run offline from the repository root with Python 3.9+ and the standard library.

```sh
python3 -m review.landed_findings.audit review/landed_findings/events.jsonl --eligible arbiter
python3 -m review.landed_findings.audit review/events.jsonl
python3 -m unittest discover -s review/landed_findings
python3 -m unittest discover -s examples/replay
```

The [synthetic export](events.jsonl) has seven findings. Three final blockers
in `table` lack dispositions. A squash followed by a repair in `squash`
has a passing retest. In `stale` a documented dismissal explains the old
description. In `unrelated` a spelling change leaves one confirmed crash
and one finding without evidence. Expect **4 missing, 1 outstanding, 1 fixed,
1 dismissed, 0 conflicts** and **2 verified**. The second command uses the
original router sample. All four cases lack landing evidence.

## Use after the review workflow

1. Take an authorized, de-identified [review export](../README.md) through
   landing. Include every revision, author, review, verification and decision
   in order. Keep one repository, audience and ID namespace per run and one
   PR per issue. Use the [finding history](../finding_history/README.md)
   conventions for opaque IDs, aliases and retests. Keep the source intact.
2. In a separate audit copy, add the landing details and independent
   dispositions below. Check the actual default-branch history upstream.
   A [GitHub outcome](../../integrations/github/README.md), green check,
   repair claim or PR description alone cannot reconcile a finding.
3. Supply `--eligible` for each trusted reviewer who can confirm pre-landing
   repairs and each trusted adjudicator. Obtain this list outside the export.
   For example, use `--eligible reader --eligible arbiter` to include fixes
   verified by `reader` as well as decisions by `arbiter`. Without the list
   no finding can clear. Inspect `final_review`,
   `final_blockers`, `landing` and `unresolved`. Look up event IDs in the
   source for claims, reasons and observations. For each missing finding
   collect the indicated evidence and rerun on a refreshed copy.

This local report leaves [open-case routing](../disposition_state/README.md)
unchanged. It never executes evidence, contacts a service, posts, reopens,
merges or updates a scorecard. Keep the report under the source access
controls because it exposes IDs. Any nested `authorized` field other than
true refuses the entire export. An explicit `authenticated` other than true
cannot establish a revision, link or independent decision. Flags cannot
grant access. The exporter must authenticate identities, attest to coverage
and verify the meaning of evidence. The audit cannot detect omitted events,
impersonation, unreported changes or a misleading observation.

## Local additions to the JSON Lines export

Use nondecreasing minutes with file order breaking ties. Exact redeliveries
count once. Issue, revision, event and finding IDs use 1–80 ASCII letters,
digits, underscores or hyphens. Use immutable revisions and canonical finding
IDs. All comparisons of actor labels ignore case and surrounding spaces.

- Extend the router's `landed` event with `head` (last PR revision),
  `revision` (actual landing) and `author` if the revision differs. Include
  the full ordered `subsequent` array through the observation point. Each
  change names its immediate `parent`, new `revision` and `author`. Use
  `[]` for a checked absence. Missing inventory, a head mismatch or a
  broken link leaves the tip unknown. Re-export when the branch advances.
- Append one `disposition` event per judgment with the usual event fields,
  canonical `finding`, latest blocking `report` event ID, exact observed tip
  `revision`, eligible `adjudicator`, `decision`, nonblank `reason` and
  `evidence` containing `command` and `observed`. Authors across the chain,
  reviewers and verifiers cannot adjudicate. Writing a later repair leaves
  the original independent review intact. Prior decisions stay visible.
  A change of tip needs new evidence even for a seemingly unrelated edit.

| Decision | Additional evidence | Result |
| --- | --- | --- |
| `fixed` | Newer revision, `passed: true`, `retest_of` matching the indicated independent reproduction, identical command and changed observation | `fixed` |
| `dismiss` | Explain why the claim does not apply, with the supporting command and observation | `dismissed` |
| `uphold` | `passed: false` and the original command when available | `outstanding` |

The audit reuses the disposition assessment for review history, independence,
retest targets and pre-landing judgments. Earlier eligible dismissals on an
unchanged tip can stand. A fix also needs the linked retest above. A router
uphold needs the same failure evidence as a later one. Without it the
judgment stays visible but cannot contradict a supported post-landing
dismissal. Conflicting current decisions stay unresolved. Reports survive
omissions and downgrades.
Only in-scope blockers and should-fixes enter the totals.

Each finding counts once by status. `verified` counts only findings in
fully reconciled cases. A missing or incomplete final independent head review,
other coverage gaps or any unresolved finding excludes the entire case.
`no_blockers` requires observed review coverage. An absent findings list
leaves `final_blockers` null, while an explicit list with no blockers gives
`[]`. Check case status and gaps even with an empty list. Exit 0 means a
report was produced. Invalid records, duplicate JSON fields, conflicting IDs,
denied access and unreadable files exit 2 without a partial report.
