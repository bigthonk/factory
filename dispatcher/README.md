# Plan assignments in a dry run

`plan.py` reads one snapshot of the queue and prints which issues could start now, and why each of the others waits. It launches nothing. All data here is synthetic.

With Python 3.9 or newer, run from the repository root

```sh
python3 dispatcher/plan.py
python3 dispatcher/plan.py path/to/snapshot.json
python3 dispatcher/fairness.py
python3 -m unittest discover -s dispatcher
```

## A blocked priority does not stop the queue

In [queue.json](queue.json), four slots and 20 budget units are available. `payments-api` is active and takes one slot.

| Issue | Priority | Result |
| --- | --- | --- |
| checkout | 0 | Waits for `payments-api` to complete |
| load-test | 1 | Costs 40, over budget |
| refunds | 1 | Reads a file under `payments`, which the active claim writes |
| **search** | 1 | **Assigned** |
| api-guide | 2 | Writes under `docs/api`, which `payments-api` and `search` read |
| export, import | 2 | Require each other |
| **icons** | 2 | **Assigned** |
| mobile | 2 | Requires `design-tokens`, which is not in the snapshot |
| web-theme | 2 | Writes `web`, which contains the `web/icons` directory just assigned |
| **changelog** | 3 | **Assigned**. It also reads `docs/api`, and shared reads are safe |
| typos | 3 | No slot left |

## Snapshot

| Field | Meaning |
| --- | --- |
| `capacity` | Total worker slots. Each active claim uses one |
| `budget_remaining` | Units free for new work, after subtracting spend and the cost of active claims. `null` means no limit |
| `completed` | Issues whose work is verified. Only these satisfy a prerequisite. They cannot also be queued or claimed |
| `claims` | Active work, each with `issue`, `reads` and `writes` |
| `tasks` | Queued work, described below |
| `patience` | Optional, default 4. See fairness |

Each task has `issue`, `priority` (0 is most urgent), `requires`, `reads`, `writes`, `estimate` (an integer in the budget's unit, or `null` if unknown) and an optional `waited` count, default 0. A limited budget defers a task with an unknown estimate.

Scopes are plain paths relative to one repository. A path covers itself and everything beneath it, and `.` covers the whole repository. Two issues collide when either writes something the other reads or writes. Matching compares whole path components exactly, including case and Unicode form, so `src/a` and `src/ab` are separate. Symbolic links are not resolved. While an issue is claimed, the scopes in its claim are the ones that count, even if its queued task lists others. Absolute paths, drive prefixes such as `C:`, `..`, backslashes, NUL characters, the pattern characters `*?[]{}` and whitespace at either end of a path are rejected. For a file whose real name needs one of these, declare its parent directory.

Malformed input fails with exit code 2 and no plan. Missing, misspelled or repeated fields are errors, because guessing could hide a collision or remove a limit.

## Plan

The planner takes tasks in order and assigns each one that is ready and fits beside the claims and earlier assignments. The order is effective priority, then longest wait, then issue name. The same snapshot always gives the same plan, whatever order its rows are in.

This fills the available room without searching for the largest possible set. One broad urgent task can take the place of several small ones.

Every deferred task has a list of reasons, each with a `code`, related `issues` and a `message`.

| Code | Meaning |
| --- | --- |
| `already_claimed` | A worker holds this issue |
| `cycle`, `missing_prerequisite`, `waiting_on_prerequisite` | The task is not ready |
| `conflicts_with_claim`, `conflicts_with_assignment` | Its scope collides with active or newly assigned work |
| `held_for_waiting_task` | Its scope collides with a task that has waited too long |
| `no_capacity`, `over_budget`, `unknown_estimate` | A slot or budget is lacking |

Scope, capacity and budget are checked only once a task is ready.

## Fairness across passes

The planner keeps no state. After each real scheduling pass, copy `next_waited` into that task's `waited`. The count rises when a ready task is deferred. It stays the same while a task waits for prerequisites or is already claimed. Repeating a preview without saving the count changes nothing.

1. Every `patience` passes waited raises a task by one priority level, up to level 0. There, the longest wait goes first, ahead of newly arrived P0 work.
2. After `patience` passes, a deferred task also holds its paths. Lower-ranked tasks that collide with it wait, so active work in those paths can drain. Unrelated tasks still proceed. Under a limited budget, a task that costs more than the whole `budget_remaining` or has an unknown estimate holds nothing.

`fairness.py` shows why both rules matter. A P2 task writes all of `service/` while a new P0 fix arrives there on every pass. With the default patience, it reaches level 0 after eight deferrals, holds back new fixes on pass 9 and starts on pass 10. With `--patience 1000`, it never starts in the 60 passes the test runs.

These rules prevent starvation only in a steady setting. A task that stays ready eventually starts when

- `patience` stays fixed, and every queued task keeps its declared fields, except for the saved `waited` count
- new and requeued tasks enter with `waited` at 0, and new claims come only from the plan
- every claim ends and keeps its planned scopes until then, and slots keep opening
- each pass has enough budget for this task and those ranked ahead of it

The fields of other tasks matter because a task that keeps moving can hold paths forever without starting. Take three slots, no budget limit and the default patience. P0 tasks A and B have waited 5 and 4 passes, and both write `shared`. A claim on `x` is active. New P0 jobs arrive one per pass, writing `y`, then `x`, then `y` and so on, and every assignment is claimed for the next pass only.

| A writes | Result |
| --- | --- |
| `shared` and the path claimed at that moment, so `x`, `y`, `x` and so on | A never starts, and B gets `held_for_waiting_task` on every pass |
| `shared` and `x` throughout | A starts on pass 2 and B on pass 4 |

The planner cannot fix an abandoned claim or an estimate that never fits. A high `next_waited` makes those cases visible.

## Limits and proposed extensions

The planner trusts declared scopes and does not check what a worker edits. Keep a claim until its change lands or is abandoned, since unmerged work can still collide. A real dispatcher must also claim issues atomically, because the queue can change after the snapshot.

The starter replay events have no scheduling fields. This snapshot format stays local. If consumers agree on a shared version, a `planned` event could carry one result, such as

```json
{"id":"p1","minute":7,"issue":"checkout","kind":"planned","assigned":false,"reasons":["waiting_on_prerequisite"]}
```

A consumer would be expected to show `checkout` as deferred at minute 7 and leave its work state unchanged. The current replay rejects this event kind, so adopting it needs a separate change.
