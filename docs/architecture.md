# How Factory will follow an issue

An issue is the unit of delivery. A worker can restart and a pull request can be replaced without losing the history of the task.

| Boundary | Responsibility |
| --- | --- |
| integrations/github | Read eligible work and associate evidence with issues and revisions |
| dispatcher | Respect dependencies, conflicting paths, budgets and available capacity |
| workers | Isolate attempts, renew ownership and recover from abandoned work |
| providers | Translate a worker request into a client invocation and report usage |
| review | Track findings against a revision and escalate unresolved decisions |
| metrics and dashboard | Reconstruct outcomes from events and show missing observations |
| integrations/exograph | Optionally retrieve and record attributed decisions across sessions |

## Shared starting point

The synthetic [replay](../examples/replay/events.jsonl) uses one JSON object per line. Each event has a unique string `id`, a string `issue`, an integer `minute` since the simulation began and a string `kind`. Events are ordered by minute, with file order breaking ties. This small example has one attempt per issue. Use it as a common input while the production event format is designed. Keep extensions local until consumers agree on a version.

A passing check records evidence. A review limit requests adjudication. Neither grants permission to land a change. The replay observes an explicit landing event and has no ability to merge. Real deployments must set their own trusted approval policy outside issue text and agent output.

## Bringing an existing installation across

1. Inventory behavior by observation. Record which component schedules work, owns retries, authorizes actions and reconciles outcomes. Keep deployment details with the operator.
2. Reproduce each behavior with fictional inputs. Review any extracted code for rights, installation assumptions and private data before publication.
3. Replay the same inputs through each implementation. Compare assignments, review decisions and scorecards. Explain differences before enabling writes.
4. Trial one reversible operation on a disposable project. Keep one active dispatcher and a tested return path. A production switch requires an operator decision.

## Measuring improvement

Count an issue once when its acceptance criteria are verified. Report active work, queue time and review delay separately. Track reopened work and escaped defects over a stated follow-up window. Publish sample size and coverage alongside costs. Keep provider estimates separate from billed spend and leave unknowns visible.
