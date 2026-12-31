# Resume an exploration trial

Run from the repository root on Linux with Python 3.9+ and Git on
`os.defpath`. The example and tests use temporary homes, synthetic inputs,
standalone Git repositories and disposable ledgers. They run offline.

```sh
(
  set -eu
  export HOME="$(mktemp -d)"
  trap 'rmdir "$HOME"' EXIT
  python3 -m unittest discover -s examples/replay
  python3 -m unittest discover -s scheduling/exploration
  python3 -m unittest discover -s workers/checkpoints
  python3 -m unittest discover -s experiments/resume_accounting
  python3 -m experiments.resume_accounting
)
```

[The example](__main__.py) compares one continuous dispatcher with a new
scheduler, ledger and lease client at **every** boundary, including while a
slice is reserved and after the final notification. It checks that the two
reports agree. The tests also check the individual balances.

| Minute | Observation and decision | Measured + held tokens | Free 5h / week |
| --- | --- | --- | --- |
| 297 | Start the first slice. Priority arrives 15 seconds later. | 0 + 3 | 9 / 27 |
| 298 | Settle the slice and admit priority after 45 seconds. | 2 + 0 | 10 / 28 |
| 299 | The allocation drops to four. Two spent plus three requested no longer fit. | 2 + 0 | 9 / 27 |
| 300 | The short window refills. Its demand rate is unknown. | 2 + 0 | 12 / 27 |
| 301 | A reserved allocation of five covers the retry. | 2 + 3 | 9 / 24 |
| 302–303 | Settle one token and process repeated completion events. | 3 + 0 | 11 / 26 |

Free here means Runway's balance after local usage and holds, before
outside holds, forecasts and protected margins. The priority build holds
one outside token at 298 and uses it by 299. Both arms spend 120 worker-seconds
and zero additional cents. Retrying the synthetic save leaves one copy,
so the claim that the retry duplicates the decision is refuted once.

## Use with the existing workflow

1. After trusted project, access, ownership and path checks, provision a
   private [lease root](../../workers/checkpoints) and clean standalone
   checkout as in `workspace()`. Use one root, active lease, dispatcher,
   candidate and route per trial. The caller advances the lease clock and
   renews ownership. The replay never resolves candidate references.
2. Use `with trial(leases, attempt, create=True) as run` once. The default
   [candidate](../../scheduling/exploration/candidate.json) allows two
   attempts, five tokens and 120 seconds. The fixed subscription grant
   supplies five tokens. The paid-only test enables a fictional cash route
   and verifies the scheduler refuses it. No client starts.
3. Call `run.advance(tick)` once per increasing simulation minute.
   [Tick](replay.py) supplies the current trusted allocation mode and
   cumulative token and second ceilings, priority flag, outside holds and
   both outside-only allowance balances. Supply the absolute short reset
   minute. The weekly reset is fixed at 10080. Use `None` for unknown
   balances or holds. Set `offer=False` to observe without offering work.
   An optional arrival is an offset of 0–59 seconds after the offer.
   Observe the very next boundary for a waiting build. The pressure gate
   measures time to admission and releases the synthetic build immediately.
4. Stop the old writer. Reopen with `trial(leases, attempt)` and the same
   optional `text` and `paid_only` arguments. Inspect `run.report()` after an
   ambiguous save. The last committed tick is already applied. Advance with
   **fresh** controls and readings to settle a held slice and decide the
   next offer. The original estimate must fit again after actual debits,
   even after a reset. Switching to off blocks new starts while preserving
   earlier charges.
5. Supply a tuple of trial-local scheduler attempt IDs in `completions`.
   Only a matching terminal history entry can produce the single disposition.
   Early, unknown and duplicate notifications have no effect. An empty
   disposition list means no confirmed result. Missing capacity, a checkpoint
   and an exhausted retry limit provide no evidence against the hypothesis.

## Persistence and limits

The [scheduler](../../scheduling/exploration) keeps its planner and jobs
in memory. Each update writes a private JSON companion under `accounting/`
in the lease root. It records the request ID, canonical candidate digest
(including hypotheses and stop rules), route, inputs, decisions, measured
work, holds and result. A completed step label in the existing checkpoint
identifies that journal by the first 32 hex digits of its SHA-256 digest.
The versioned checkpoint save publishes the pointer after the file and
directory are flushed. Interrupted or stale saves can leave unused files.
Dispose of them with the root. No shared format changes are required.

On a reusable handoff, the adapter replays historical ticks through the
original scheduler in a fresh scratch ledger and compares the reconstructed
record with the published digest. Prior offers reproduce only local
simulation state. Each new offer uses the latest allocation and the
scheduler's current quota, grant, pressure and request checks. Missing,
damaged, expired or invalidated state stops recovery. Discard a failed
handle and reopen the current checkpoint. If it cannot be verified, stop
the trial without inferring spare capacity or a result.

This is a small deterministic replay with a fixed host, one pending priority
build and one registered test. Full snapshots take quadratic space over
many ticks. Keep the repository, lease storage and inputs under trusted
dispatcher control. The digest detects mismatches and offers no protection
against a writer replacing both records. There is no cross-lease migration,
live interruption, external result delivery, billing reconciliation or
production crash guarantee.
