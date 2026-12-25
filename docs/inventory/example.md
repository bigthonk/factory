# Example inventory: Lantern

**Everything here is fictional.** Lantern is an invented installation with one scheduler, a few workers and a code host. It is filled in on a copy of the [worksheet](worksheet.md) to show a stalled worker, a stacked change and the gaps that remain after a careful look.

## What happened

Minutes count from the start of the simulation. The [events](example-events.jsonl) hold the full log.

L-1 stalled. Its worker last reported progress at minute 12. Lantern's settings say the claim should expire after 15 minutes of silence, at minute 27. It was still held at minute 63, when a person noticed. They released it at minute 64 and a second attempt began.

L-3 depended on L-2. Policy says to hold it until L-2 lands, but a person started it early on top of L-2's change, C-2. Its own change, C-3, merged into C-2 at minute 58 and the scheduler closed L-3 as done. Nothing from L-3 was on the default branch until C-2 landed at minute 70.

| Issue | Change | State when observation ended |
| --- | --- | --- |
| L-1 | none | Second attempt working |
| L-2 | C-2 | On the default branch at minute 70 |
| L-3 | C-3, stacked on C-2 | Closed at minute 58, on the default branch at minute 70 |

## Scope

Basis: fictional

Installation: Lantern

Observation window: minutes 0 to 95 of the simulation

Tasks traced: L-1, L-2 and L-3

## Team guide

These are the invented rules cited as E1. The guide also has a page on reopening finished work, which had not been read when this worksheet was filled in. The rest of the guide was read.

- `intake.select`: The scheduler takes open issues by `label or field`, using the label "ready".
- `intake.block`: The scheduler keeps a dependent issue `held until landed`, meaning until its prerequisite is on the default branch.
- `provider.fallback`: When a client is unavailable or over budget, `ask a person`. That person chooses what runs next.
- `review.request`: The scheduler requests a review when `checks pass`.
- `review.rework`: The worker that wrote a change fixes findings in the `same worktree`.
- `review.bind`: The code host must count an approval only for the `exact revision` that was reviewed.
- `review.escalate`: After five rounds, a person who has not reviewed the change makes an `independent decision`.
- `merge.approve`: Landing needs a `decision per change`. The guide does not say whose.
- `merge.land`: A person lands a stack `prerequisite first`, then points the next change at the default branch.
- `merge.complete`: The scheduler closes an issue once its work is `on default branch`.

## Scheduler settings

These are the invented settings cited as E2.

- `claim.acquire`: The scheduler takes each claim through an `atomic record`.
- `claim.renew`: The worker sends a `heartbeat`, which moves the claim's expiry to 15 minutes later.
- `claim.release`: The scheduler ends a finished claim when its `change merged`.
- `worktree.create`: The worker starts every attempt from the `default branch`.
- `worktree.remove`: The scheduler deletes a worktree `after landing`, within 10 minutes.
- `provider.select`: The scheduler gives every attempt a `fixed default` client and model.
- `retry.start`: The scheduler makes another attempt as an `automatic` step once the claim is free.
- `retry.stop`: The scheduler stops at an `attempt limit` of three.
- `recovery.detect`: The scheduler treats a `missed heartbeat` as a stall. A claim with an open change is exempt.
- `recovery.release`: The scheduler frees a stalled claim when it `expires`.
- `recovery.restart`: The scheduler reads active claims from a `durable record` when it starts.

## Evidence

| ID | Kind | What it shows | Kept at |
| --- | --- | --- | --- |
| E1 | written policy | The rules in Lantern's fictional team guide. | Team guide, above |
| E2 | configuration | The rules in Lantern's fictional scheduler settings. | Scheduler settings, above |
| E3 | event log | L-1 and L-2 were selected by label. | e01, e04 |
| E4 | event log | A person selected L-3 and overrode the rule that L-2 must land first. | e14, e33 |
| E5 | event log | The scheduler made every claim and logged its fixed default rule as the reason for both client and model. | e02, e05, e15, e30 |
| E6 | event log | Each heartbeat moved the claim's expiry to 15 minutes later. | e02, e05, e07, e08, e09, e15, e18, e30, e35, e36 |
| E7 | event log | L-1 and L-2 started from the default branch. | e03, e06, e31 |
| E8 | event log | L-3 started from C-2. | e16 |
| E9 | file state | At minute 95 all four worktrees remained. The first L-1 worktree held unpushed edits. | This row. The listing is invented. |
| E10 | event log | The scheduler requested each review and logged passing checks as the reason. | e11, e12, e22, e23 |
| E11 | event log | The same attempt pushed a revision from its original worktree, marked as the fix for the finding on C-2. | e06, e13, e17 |
| E12 | code host record | C-2 was approved at c2r2. Merging C-3 produced c2r3, and the code host accepted the older approval for it. | e20, e25, e32 |
| E13 | code host record | A person merged C-3 into C-2, then merged C-2 into the default branch. | e25, e33 |
| E14 | event log | The scheduler closed L-3 and logged the merge of C-3 as the reason, 12 minutes before its work reached the default branch as part of C-2. | e25, e26, e33 |
| E15 | event log | A person checking by hand reported the stall 51 minutes after the last heartbeat. The claim was still held, and they released it. | e09, e28, e29 |
| E16 | event log | The scheduler claimed L-1 again as an automatic retry, and the new attempt used a fresh worktree that inherited nothing from the first. | e03, e29, e30, e31 |

## Intake

### intake.select

**open → eligible.** How does an issue become eligible for work?

Choices: `label or field` `priority query` `assigned by hand`

Look for the issue's history before its first claim.

| View | Owner | Action | Evidence |
| --- | --- | --- | --- |
| Intended | scheduler | label or field | E1 |
| Observed | scheduler | label or field | E3 |
| Observed | person | assigned by hand | E4 |

Notes: The guide does not mention assigning work by hand.

Open question: none

### intake.block

**eligible → held.** What happens to an issue whose prerequisite has not landed?

Choices: `held until landed` `held until reviewed` `started on top` `started regardless`

Look for the start time of a dependent issue against the landing time of its prerequisite.

| View | Owner | Action | Evidence |
| --- | --- | --- | --- |
| Intended | scheduler | held until landed | E1 |
| Observed | person | started on top | E4, E8 |

Notes: The person made the decision. The scheduler and worker then carried it out as usual.

Open question: Would the scheduler have held L-3 if nobody had stepped in?

## Claims

### claim.acquire

**eligible → claimed.** What stops two workers from taking the same issue?

Choices: `atomic record` `comment or label` `single dispatcher` `nothing`

Look for two attempts to claim one issue at once. A window with no collision leaves this unknown.

| View | Owner | Action | Evidence |
| --- | --- | --- | --- |
| Intended | scheduler | atomic record | E2 |
| Observed | scheduler | unknown | E5 |

Notes: Two claims never raced, so the log cannot show whether the record is atomic.

Open question: What happens when two workers claim one fictional issue together in a test project?

### claim.renew

**claimed → claimed.** What keeps a claim alive while work continues?

Choices: `heartbeat` `fixed deadline` `process check` `no renewal`

Look for repeated signals from one attempt, and the claim's expiry before and after each.

| View | Owner | Action | Evidence |
| --- | --- | --- | --- |
| Intended | worker | heartbeat | E2 |
| Observed | worker | heartbeat | E6 |

Notes: none

Open question: none

### claim.release

**claimed → released.** When work finishes normally, what ends the claim?

Choices: `change opened` `change merged` `issue closed` `not released`

Look for the claim record after a finished task. Recovery covers claims that end because a worker stalled.

| View | Owner | Action | Evidence |
| --- | --- | --- | --- |
| Intended | scheduler | change merged | E2 |
| Observed | unknown | unknown | none |

Notes: The log has no release event for L-2 or L-3, which both finished.

Open question: Were those claims released without being logged, or are they still held?

## Worktrees

### worktree.create

**claimed → working.** What does an attempt start from?

Choices: `default branch` `prerequisite branch` `reused worktree` `shared checkout`

Look for the base revision and path recorded when the attempt started.

| View | Owner | Action | Evidence |
| --- | --- | --- | --- |
| Intended | worker | default branch | E2 |
| Observed | worker | default branch | E7 |
| Observed | worker | prerequisite branch | E8 |

Notes: The second behavior follows from starting L-3 early.

Open question: none

### worktree.remove

**landed → cleaned up.** When is a finished worktree removed?

Choices: `after landing` `on a schedule` `by hand` `left in place`

Look for a listing of worktrees taken after a task landed.

| View | Owner | Action | Evidence |
| --- | --- | --- | --- |
| Intended | scheduler | after landing | E2 |
| Observed | unknown | left in place | E9 |

Notes: L-2 and L-3 had been on the default branch for 25 minutes when the listing was taken. The settings allow 10.

Open question: Did the scheduler try to clean up and fail, or never try?

## Provider choice

### provider.select

**claimed → client chosen.** How is the client and model for an attempt chosen?

Choices: `fixed default` `by task type` `by remaining quota` `by hand`

Look for the client recorded on several attempts, including one the default would not suit.

| View | Owner | Action | Evidence |
| --- | --- | --- | --- |
| Intended | scheduler | fixed default | E2 |
| Observed | scheduler | fixed default | E5 |

Notes: none

Open question: none

### provider.fallback

**client unavailable → next step.** What happens when the chosen client is unavailable or over budget?

Choices: `wait` `switch automatically` `ask a person` `fail the attempt`

Look for an attempt that met a limit, and which client ran next.

| View | Owner | Action | Evidence |
| --- | --- | --- | --- |
| Intended | person | ask a person | E1 |
| Observed | unknown | unknown | none |

Notes: No client reached a limit during the window.

Open question: What does the scheduler do when a stub client reports that it is over budget?

## Retry

### retry.start

**attempt ended → claimed.** What starts another attempt at the same issue?

Choices: `automatic` `after a decision` `not retried`

Look for the event between the end of one attempt and the start of the next.

| View | Owner | Action | Evidence |
| --- | --- | --- | --- |
| Intended | scheduler | automatic | E2 |
| Observed | scheduler | automatic | E16 |

Notes: The retry was automatic once the claim was free. Freeing it took a person, which is recorded under recovery.release.

Open question: none

### retry.state

**claimed → working again.** What does the next attempt inherit?

Choices: `same worktree` `fresh worktree` `fresh with earlier work`

Look for the path and base revision of both attempts.

| View | Owner | Action | Evidence |
| --- | --- | --- | --- |
| Intended | no policy | no policy | E1, E2 |
| Observed | worker | fresh worktree | E16 |

Notes: none

Open question: none

### retry.stop

**attempt ended → no more attempts.** What ends the series of attempts?

Choices: `attempt limit` `budget limit` `stopped by hand` `no limit`

Look for an issue that used every attempt it was allowed.

| View | Owner | Action | Evidence |
| --- | --- | --- | --- |
| Intended | scheduler | attempt limit | E2 |
| Observed | unknown | unknown | none |

Notes: The limit is three attempts. L-1 was on its second when observation ended.

Open question: Is the limit enforced after a person releases a claim by hand?

## Review

### review.request

**working → in review.** What starts a review?

Choices: `change opened` `checks pass` `by hand`

Look for the order of the open, check and review request times.

| View | Owner | Action | Evidence |
| --- | --- | --- | --- |
| Intended | scheduler | checks pass | E1 |
| Observed | scheduler | checks pass | E10 |

Notes: none

Open question: none

### review.rework

**in review → working.** Where are review findings fixed?

Choices: `same worktree` `fresh worktree` `in the code host`

Look for the first revision pushed after a finding, and the attempt that pushed it.

| View | Owner | Action | Evidence |
| --- | --- | --- | --- |
| Intended | worker | same worktree | E1 |
| Observed | worker | same worktree | E11 |

Notes: none

Open question: none

### review.bind

**in review → approved.** Which revision does an approval cover?

Choices: `exact revision` `later revisions too` `not recorded`

Look for the approved revision against the revision that landed.

| View | Owner | Action | Evidence |
| --- | --- | --- | --- |
| Intended | code host | exact revision | E1 |
| Observed | code host | later revisions too | E12 |

Notes: The added work had its own approval on C-3. The combined revision had none. C-3 landed at the revision that was approved, which fits either rule.

Open question: Which code host setting let the older approval count?

### review.escalate

**in review → escalated.** What happens when review reaches its limit without agreement?

Choices: `independent decision` `same reviewer continues` `change closed` `waits`

Look for a change that reached the limit, and who decided what came next.

| View | Owner | Action | Evidence |
| --- | --- | --- | --- |
| Intended | person | independent decision | E1 |
| Observed | unknown | unknown | none |

Notes: The guide sets a limit of five rounds. No change needed more than two.

Open question: Who is told when a change reaches the limit?

## Merge

### merge.approve

**approved → authorized.** What gives permission to land?

Choices: `decision per change` `standing permission` `passing checks`

Look for a recorded decision to land. Who pressed merge does not show who allowed it.

| View | Owner | Action | Evidence |
| --- | --- | --- | --- |
| Intended | no policy | decision per change | E1 |
| Observed | unknown | unknown | none |

Notes: The guide asks for a decision on each change but does not say whose. E13 shows who merged, which does not show who gave permission.

Open question: Who may authorize a landing, and where is that recorded?

### merge.land

**authorized → landed.** How does a stacked change reach the default branch?

Choices: `prerequisite first` `through prerequisite` `combined change`

Look for the target branch and time of every merge in the stack.

| View | Owner | Action | Evidence |
| --- | --- | --- | --- |
| Intended | person | prerequisite first | E1 |
| Observed | person | through prerequisite | E13 |

Notes: none

Open question: none

### merge.complete

**landed → done.** When is the issue counted as done?

Choices: `on default branch` `merged anywhere` `by hand`

Look for the issue's closing time against the time its change reached the default branch.

| View | Owner | Action | Evidence |
| --- | --- | --- | --- |
| Intended | scheduler | on default branch | E1 |
| Observed | scheduler | merged anywhere | E14 |

Notes: L-2 closed as it reached the default branch, which fits either rule. L-3 tells them apart.

Open question: none

## Recovery

### recovery.detect

**working → stalled.** How is a stalled worker noticed?

Choices: `missed heartbeat` `process check` `person notices` `not noticed`

Look for the last sign of progress and the first record that something was wrong.

| View | Owner | Action | Evidence |
| --- | --- | --- | --- |
| Intended | scheduler | missed heartbeat | E2 |
| Observed | person | person notices | E15 |

Notes: none

Open question: Did the scheduler miss the silence, or notice it and fail to act?

### recovery.release

**stalled → released.** What ends the claim of a stalled worker?

Choices: `expires` `released by hand` `stays held`

Look for the claim record between the last sign of progress and the next attempt.

| View | Owner | Action | Evidence |
| --- | --- | --- | --- |
| Intended | scheduler | expires | E2 |
| Observed | person | released by hand | E15 |

Notes: The claim outlived its 15 minute limit by 37 minutes.

Open question: Why did the claim not expire at minute 27?

### recovery.fence

**released → fenced.** What stops the old worker from writing after its claim ends?

Choices: `claim is checked` `process stopped` `nothing`

Look for the old process and its writes after the claim ended. Silence leaves this unknown.

| View | Owner | Action | Evidence |
| --- | --- | --- | --- |
| Intended | no policy | no policy | E1, E2 |
| Observed | unknown | unknown | none |

Notes: The first L-1 worker wrote nothing more to the log. Nobody checked whether its process was still running.

Open question: Can the old worker still push after its claim ends?

### recovery.reconcile

**fenced → reconciled.** What happens to unfinished work from the stalled attempt?

Choices: `continued` `saved for inspection` `discarded` `left in place`

Look for unpushed edits and open changes from the old attempt.

| View | Owner | Action | Evidence |
| --- | --- | --- | --- |
| Intended | no policy | no policy | E1, E2 |
| Observed | unknown | left in place | E9 |

Notes: This was the state 31 minutes after the claim was released.

Open question: Did someone keep the edits in w1 on purpose, and are they still needed?

### recovery.restart

**scheduler stopped → running.** How does a restarted scheduler learn what is in progress?

Choices: `durable record` `reads the code host` `by hand` `starts empty`

Look for a restart while at least one claim was active.

| View | Owner | Action | Evidence |
| --- | --- | --- | --- |
| Intended | scheduler | durable record | E2 |
| Observed | unknown | unknown | none |

Notes: The scheduler did not restart during the window.

Open question: Does a restart in a test project keep an active claim?

### recovery.reopen

**done → open.** What happens when landed work proves wrong?

Choices: `same issue reopened` `new issue` `change reverted`

Look for an issue or change that refers back to work already counted as done.

| View | Owner | Action | Evidence |
| --- | --- | --- | --- |
| Intended | unknown | unknown | none |
| Observed | unknown | unknown | none |

Notes: The guide has a page on this, but it has not been read.

Open question: What does that page say, and has any landed issue been reopened?
