# Resume checks during a quota hold

Run this offline simulation from the repository root with Python 3.9+.
The synthetic dispatcher uses a temporary home and passes the hold snapshot
between processes in memory.

```sh
(
  set -eu
  export HOME="$(mktemp -d)"
  trap 'rmdir "$HOME"' EXIT
  export PYTHONNOUSERSITE=1
  python3 -m unittest discover -s examples/replay
  python3 -m unittest discover -s scheduling/resume_gate
  python3 -m scheduling.resume_gate.replay
)
```

## What the replay measures

[The queue](replay.py) has 20 unfinished reviews on one account and one
on a healthy account with the same provider, role and window. A check is
one invocation of the local quota lookup. Both runs apply the same claim
controls. The baseline starts with an empty gate for every claim. The
comparison retains confirmed refusals between checks and scans.

| Minute | Event | Checks per scan | Saved per scan |
| --- | --- | ---: | ---: |
| 0 | First refusal, reset expected at 3 | 2 | 19 |
| 1–2 | First process exits after 1, successor restores before 2 | 1 | 20 |
| 3 | Still exhausted, old reset estimate | 2 | 19 |
| 4 | Still exhausted, reset unknown | 2 | 19 |
| 5–8 | Hold remains valid | 1 | 20 |
| 9 | Revalidation confirms exhaustion until an estimated 14 | 2 | 19 |
| 10–11 | Recovery at 10 clears the hold early | 21 | 0 |

Across 12 scans, 252 baseline checks fall to 56, saving **196 checks**.
The healthy account gets all 12 checks. The replay compares each claim and
its decision in order on every scan. All 21 attempts are eligible on both
scans after recovery. Both runs make zero model calls. These counts give
no estimate of provider calls avoided, spend or production throughput.

## Use in the dispatcher

1. Keep one `Gate` per serialized dispatcher and access boundary. Only
   combine queues and quota evidence the reader may access together.
   This gate handles only `build` and `review`. Keep `light` and `recovery`
   on their existing paths. On every scan, project each unfinished build
   or review into a
   [Claim](gate.py) with its existing [Work](../pressure/gate.py),
   [lease](../../workers/) attempt ID, opaque account and distinct quota
   window ID. Use canonical labels. Change the window ID at rollover even
   if the duration is unchanged. The four-part key uses the pinned provider
   and role from Work. Never share a key across different quota pools.
2. Supply the original [Offer](../quota/planner.py) and current trusted
   `active` and `authorized` decisions. Authorization must cover access,
   the exact assignment and route, subscription and disabled overages.
   Supply `independent=True` for reviews only after verifying independence
   against the revision's authors. Missing decisions use `None`. The gate
   checks these controls before looking up holds. It accepts one matching
   included offer with zero extra cost. It cannot select alternatives.
3. Read the trusted recovery stream before scanning, including during a
   hold. Use the same nondecreasing whole-minute clock throughout. Pass
   authoritative `available` readings in `recoveries`. A report must be
   newer than the matching refusal and no later than the scan. A tied
   timestamp cannot establish order. A recovery only invalidates a hold.
   Each matching claim that passes local controls gets a fresh check
   in that scan unless a new refusal establishes another hold. The gate
   never caches positive results.
4. Supply a local `check(scope)` that returns a [Reading](gate.py) for
   the current minute from the authorized observation source, or `None`
   for missing data. Use the [provider](../../providers/selection.py)
   states `available` and `quota_exhausted`. Attest `authoritative=True`
   only for confirmed observations of the **whole scope**. A task rejection
   cannot establish a shared refusal. Never refresh a timestamp by rereading
   the same observation.

```python
from scheduling.resume_gate.gate import Gate
from scheduling.resume_gate.replay import observation, queue

gate = Gate()
decisions = gate.scan(0, queue(), lambda key: observation(key, 0))
assert sum(d.saved for d in decisions) == 19
state = gate.snapshot()
gate = Gate.restore(state)
```

Each decision retains the original claim. Keep renewing and reconciling
leases independently. Only `eligible` can advance to normal capacity,
ownership and [review](../../review/) checks. No outcome starts work,
approves a change, consumes quota, releases a claim or waives review.
All other reasons pause the claim. Only reuse of a confirmed hold counts
as a saved check.

| Reason | Why the claim waits |
| --- | --- |
| `unknown` | Missing controls or offer, or missing, stale, mismatched or unconfirmed evidence. Exhaustion is unproven. |
| `inactive` | The attempt is no longer active. |
| `denied` | The assignment lacks authorization. |
| `not_independent` | The reviewer fails the independence check. |
| `unsupported_role` | Work has kind `light` or `recovery`. |
| `provider_mismatch` | The offer would change the pinned provider. |
| `included_only` | Billing is outside the included route or extra cost is not exactly zero. |
| `invalid_demand` | The offer lacks a valid unit or positive whole amount. |
| `held` | A confirmed quota refusal applies to this scope. |

A confirmed `held` result has an exclusive `retry_at`. Recheck at the
first scan on or after reset, or after at most five minutes even for a
distant or unknown reset. A fresh refusal with an already elapsed reset
is shared for that minute only. Reuse never extends a deadline. Without
a recovery feed a real recovery can go unnoticed until revalidation.

## Restart limits

Stop the old writer. Save the latest `snapshot()` in dispatcher-controlled
private storage and restore it in the same access domain. The local JSON
contains only the clock and outstanding scoped hold intervals. Reload
current claims and replay any missed recovery notices before scanning.
A missing snapshot means start cold and check again. Discard rejected
snapshots and check again under the current trusted clock. Never infer
availability from missing state. The caller owns authentication, durable
publication, rollback protection and clock consistency. The example has
no concurrent writers, live polling, crash recovery or production adapter.
No shared schema changes are required.
