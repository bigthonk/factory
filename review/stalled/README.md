# Find the smallest action that gets a stalled pull request moving

`stalled.py` reads a saved export of open pull requests. For each one it names the next action, the reason and the role whose turn it is, then ranks what an operator can act on now. It has no network code and cannot push, rerun, approve or merge.

## Try it

From the repository root, with Python 3.9 or newer and no accounts:

```sh
python3 review/stalled/stalled.py review/stalled/fixtures/export.json --as-of 2026-02-10T12:00:00Z --top 10
python3 -m unittest discover -s review/stalled
```

The [sample](fixtures/export.json) is invented, and this is its [output](fixtures/expected.txt). The top entry is

```text
1. demo/app#14 at head-14, idle 33.0h, holds up 3
   owner: fix "unit"
   failing_checks: failed on the current head head-14 with no passing run there
```

| Replay | Pull request | Next role | Reason |
| --- | --- | --- | --- |
| New commit after approval | #11 | reviewer | The approval covers the old head, and nobody has been asked |
| Superseded failed check | #12 | operator | The rerun passed, so only the merge decision is left |
| Draft | #13 | owner, waiting | The owner has not marked it ready |
| Stacked changes | #14, #15, #16 | owner of #14 | #14 has a genuine failure and the others wait for it |
| Genuine conflict | #17 | owner | GitHub cannot merge the head cleanly |
| Flaky retry | #18 | operator | The check passed, then failed on the same head, so rerun it once |

The sample also has an open review thread, a conflict nobody owns, a linked issue that is blocked, a running check, and checks GitHub refused to show.

## Use it in an existing workflow

1. Export with your own `gh` login. [export.graphql](export.graphql) is a read-only query. Git ignores `.local/`.

   ```sh
   mkdir -p .local && umask 077
   gh api graphql --paginate --slurp -F owner=OWNER -F name=REPO \
     -F query=@review/stalled/export.graphql > .local/pulls.json
   python3 review/stalled/stalled.py .local/pulls.json --as-of "$(date -u +%Y-%m-%dT%H:%M:%SZ)"
   ```

2. Work down `ACT`. Send `owner` entries to the worker holding the change, `reviewer` entries to an independent reviewer, and decide `operator` entries yourself.
3. Export again before acting. Each line names the head it was judged on, and a new head makes the advice out of date.

Pass several files to cover several repositories. `--json` prints every entry with its evidence.

| Option | Use |
| --- | --- |
| `--patience HOURS` | How long someone may hold a step before it is a stall. The default of 4 is a guess to tune. |
| `--shared-account LOGIN` | A login that several workers use. It does not count as an owner. |
| `--trunk BRANCH` | A long-lived branch besides the default one, so that it is not taken for a stack. |

**Access.** The export holds what your login may read, so treat it like the repository. It includes logins and branch names, but the query asks for no titles, descriptions, comment text or links. The report leaves out logins and branch names. It does show repository, check and workflow names, so do not post a private repository's report in public.

## How it decides

An entry is `waiting` while a named party has held the step for less than the patience. It becomes `actionable` after that, or at once if nobody holds it, as with a flaky check or a review nobody was asked for. Drafts always wait, even with no owner. A change waits for a prerequisite that has its own entry. Among equally ranked prerequisites, one without its own entry comes first so the operator can follow up on it.

The clock for a check, a failure or an open thread starts when that item did. If there are several, the oldest one counts, so a new job cannot hide a stuck one. A reviewer's clock, and that of a requested merge, starts again at each sign of progress, because their turn comes last.

The next action is the first of these that applies. The others appear under `then`.

1. `draft`, or a dependency loop
2. Work that makes a new head: a dead base branch, a `conflict`, genuine `failing_checks`, requested changes or open threads (`unresolved_review`)
3. `pending_dependency`: a stacked parent, or a linked issue that is blocked
4. `behind_base`, then checks to allow or rerun, then `pending_checks`, then a failed workflow or an unreadable thread to open
5. `outdated_approval`, `missing_review` or a review turn that is the reviewer's, then a workflow that ended before starting any job
6. `unexplained_block` when GitHub blocks it for a reason the export lacks, otherwise `awaiting_merge`

- **Missing owner.** An owner is an assignee, or else a personal author. If the next step needs an owner and there is none, the action is to assign one. The owner has answered a review thread if an assignee or the author wrote its last comment.
- **Checks.** Only results for the current head count. A later run replaces an earlier one with the same name, workflow and trigger if it began after the earlier one ended. A newer run of the workflow that has no jobs yet counts as a retry. A workflow that is still running counts as pending even when every job it has shown so far has passed. One that ended badly although its jobs passed goes to the operator to open. One failure after a pass is called flaky. A second failure sends it to the owner. A cancelled or timed-out check gets one rerun.
- **Reviews.** An approval counts only for the head it was given on, even where GitHub still accepts it.
- **Last progress.** The latest of opening, a head commit or force push, leaving draft, a base change, reopening, a review verdict on the head, or a check giving a new answer. Comments, labels and repeats of the same answer do not count.
- **Rank.** Idle hours × (1 + downstream work). Downstream work is every open pull request that waits for this one, plus waiting issues that none of them closes. If two pull requests close the same issue, either one settles it, and only those that can land first are suggested.

**Missing data.** A field GitHub refused, a list cut short or a dependency hidden from your login appears as `not known`, never as a pass. One unreadable entry does not cost you the others. If some checks were not read, the failures that were seen are listed as notes, without advice that an unseen rerun could overturn. A pull request with no readable number, state, draft flag, head, base or opening time is left out, and the list is marked `INCOMPLETE`. A change with no known blocker and any gap is listed under `CANNOT TELL`. A real negative reads differently, for example `no checks are reported on this head`.

## Limits

- `awaiting_merge` is not permission to merge. The export does not say which checks or approvals your policy needs.
- It sees reviews made on GitHub only. A review kept elsewhere shows as `missing_review`. For those, follow [route.py](../route.py), which also decides when to adjudicate.
- It counts reviews only from people who can write to the repository. A review that only comments is not a verdict, though its open threads count.
- An author who is a person counts as an owner even if they have left.
- GitHub gives no push time or start time for a conflict. Idle time can be too long if a commit was made well before it was pushed.
- A failure with no earlier pass on the same head looks genuine even if the test is flaky.
- A job that waits for someone to approve a deployment looks like a running check.
- GitHub keeps only the newest report of a commit status, so repeating the same answer there looks like progress. Checks from GitHub Actions and other apps do not have this problem.
- Two jobs with the same name in one workflow that run one after the other look like a retry.
- Downstream issues are followed only as far as the exported pull requests link to them. If a stack names an open parent missing from the export, check its status. Downstream counts are then lower bounds.
- GitHub works out mergeability on demand. If many entries lack it, export again after a minute.
- One pull request can have at most 10 assignees, 20 check suites, 50 runs per suite, 50 review threads and 50 dismissed reviews read. Past that it is reported as a gap.

## Proposed interface extension

Nothing shared changes here. The [GitHub reader](../../integrations/github/README.md) keeps no reviews, draft state or mergeability. If it later collects them, it could save pages in this query's shape, and this tool would read them unchanged.
