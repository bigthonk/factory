# Inventory worksheet

Record how your installation moves a task from intake to landing, and what happens when it stalls. Do this before replacing any part of it. Copy this file somewhere private and fill in the copy. The [README](README.md) has the commands, and the [example](example.md) is a completed worksheet.

## Scope

Basis: real

Installation: not yet recorded

Observation window: not yet recorded

Tasks traced: not yet recorded

Choose one task that landed without trouble and one that stalled, was retried or depended on another change. Set `Basis` to `fictional` if you are practicing with invented data.

## Answers

Every transition has one Intended row and one or more Observed rows. Add an Observed row for each different behavior you saw.

- **Intended** is what someone decided should happen. Cite at least one statement. `no policy` means you looked and nothing covers it, so cite where you looked.
- **Observed** is what happened during the window. Cite at least one record. A setting or a recollection is a lead, not an observation.
- **Owner** is the role that carries out the transition. Write a role here and never a name. Use `nobody` only with a record that no one acted, because a result on its own does not show who caused it.
- **Action** is one of the choices printed above the table. Use `other` when none fits and explain it in Notes.
- **unknown** is a valid answer in any Owner or Action cell. Leave it in place until you have evidence, and write what would settle it under Open question.

Notes and Open question stay in your private copy. Write `none` when there is nothing to add. Vertical bars are for table rows only, and the checker rejects HTML, comments and code fences.

Owners: `person` `scheduler` `worker` `reviewer` `provider client` `code host` `nobody` `other`

Records: `event log` `code host record` `process state` `file state` `test run`

Statements: `written policy` `configuration` `personal account`

## Evidence

Add one row for each item and cite its ID in the tables below. Separate several IDs with commas.

| ID | Kind | What it shows | Kept at |
| --- | --- | --- | --- |

## Intake

### intake.select

**open → eligible.** How does an issue become eligible for work?

Choices: `label or field` `priority query` `assigned by hand`

Look for the issue's history before its first claim.

| View | Owner | Action | Evidence |
| --- | --- | --- | --- |
| Intended | unknown | unknown | none |
| Observed | unknown | unknown | none |

Notes: none

Open question: not yet investigated

### intake.block

**eligible → held.** What happens to an issue whose prerequisite has not landed?

Choices: `held until landed` `held until reviewed` `started on top` `started regardless`

Look for the start time of a dependent issue against the landing time of its prerequisite.

| View | Owner | Action | Evidence |
| --- | --- | --- | --- |
| Intended | unknown | unknown | none |
| Observed | unknown | unknown | none |

Notes: none

Open question: not yet investigated

## Claims

### claim.acquire

**eligible → claimed.** What stops two workers from taking the same issue?

Choices: `atomic record` `comment or label` `single dispatcher` `nothing`

Look for two attempts to claim one issue at once. A window with no collision leaves this unknown.

| View | Owner | Action | Evidence |
| --- | --- | --- | --- |
| Intended | unknown | unknown | none |
| Observed | unknown | unknown | none |

Notes: none

Open question: not yet investigated

### claim.renew

**claimed → claimed.** What keeps a claim alive while work continues?

Choices: `heartbeat` `fixed deadline` `process check` `no renewal`

Look for repeated signals from one attempt, and the claim's expiry before and after each.

| View | Owner | Action | Evidence |
| --- | --- | --- | --- |
| Intended | unknown | unknown | none |
| Observed | unknown | unknown | none |

Notes: none

Open question: not yet investigated

### claim.release

**claimed → released.** When work finishes normally, what ends the claim?

Choices: `change opened` `change merged` `issue closed` `not released`

Look for the claim record after a finished task. Recovery covers claims that end because a worker stalled.

| View | Owner | Action | Evidence |
| --- | --- | --- | --- |
| Intended | unknown | unknown | none |
| Observed | unknown | unknown | none |

Notes: none

Open question: not yet investigated

## Worktrees

### worktree.create

**claimed → working.** What does an attempt start from?

Choices: `default branch` `prerequisite branch` `reused worktree` `shared checkout`

Look for the base revision and path recorded when the attempt started.

| View | Owner | Action | Evidence |
| --- | --- | --- | --- |
| Intended | unknown | unknown | none |
| Observed | unknown | unknown | none |

Notes: none

Open question: not yet investigated

### worktree.remove

**landed → cleaned up.** When is a finished worktree removed?

Choices: `after landing` `on a schedule` `by hand` `left in place`

Look for a listing of worktrees taken after a task landed.

| View | Owner | Action | Evidence |
| --- | --- | --- | --- |
| Intended | unknown | unknown | none |
| Observed | unknown | unknown | none |

Notes: none

Open question: not yet investigated

## Provider choice

### provider.select

**claimed → client chosen.** How is the client and model for an attempt chosen?

Choices: `fixed default` `by task type` `by remaining quota` `by hand`

Look for the client recorded on several attempts, including one the default would not suit.

| View | Owner | Action | Evidence |
| --- | --- | --- | --- |
| Intended | unknown | unknown | none |
| Observed | unknown | unknown | none |

Notes: none

Open question: not yet investigated

### provider.fallback

**client unavailable → next step.** What happens when the chosen client is unavailable or over budget?

Choices: `wait` `switch automatically` `ask a person` `fail the attempt`

Look for an attempt that met a limit, and which client ran next.

| View | Owner | Action | Evidence |
| --- | --- | --- | --- |
| Intended | unknown | unknown | none |
| Observed | unknown | unknown | none |

Notes: none

Open question: not yet investigated

## Retry

### retry.start

**attempt ended → claimed.** What starts another attempt at the same issue?

Choices: `automatic` `after a decision` `not retried`

Look for the event between the end of one attempt and the start of the next.

| View | Owner | Action | Evidence |
| --- | --- | --- | --- |
| Intended | unknown | unknown | none |
| Observed | unknown | unknown | none |

Notes: none

Open question: not yet investigated

### retry.state

**claimed → working again.** What does the next attempt inherit?

Choices: `same worktree` `fresh worktree` `fresh with earlier work`

Look for the path and base revision of both attempts.

| View | Owner | Action | Evidence |
| --- | --- | --- | --- |
| Intended | unknown | unknown | none |
| Observed | unknown | unknown | none |

Notes: none

Open question: not yet investigated

### retry.stop

**attempt ended → no more attempts.** What ends the series of attempts?

Choices: `attempt limit` `budget limit` `stopped by hand` `no limit`

Look for an issue that used every attempt it was allowed.

| View | Owner | Action | Evidence |
| --- | --- | --- | --- |
| Intended | unknown | unknown | none |
| Observed | unknown | unknown | none |

Notes: none

Open question: not yet investigated

## Review

### review.request

**working → in review.** What starts a review?

Choices: `change opened` `checks pass` `by hand`

Look for the order of the open, check and review request times.

| View | Owner | Action | Evidence |
| --- | --- | --- | --- |
| Intended | unknown | unknown | none |
| Observed | unknown | unknown | none |

Notes: none

Open question: not yet investigated

### review.rework

**in review → working.** Where are review findings fixed?

Choices: `same worktree` `fresh worktree` `in the code host`

Look for the first revision pushed after a finding, and the attempt that pushed it.

| View | Owner | Action | Evidence |
| --- | --- | --- | --- |
| Intended | unknown | unknown | none |
| Observed | unknown | unknown | none |

Notes: none

Open question: not yet investigated

### review.bind

**in review → approved.** Which revision does an approval cover?

Choices: `exact revision` `later revisions too` `not recorded`

Look for the approved revision against the revision that landed.

| View | Owner | Action | Evidence |
| --- | --- | --- | --- |
| Intended | unknown | unknown | none |
| Observed | unknown | unknown | none |

Notes: none

Open question: not yet investigated

### review.escalate

**in review → escalated.** What happens when review reaches its limit without agreement?

Choices: `independent decision` `same reviewer continues` `change closed` `waits`

Look for a change that reached the limit, and who decided what came next.

| View | Owner | Action | Evidence |
| --- | --- | --- | --- |
| Intended | unknown | unknown | none |
| Observed | unknown | unknown | none |

Notes: none

Open question: not yet investigated

## Merge

### merge.approve

**approved → authorized.** What gives permission to land?

Choices: `decision per change` `standing permission` `passing checks`

Look for a recorded decision to land. Who pressed merge does not show who allowed it.

| View | Owner | Action | Evidence |
| --- | --- | --- | --- |
| Intended | unknown | unknown | none |
| Observed | unknown | unknown | none |

Notes: none

Open question: not yet investigated

### merge.land

**authorized → landed.** How does a stacked change reach the default branch?

Choices: `prerequisite first` `through prerequisite` `combined change`

Look for the target branch and time of every merge in the stack.

| View | Owner | Action | Evidence |
| --- | --- | --- | --- |
| Intended | unknown | unknown | none |
| Observed | unknown | unknown | none |

Notes: none

Open question: not yet investigated

### merge.complete

**landed → done.** When is the issue counted as done?

Choices: `on default branch` `merged anywhere` `by hand`

Look for the issue's closing time against the time its change reached the default branch.

| View | Owner | Action | Evidence |
| --- | --- | --- | --- |
| Intended | unknown | unknown | none |
| Observed | unknown | unknown | none |

Notes: none

Open question: not yet investigated

## Recovery

### recovery.detect

**working → stalled.** How is a stalled worker noticed?

Choices: `missed heartbeat` `process check` `person notices` `not noticed`

Look for the last sign of progress and the first record that something was wrong.

| View | Owner | Action | Evidence |
| --- | --- | --- | --- |
| Intended | unknown | unknown | none |
| Observed | unknown | unknown | none |

Notes: none

Open question: not yet investigated

### recovery.release

**stalled → released.** What ends the claim of a stalled worker?

Choices: `expires` `released by hand` `stays held`

Look for the claim record between the last sign of progress and the next attempt.

| View | Owner | Action | Evidence |
| --- | --- | --- | --- |
| Intended | unknown | unknown | none |
| Observed | unknown | unknown | none |

Notes: none

Open question: not yet investigated

### recovery.fence

**released → fenced.** What stops the old worker from writing after its claim ends?

Choices: `claim is checked` `process stopped` `nothing`

Look for the old process and its writes after the claim ended. Silence leaves this unknown.

| View | Owner | Action | Evidence |
| --- | --- | --- | --- |
| Intended | unknown | unknown | none |
| Observed | unknown | unknown | none |

Notes: none

Open question: not yet investigated

### recovery.reconcile

**fenced → reconciled.** What happens to unfinished work from the stalled attempt?

Choices: `continued` `saved for inspection` `discarded` `left in place`

Look for unpushed edits and open changes from the old attempt.

| View | Owner | Action | Evidence |
| --- | --- | --- | --- |
| Intended | unknown | unknown | none |
| Observed | unknown | unknown | none |

Notes: none

Open question: not yet investigated

### recovery.restart

**scheduler stopped → running.** How does a restarted scheduler learn what is in progress?

Choices: `durable record` `reads the code host` `by hand` `starts empty`

Look for a restart while at least one claim was active.

| View | Owner | Action | Evidence |
| --- | --- | --- | --- |
| Intended | unknown | unknown | none |
| Observed | unknown | unknown | none |

Notes: none

Open question: not yet investigated

### recovery.reopen

**done → open.** What happens when landed work proves wrong?

Choices: `same issue reopened` `new issue` `change reverted`

Look for an issue or change that refers back to work already counted as done.

| View | Owner | Action | Evidence |
| --- | --- | --- | --- |
| Intended | unknown | unknown | none |
| Observed | unknown | unknown | none |

Notes: none

Open question: not yet investigated
