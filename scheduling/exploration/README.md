# Interruptible exploration

Run from the repository root with Python 3.9 or newer. The replay uses a
synthetic clock, in-memory checkpoints and a fresh temporary budget ledger.
It never starts a provider, opens a connection or changes deployment settings.

```sh
(
  set -e
  export HOME="$(mktemp -d)"
  trap 'rmdir "$HOME"' EXIT
  python3 -m unittest discover -s examples/replay
  python3 -m unittest discover -s scheduling/exploration
  python3 -m scheduling.exploration
  python3 -m scheduling.exploration.guarded
)
```

## Replay

The same priority build needs the only general slot 15 seconds into minute
297. It consumes one outside token. Two threads compete for the same
investigation. Only one starts when enabled. The first step writes a decision
and loses the acknowledgement. The second retries the same key in a disposable
set. Each step reserves three tokens, then charges one per lookup and one
per insertion. The set is idempotent by construction, so the observed single
save refutes duplication **in this fixture**. A store that permits duplicate
saves is outside this scheduling example.

| Simulated policy | Unused 5h tokens at first and second close | Priority wait | Additional paid cost | Completed experiments |
| --- | --- | --- | --- | --- |
| off | 11, 12 | 0 s | 0 cents | 0 |
| spare-only | 9, 11 | 45 s | 0 cents | 1 |

The balances include reserves. We assume no outside use after the final
reading in each window. The build starts immediately when off. With exploration
it waits for the checkpoint at minute 298. The measured outside draw at 299
projects too much weekly demand for a retry. At 300 the confirmed five-hour
refill has no measured rate yet. Two flat readings near the next expiry let
the retry run at 597. Separate trials deny an idle host with exhausted
allowance, expiring allowance with saturated review and a paid-only route
with cash enabled, both before and after allowance exhaustion. The replay
checks priority admission through the pressure gate at arrival or release.
Cost sums cash and credit commitments across all trials, excluding fixed
subscription fees. No live latency, billing or forecast accuracy was measured.

## Using the local dispatcher

See [the runner](__main__.py) and [candidate](candidate.json). All interfaces
here are local. The wrapper keeps the v1 investigation request from #110
intact. Only the illustrated test and outcome rules are registered.
Question, refs, hypotheses and novelty text are inert. No reference is
dereferenced. Keep approval, project access, path conflicts, provider choice
and upstream ownership checks in the trusted workflow.

1. Create **one** `Scheduler` per simulation with a fresh ledger file.
   Pass explicit included provider-to-pool mappings, local project and pool
   worker caps, a global [pressure policy](../pressure), a trusted
   [budget policy](../../providers/budget) and allocations keyed by
   `(project, provider)`. Omitted pairs are off. An enabled allocation
   authorizes this local test only. It sets a named allowance grant,
   concurrent workers, total tokens and total worker-seconds across all
   attempts in the simulation. These ceilings survive quota resets.
2. Before offers, call `begin(minute, host, snapshots, priority=...,
   reservations=...)` once per increasing simulation minute. Supply a current
   pressure snapshot of **outside** work and claims, an explicit priority
   flag and outstanding outside token holds per pool as of the same minute
   (include zero). Use distinct outside work keys, leaving `explore-N` for
   local attempts. Supply complete [runway](../runway) observations for both
   five-hour and weekly limits in tokens, net of outside usage only. Trusted
   sources must separate already charged usage from outstanding reservations.
   Missing, conflicting, future or stale evidence blocks admission. Quota
   readings may be up to five minutes old. Unconfigured pools are ignored.
   A provider mismatch on a configured allowance invalidates the batch.
   Malformed inputs can raise.
3. Offer authorized backlog via `claim(minute, project, provider, json_text)`.
   Use a stable globally unique request ID and identical candidate on retries.
   Each successful claim holds one host build slot, provider capacity,
   the full estimate and 60 worker-seconds. The per-request stop condition
   caps cumulative active time and tokens, alongside `max_attempts`. Waiting
   consumes neither. Each step needs its full estimate available up front.
4. Call `demand(second)` on a priority arrival within the minute to freeze
   new admissions. It reports seconds until all local slots are available,
   at most 60. At the next `begin`, each slice finishes at its original
   minute boundary before polling again. Even if idle minutes are skipped,
   a slice never extends into them. Supply `priority=True` while committed
   work needs precedence. Re-offer a checkpoint only after demand clears.
   Advance once more to settle the last slice. Inspect `history` for actual
   debits and outcomes. A checkpoint, exhausted attempt limit or unknown
   capacity supplies no negative experimental result.

Spare-only proposals use approved regression backlog in the
[quota planner](../quota) via Runway. Either reset must be within three
minutes. Both windows must cover the maximum after forecast outside demand,
local usage, active holds, priority and review margins and other reserved
allocations. Reserved mode earmarks its token ceiling within the pool and
grant. It can start earlier without a burn forecast, subject to verified
balances, both margins, outstanding reservations, pressure and priority
vetoes. It guarantees no host slot. Size all earmarks together to fit each
pool window above reserves and within each shared grant. Oversubscribed
earmarks can block one another throughout the simulation. Check each
reserved route before allocating. The provider must have subscription
access, the route and allowance grant must list each other, and the grant
and per-attempt maximum must cover the estimate. A missing or ineligible
route, expired grant or undersized limit can strand an earmark even when
the ledger refuses every claim. The scheduler stops protecting an earmark
when the allocation lacks workers, a full worker-minute or the two tokens
required for a step.

The ledger checks subscription access,
grant eligibility, expiry, amount and attempt maximum on reserve and start.
There is no metered fallback.

## Repeat-guarded planning entry point

Use `Scheduler.plan(minute, project, provider, proposal, *, replication=False,
approval=None)` (with [guarded.py](guarded.py)) to apply the
[repeat guard](../../experiments/repeat_guard) before checking or reserving
spare or earmarked capacity. Exploration remains off by default when
`allocations` is omitted or empty, and `plan` never launches jobs.

1. Construct a `Proposal` from `experiments.repeat_guard.guard` carrying the
   authorized `project`, unchanged v1 candidate JSON, explicit
   `hypothesis_id`, `model_version`, `fixture_revision` and complete
   `evidence_revisions`. Pass optional prior per-project history via
   `Scheduler(..., history={project: [...]})` (use `[]` only for known empty
   history and `None` for unavailable history; when an explicit `history`
   mapping is provided, omitted projects fail closed as unavailable). Record
   external missing observations (such as `"outage"` or `None`) with
   `record_trial(project, trial)`.
2. For a new commission, `plan` runs `assess` under the scheduler lock before
   touching quota, pressure, host slots, allocation ceilings or the budget
   ledger. `PlanDecision` and `Reservation` carry the explicit
   `ExperimentIdentity` (`project`, `request_id`, `hypothesis_id`,
   `model_version`, `fixture_revision`, immutable `evidence_revisions`) and
   separate dispositions:
   - `new`: first trial for `(project, hypothesis_id)`.
   - `changed_condition`: one follow-up after a measured baseline when
     `model_version`, `fixture_revision` or `evidence_revisions` changes.
   - `independent_replication`: `replication=True` paired with a scoped
     `ReplicationApproval` bound to the exact project, request ID, hypothesis,
     model/fixture versions, evidence revisions and canonical candidate
     (including resource estimates, `max_attempts` and stop conditions) over
     prior measured inputs with a fresh request ID.
   - `replication_review`: `replication=True` when no approval is supplied
     (`approval=None`) and proposal/history integrity checks pass (including
     against an empty history); held for human review with zero capacity
     reserved.
   - `equivalent`: duplicate of already-measured inputs; rejected before
     reserving capacity so eligible replications or other projects are not
     starved.
   - `missing_evidence`: unavailable history (`None`), incomplete evidence
     revisions, or a prior trial without a measurement (`pending`,
     `checkpoint`, `outage`, `None`) when no matching measurement exists for
     the same material inputs; held for review and never treated as a negative
     result (`refuted`). Consistent with `experiments/repeat_guard`, if a
     matching measurement (`refuted` or `supported`) already exists for the
     same inputs alongside an unmeasured trial, the matching measurement takes
     precedence and returns `equivalent`.
   - `review`: other guard holds, including a supplied `ReplicationApproval`
     (`approval` is not `None`) that does not match project, metadata or
     canonical candidate, or a supplied matching `ReplicationApproval` with no
     prior measured inputs or a non-fresh request ID; malformed imported
     history; project mismatch; repeat limit exceeded; conflicting
     measurements without replication approval; reused request ID across
     hypotheses; changed scope; or inconsistent history.
   - `off`: route disabled (default).
3. On reservation and resume, `active_reservations` and settled `reservations`
   (as well as guarded rows in `history`) retain the full identity,
   `evidence_revisions`, original `commission_disposition`, per-slice
   `disposition` (`new`/`changed_condition`/`independent_replication` on first
   slice, `resume` on checkpoint continuation) and `outcome`. Re-offering a
   checkpointed request resumes only when project, route, canonical candidate,
   identity, evidence revisions, replication flag and approval match and no
   external outage or conflicting completion was recorded. Priority arrivals
   and `priority=True` continue to block admission before capacity reservation.
4. Keep raw `claim` and guarded `plan` separate per request ID; mixing them on
   the same ID returns `request changed`. Raw `claim` calls do not populate
   guard history because they lack hypothesis and revision metadata: before
   switching an experiment or project from raw `claim` to guarded `plan`,
   backfill prior raw `history` rows with their trusted `Proposal` metadata via
   `Scheduler(..., history={...})` or `record_trial(project, Trial(proposal,
   row["outcome"]))` so measured work is not recommissioned under a new ID.
   Request IDs remain globally unique across local reservations, imported
   history and recorded trials within one `Scheduler` instance (raw `claim`
   also refuses request IDs registered via imported history or `record_trial`,
   as well as local raw checkpoints superseded by an externally recorded
   completion or outage). Imported history filters valid foreign-project
   entries, quarantines malformed or nested-invalid entries without retaining
   them, and returns `None` from `project_history` when a project's imported
   history was corrupt so re-importing an exported snapshot continues to fail
   closed rather than appearing empty. `record_trial` rejects malformed
   entries and enforces project boundaries without leaking foreign metadata or
   active-reservation state.

Limitations of the guarded composition match both components: it is an offline
single-process simulation that neither launches jobs nor persists checkpoints
across process restarts. Starting a fresh `Scheduler` with an external
`checkpoint` trial (and no matching prior measurement for the same inputs)
refuses to re-run from scratch (`missing_evidence`) rather than risking a
duplicate debit. Upstream trusted workflows still own access control, operator
approval issuance, alias detection, revision authenticity and durable history
storage across runs.

This is a single-process simulation for concurrent worker threads. Only
the dispatcher advances time. The lock spans all admissions and reconciliation.
Planner settlement accepts only whole offers, so the dispatcher replaces
each maximum with its actual debit under unchanged observations before
moving the clock. A new simulation loses attempt history. There is no crash
recovery, cross-process coordination, real worker interruption or automatic
integration with investigation intake. Discard the trial on storage errors.
