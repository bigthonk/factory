# Which prerequisite frees the most work?

Run the synthetic decision-review example from the repository root with
Python 3.9+ and the standard library. The command reads a local file and
prints JSON. It does not contact GitHub, reserve capacity or start work.

```sh
(set -e
test_home=$(mktemp -d)
trap 'rmdir "$test_home" || echo "Inspect the retained test home" >&2' EXIT
export HOME="$test_home" PYTHONNOUSERSITE=1
python3 -m unittest discover -s examples/replay
python3 -m unittest discover -s scheduling/unlock
python3 -m unittest discover -s scheduling/dependency_frontier
python3 -m scheduling.dependency_frontier
python3 -m scheduling.dependency_frontier scheduling/dependency_frontier/decision_review.json --repo demo/product
python3 -m scheduling.dependency_frontier scheduling/dependency_frontier/branches.json --repo demo/product --evidence scheduling/dependency_frontier/acceptance.json
)
```

[The fixture](decision_review.json) models the public #1075–#1080 scenario
with invented names, intermediate roles, constraints and observations.
[The original tests](test_frontier.py) advance it one landing at a time.
In this table, verified means the dispatcher lists the issue in `completed`.
The optional acceptance check below applies an additional requirement.

| Observed progress | Roots | Distinct downstream | Ready immediately after finishing a root |
| --- | --- | ---: | --- |
| None | #1075 | 5 | #1076 |
| Foundation and model (#1075, #1076) verified | Verdict service #1077 | 3 | UI #1078 and replay #1079 |
| Service closed without landing | None | 0 | None |
| Service landed and verified | UI and replay | 1 | Neither alone frees #1080 |
| Replay also verified | UI | 1 | #1080 |

## Before a scheduling pass

Collect a consistent snapshot from sources the reader can inspect **together**.
Supply authorized lowercase `owner/repo` names separately via repeated
`--repo` flags or call `frontier(snapshot, repositories)` in [frontier.py](frontier.py)
with a list of those names. Use exact `owner/repo#number` IDs throughout.
An out-of-scope dependency reference yields `inaccessible_predecessor`
without printing the reference. Queue, outcome or completion records outside
scope invalidate the input. No dependency grants access. Keep private inputs
and output (including IDs and provider names) outside the checkout within
that same boundary.

Use these four local fields, as in the example. Leave shared exports unchanged.

- Project the [idle queue](../idle/) onto `issue`, nonnegative `priority`
  (0 is highest), boolean `approved`, allowed `providers` and explicit
  `requires`. Supply each issue once. Every listed prerequisite must finish.
  Only mark work approved if independently cleared for consideration,
  including ownership checks. Never infer permission or edges from prose.
- Map issue IDs in `outcomes` to the `status` values from authorized
  [GitHub reconstructions](../../integrations/github/). Include predecessors
  even outside the queue. Only `open` and `reopened` work can start.
  `in_progress`, `closed_without_landing` and `merged_elsewhere` block work.
- Copy verified [dispatcher](../../dispatcher/) IDs into `completed`.
  Only IDs also marked `landed` satisfy dependencies. They drop out of
  the report. Refresh both observations after a reopen or conflicting result.
- List currently suspended provider names in `held_providers`. A task
  keeps its allowed set and needs at least one remaining `eligible` provider.
  A partial hold narrows the options. No fallback is added.

Use `null` for unavailable sources or unknown queue fields other than IDs.
Reserve empty lists for observed absence. `missing_sources` names each
null source so you can distinguish a missing export from a gap for one
issue in an available export. A null queue gives null counts and roots.
A missing, null or `unknown` outcome, an inaccessible reference or an
incomplete declaration leaves the affected branch out of the counts.
`unknown: true` means the report is partial. An empty root map then means
no *confirmed* roots. Invalid structures, duplicate JSON keys and duplicate
queue IDs exit 2. Valid reports including partial ones exit 0.

## Check a landed prerequisite against the requested outcome

Add `--evidence` to each pass or call
[`reconcile(snapshot, evidence, repositories)`](evidence.py). Without it the
frontier still trusts the original dispatcher completions. With it, a
landed issue only counts as complete if the dispatcher also lists it and
every mandatory condition passes at the requested revision. A missing
declaration blocks that landing, even for a predecessor outside the queue.
Reopened issues with conflicting completions still require reconciliation.

The last command above combines [two branches](branches.json) with a
[synthetic acceptance history](acceptance.json). Both branches require
the verdict service. Its landing and dispatcher entry remain in place
throughout. [The replay test](test_evidence.py) advances the target revision
and the visible history together.

| Revision | Evidence for the service | Eligible branches |
| --- | --- | --- |
| r1 | Recording passed, replay result missing | None, report partial |
| r2 | Recording and replay both passed | UI and replay |
| r3 | Recording passed, replay reverted | None, known reversal |

Prepare two local maps keyed by authorized issue ID. Use the same access
boundary and observation time as the queue. An out-of-scope entry in
either map invalidates the file, even if the issue is absent from the queue.

- In `requirements`, pin `revision` to the intended integrated product
  revision and list distinct `mandatory` condition IDs from the agreed
  acceptance criteria. At least one is required. Use lowercase letters,
  digits, dots, underscores and hyphens for revision and condition IDs,
  starting with a letter or digit.
- In `history`, supply one row per observed revision, oldest first.
  Combine results for the same revision before export. The last row must
  match the pin. Its `results` map records `passed`, `failed`, `reverted`
  or `superseded` per condition. Only mandatory IDs count. After a partial
  replacement, explicitly reverify every required condition on the new
  revision. Earlier passes never fill gaps.
- Use `null` for an unavailable map or issue entry. An empty history,
  omitted result or null result leaves the corresponding evidence unknown.
  A failure, reversal or supersession is a known reason to withhold credit.

Inspect `acceptance` by issue. Compare `revision` with `latest_revision`
and read each condition's latest `result` alongside its most recent
non-null `previous` observation. A revision mismatch leaves verification
unknown even when the observed results all passed. `verified` describes
the acceptance evidence alone. `completed` indicates credit in this pass
and is null when the completion source is unavailable. Check `unknowns`
and the report's `missing_sources` before interpreting a withheld completion.

This adapter cannot authenticate a result, infer revision order or ancestry,
detect an omitted revert, or decide which criteria are mandatory. The caller
must check those facts and refresh the evidence after changes. It reads no
titles, writes no tickets and changes no shared exports.

## Reading the results

- `roots` are individually ready under these declarations. `releases` lists
  tasks whose only outstanding requirement is that root. `downstream` uses
  the existing [unlock score](../unlock/) to count reachable work once per
  root, including joins that need another root. `most_downstream` lists all
  ties for the largest positive count. Use `distinct_downstream` across
  roots because their individual counts can overlap.
- `issues` preserves priorities and provider sets. Follow `waiting_on` to
  inspect outstanding authorized prerequisites and their outcomes. Look for
  known `holds`, a `cycle` path or missing evidence in `unknowns`.
  `excluded` covers those branches and all their descendants, so a join
  with a held branch earns no credit.

Use the report alongside the ordinary planner. Scores do not change its
order or approve a launch. Recheck ownership, path conflicts, budget,
reviewers, quotas and slots there. The caller authenticates sources and
checks freshness, scope and completeness. Silent omissions or changes
since collection cannot be detected. Cycle searches per issue and scoring
per root suit small queues.
