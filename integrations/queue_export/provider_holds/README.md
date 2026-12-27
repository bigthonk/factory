# Which quota holds already have a workspace?

Run the offline replay from the repository root with Python 3.9+ and the
standard library. It reads fictional observations in memory and prints JSON.

```sh
(
  set -eu
  export HOME="$(mktemp -d)"
  trap 'rmdir "$HOME"' EXIT
  export PYTHONNOUSERSITE=1
  python3 -m unittest discover -s examples/replay
  python3 -m unittest discover -s integrations/queue_export
  python3 -m unittest discover -s scheduling/resume_gate
  python3 -m unittest discover -s scheduling/refill
  python3 -m unittest discover -s integrations/queue_export/provider_holds
  python3 -m integrations.queue_export.provider_holds.example
)
```

Both projects have issue `1` on the same exhausted allowance at minute
60. Apple has an existing workspace. Berry has an unstarted proposal.
A different provider has room for Berry's issue `3` only. At minute 61 a
new approved window has a fresh positive reading.

| Project | Minute | Open | Unclaimed | Unclaimed quota hold | Executable now | Reserved for resume | Unknown | Blocked |
| --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| Apple | 60 | 1 | 0 | 0 | 0 | 1 | 0 | 0 |
| Berry | 60 | 4 | 4 | 1 | 1 | 0 | 1 | 1 |
| Apple | 61 | 1 | 0 | 0 | 0 | 1 | 0 | 0 |
| Berry | 61 | 4 | 4 | 0 | 2 | 0 | 1 | 1 |

Apple's decision changes from `held` to `eligible` for the same attempt.
Only Berry gains a new start. Berry's disabled route stays blocked and
the missing reading stays unknown.

## Inspect a refill pass

Use the original [refill Snapshot and pass](../../../scheduling/refill/README.md#refill-idle-slots-during-a-quota-hold).
The [example](example.py) constructs both. Pass the result directly, before
discarding the snapshot. For example, with a fixed map of authorized local
[readings](../../../scheduling/resume_gate/) for one minute, use

```python
from scheduling.refill.intake import refill
from integrations.queue_export.provider_holds.report import report

scan = refill(snapshot, minute, readings.get)
summary = report(snapshot, scan, minute)
```

If the pass already ran, reuse its result. Supply the current minute
independently. Keep the original [queue bundle](../), all resume candidates
and pinned proposals, including those beyond a scan limit. The report uses
a zero-length refill probe for validation and reads the export audit and
individual structural preview. It makes no quota lookups, provider calls,
claims, renewals, releases or dispatch decisions.

Use one trusted access boundary. Only combine repositories, slots and
quota scopes the reader may see together. Keep inputs and outputs private
outside the checkout. Use opaque project, issue and attempt IDs. Those IDs
are visible in the result. Account, provider, window, paths and PR IDs
stay out of the report. Never substitute a free route. Verify exact
authorization, review independence and included use upstream. Change the
window ID at rollover and collect fresh decisions. A reset estimate alone
cannot establish eligibility.

## Read the totals

Each exact repository and open issue pair contributes once to each of
two breakdowns. **Do not add the breakdowns together.**

- `totals.ownership` counts claimed, unclaimed and unknown ownership.
  Dispatcher claims, active assignments and PRs each protect the issue.
  An unclaimed issue can still be blocked or lack a provider decision.
- `totals.outcomes` partitions the same queue. An individually ready,
  unclaimed proposal with a current matching `held` decision is an
  `unclaimed_quota_hold`. Only a matching `eligible` new build selected by
  that pass is `executable_now`. This is a preview under the supplied
  slot and budget limits. Recheck before starting anything.
  The structural preview can mark individually ready alternatives
  `incompatible` in its hypothetical batch. Refill can still select the
  second alternative when the first is held. Only the actual pass
  establishes `does_not_fit` for that combination.
- An active assignment or resume witness stays `reserved_for_resume`
  even if the lease and candidate disagree, the scan stopped early or
  capacity returned. This protects an attempt without certifying that
  it is idle or safe to resume. Inspect `attempts`, `sources`, `decisions`
  and `conflicts` together. PR or dispatcher ownership alone blocks new
  work without identifying a resume attempt. Other `blocked` reasons
  include explicit policy, path, dependency and slot exclusions.
- `unknown` covers unresolved work, including a missing or unscanned
  decision, ambiguous structural readiness and conflicting offers.
  Redeliveries collapse. Different decisions, pin or attempt mismatches
  and simultaneous held and eligible readings on the same account,
  provider, role and window flag conflicts. Positive ownership takes
  precedence. `outside_queue` retains other observed IDs separately.

Use `None` for a missing scan or unavailable source, and empty collections
only for verified absence. Missing, partial, future or stale queue data
gives null totals. Available rows still show evidence. Inventory uses
refill's three-minute freshness limit. The controls must match the report
minute. Check `problems`, `inventory_gaps` and `gaps`. A missing scan
or a pass reporting input gaps sets `scan_has_gaps` to true.
Refill stops across the shared pass on coverage gaps. `current` indicates
usable pass coverage, even if some decisions are unknown or unscanned.
Malformed inputs and duplicate candidate identities fail validation.

The caller must pair the exact pass and snapshot. Refill rows omit the
collection time, account and window. This view cannot detect a mislabeled
pass, hidden assignments, silent omissions or changes since collection.
It has no history. Keep reconciliation and [dispatch observation](../../../operations/dispatch_observer/)
upstream. Include outstanding workspaces in resumes and mark incomplete
ownership sources partial until reconciled. The queue export alone omits
expired leases from active claims. Never infer release from this report.
