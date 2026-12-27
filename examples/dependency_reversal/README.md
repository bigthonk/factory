# Recheck dependencies after a revert

Run from the Factory root on POSIX with Python 3.9+ and Git 2.29+ on the
system path. The demo creates a disposable repository and isolated Git home.
It reads no accounts and makes no network calls.

```sh
(set -e
test_home=$(mktemp -d)
trap 'rmdir "$test_home" || echo "Inspect the retained test home" >&2' EXIT
export HOME="$test_home" PYTHONNOUSERSITE=1
python3 -m unittest discover -s examples/replay
python3 -m unittest discover -s examples/retained_finding
python3 -m unittest discover -s scheduling/dependency_frontier
python3 -m unittest discover -s examples/dependency_reversal
python3 -m examples.dependency_reversal
)
```

The [demo](__main__.py) follows four first-parent commits. In `sample/pools`,
the service (#11) stays landed and dispatcher-complete throughout. An open
task (#21) and an existing claim (#22) require it. A control (#23) is
independent. The ordinary dispatcher-only frontier would release #21 and
#23 at all four tips.

| Tip | Git field | Finding | Eligible roots | Review claims | Partial |
| --- | --- | --- | --- | --- | --- |
| Accepted merge | large | retained | #21, #23 | none | no |
| Git revert | small | reversal | #23 | #22 | no |
| Revert of revert, no trial | large | unknown | #23 | #22 | yes |
| Fresh acceptance, unchanged tree | large | restoration | #21, #23 | none | no |

The acceptance records are synthetic. The restoration uses an empty commit
with its own accepted trial and API check. A repaired tree, an earlier pass
or a missing review request cannot establish fresh acceptance.

## Before a scheduling pass

Use [evaluate](__init__.py) with private, jointly authorized inputs.
The launcher must authenticate the reader, project, repository, vault,
issues, predicates, evidence, decisions and range. Check current access
and revocation before collecting and again before releasing the report.
Keep inputs, errors and reports outside the checkout. The full frontier
contains issue IDs, provider names and revision IDs. Never grant access
from a dependency or let issue text select a checkout or comparison.

```python
from examples.dependency_reversal import evaluate

result = evaluate(root, plan, snapshots, mapping, snapshot, evidence,
                  project=project, repository=repository, vault=vault)
```

1. Prepare the [retained finding](../retained_finding/) checkout, trusted
   plan and frozen snapshots for one finding. Include every first-parent
   commit from the original through the intended tip (at most 32). Omit
   both rule and snapshot for a later commit lacking an accepted trial.
   Each supplied trial needs its own independent acceptance and checker.
2. Bind one mandatory condition to the original finding using the local
   `mapping` in [scenario](__main__.py). Supply the fully qualified `issue`,
   `condition`, original full commit ID (`original`), `writer`, versioned
   `evidence`, `artifact` and `expected` label independently. The original
   rule must match that issue and finding. Later trials may be on other
   issues in the same scope. The retention tool checks the fixed predicate.
3. Collect the [dependency frontier](../../scheduling/dependency_frontier/)
   snapshot and evidence at the same cutoff. Keep assigned tasks in the
   queue with their edges and project active claims as `in_progress` in
   outcomes. Keep the real dispatcher completions. Supply requirements
   and history for every landing. Pin the mapped prerequisite to the plan
   tip and include the mapped condition in `mandatory`.
4. For that prerequisite provide only **other** condition results, in
   range order, at their exact revisions. Use an empty history list when
   there are no other observations. A missing or null history stays
   unknown. The bridge fills the mapped condition from Git alone using
   accepted trials. Retention or restoration gives `passed`, reversal
   gives `reverted`, replacement gives `superseded`, and a mismatch at
   landing gives `failed` there. No window then opens for later commits.
   Gaps give null. Every mandatory condition needs a pass at the tip.

Read `frontier.roots` alongside the ordinary planner. Inspect
`frontier.acceptance` for each condition's latest and previous result.
Use `review_claims` to request human review of assigned work still waiting
on the mapped prerequisite, including through unresolved intermediates.
A verified intermediate completion ends that path. The list is null if
the queue or outcomes source is unavailable. When `frontier.unknown` is
true, inspect missing sources and gaps before drawing conclusions. A review
can ask for missing evidence even when no reversal is confirmed.
Inaccessible dependency references stay hidden. Invalid scope, binding or
history raises an exception. Discard the pass on error.

This advisory example handles one repository and one mapping per pass.
It cannot detect silently omitted claims or edges, prove tip freshness,
authenticate approvals or determine intent. Recheck ownership, conflicts,
capacity and budget separately. It never cancels, assigns or edits work.
