# Can this scheduler finish the approved test?

Run from the repository root with Python 3.9 or newer. The replay uses
synthetic clocks, disposable ledgers and no network or provider clients.

```sh
(
  set -eu
  export HOME="$(mktemp -d)" PYTHONDONTWRITEBYTECODE=1
  trap 'rmdir "$HOME"' EXIT
  python3 -m unittest discover -s examples/replay
  python3 -m unittest discover -s scheduling/exploration
  python3 -m unittest discover -s experiments/proposal_intake
  python3 -m unittest discover -s experiments/repeat_guard
  python3 -m unittest discover -s scheduling/exploration/compatibility -v
  python3 -m scheduling.exploration.compatibility
)
```

| Offer | Decision | Settled attempts | Tokens | Worker-seconds |
| --- | --- | ---: | ---: | ---: |
| [Public request](../../../experiments/proposal_intake/retry.json) | Needs two attempts and room for four tokens. Has one attempt and two tokens. | 0 | 0 | 0 |
| [Separate scheduler control](../candidate.json) | Fits exactly. Checkpoint, then `refuted` in this set fixture. | 2 | 3 | 120 |
| Control at grant expiry | Denied before claim | 0 | 0 | 0 |
| Control interrupted by priority work | Checkpoint only. Grant expires before resume. | 1 | 2 | 60 |

## Before each claim

1. Follow [proposal intake](../../../experiments/proposal_intake) with the
   reviewed premise, fresh executor-readable sources and trusted policy.
   Check destination access, approval, ownership and conflicts independently.
   For new work pass the unmodified candidate envelope through the
   [repeat guard](../../../experiments/repeat_guard) with complete project
   history. See `public_offer` in [the replay](__main__.py). Its empty
   history is known only for that fresh trial. The control is independently
   approved for Quill. It never replaces the public request.
2. After [Scheduler.begin](../README.md), call
   `check(trial, route, envelope, policy=policy, budget_json=budget)` from
   [preflight.py](preflight.py). Supply the trusted (project, provider)
   tuple, executor intake policy and the **same fixed budget JSON** used to
   configure the scheduler. Keep the complete inputs and reports inside the
   authorized audience. An envelope alone cannot establish source access.
   The checker never resolves references or executes proposal text.
3. Only `compatible` can proceed to
   `trial.claim(trial.now, *route, envelope)` with the same inputs.
   Check each named `shortfalls` entry against `remaining` for an
   incompatible plan. Withhold on every other status, including missing
   input, an invalid envelope, denial, running or completed work.
   Use one serial dispatcher. On resume revalidate access and ownership,
   settle via `begin`, and check the identical candidate on its original
   route against the new clock and balances. A checkpoint belongs to the
   same investigation.
4. Inspect settled scheduler history for measurements. Intake, repeat
   checks, planning, waiting and settlement add no experiment attempts.
   Only a completed retry can supply a verdict. Missing observations,
   interruptions, expiry and incompatibility yield none.

## What the check measures

The checker follows [Investigation.step](../scheduler.py) on a disposable
copy from the current checkpoint until the first terminal state. Each step
requires one claim. The copy has no ledger, capacity or history and its
outcome is discarded. This works only for the deterministic, in-memory
test registered by the [candidate parser](../candidate.py). The probe
stops after the v1 maximum of 100 steps even if no result is reachable.

For the public offer, six minutes of request time cannot extend one
attempt. The first write uses two tokens and the retry must reserve its
full two again. The control instead needs a peak of five (two used plus
three held). It actually settles two plus one. A resume needs only the
remaining step. Waiting consumes grant lifetime but no worker-seconds.
Finishing exactly at grant expiry fits.

Compatibility assumes immediate consecutive slices. It checks request,
policy, allocation and grant limits. Dynamic pressure, priority, other
earmarks, outside holds, quota readings and resets still belong to the
scheduler at each claim. A compatible plan can be deferred. This local
adapter cannot authenticate inputs, detect all budget reconfiguration
(the ledger summary omits the exact expiry and route rules), prevent
races, recover after restart or predict live runtime or billing. Discard
the simulation on configuration changes or storage errors.
