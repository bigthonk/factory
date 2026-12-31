# Pre-PR worker health

Distinguish an idle queue from workers stuck before their first pull request.
This read-only analyzer joins five signal streams — **assignments**,
**leases**, **progress**, **checks**, and **PRs** — across one or more
authorized repositories, reports age since last useful work against per-stage
baselines, measures blocked slot-hours without double counting, and recommends
the smallest safe intervention.

It runs offline using Python 3.9+ and the standard library only. It never
connects to GitHub, invokes a model, modifies a lease database, or reclaims a
task. All included fixtures are synthetic.

## Run offline

From the repository root:

```sh
python3 -m unittest discover -s examples/replay
python3 -m unittest discover -s metrics/pre_pr
python3 -m metrics.pre_pr
python3 -m metrics.pre_pr --format json
python3 -m metrics.pre_pr --repo demo/beta
python3 -m metrics.pre_pr --minute 70
```

- `python3 -m metrics.pre_pr` replays the synthetic two-repository fixture
  ([fixtures/replay.json](fixtures/replay.json)) at minute 62 and prints a
  Markdown report.
- `--format json` emits the full machine-readable v1 report (per-repository
  summaries, per-slot blocked minutes, per-issue classifications, and explicit
  signal health).
- `--repo OWNER/REPO` restricts the report to a single authorized repository so
  cross-repository records never leak across a single-repo boundary.
- `--minute N` overrides the observation clock to inspect staleness behavior
  (at `--minute 70`, minute-62 observations become stale and every reclaim
  recommendation is suppressed).

Malformed input (unknown keys, duplicate JSON keys, unauthorized repositories,
conflicting event IDs, or events newer than their observation timestamp) exits
with status `2` and prints nothing to stdout.

## Why existing Factory views cannot answer this alone

Existing modules each observe one slice of an issue's lifecycle:

- [`metrics/scorecard`](../scorecard/README.md) and
  [`metrics/timeline`](../timeline/README.md) reconstruct post-hoc delivery
  times from `queued`, `started`, `stopped`, `passed`, `failed`, `review`, and
  `landed` events. They have no lease heartbeats, no pre-PR stage transitions,
  and no unlinked PR discovery.
- [`dashboard/model.py`](../../dashboard/model.py) flags any quiet issue past
  `stale_after` as `delayed`, explicitly noting that it cannot tell a busy
  worker from a stopped worker or a lost event.
- [`workers/leases.py`](../../workers/leases.py) tracks local lease expiry in
  SQLite (`LEASE_MINUTES = 5`), but does not join dispatcher assignments,
  progress stages, checks, or GitHub PRs across repositories.
- [`integrations/github`](../../integrations/github/README.md) reconstructs PR
  associations (`confirmed`, `stated`, `uncertain`) and check verdicts, but
  knows nothing about active worker claims or pre-PR leases.

`metrics/pre_pr` keeps all shared modules and schemas unchanged and consumes
existing interfaces read-only:

- `metrics.scorecard.scorecard.covered_minutes` unions overlapping blocked
  intervals per slot so no slot can be double-counted.
- `dispatcher.plan` validation primitives (`unique`, `integer`) enforce strict
  JSON duplicate-key rejection and nonnegative integer checks, alongside a
  local redacted `require_fields` validator that never echoes repository names
  or raw payloads in stderr diagnostics.
- `metrics/pre_pr/adapters.py` provides read-only adapters from existing
  Factory components into pre-PR streams:
  - `from_leases_db(db_path, repo=..., worker_map=...)` opens a
    `workers.leases.Leases` SQLite database strictly read-only (`mode=ro`)
    inside one explicit read transaction (`BEGIN` / `ROLLBACK`) so `clock` and
    `attempts` are read consistently. Because SQLite stores only the latest
    deadline (`expires`) and never the original claim or completion minute,
    active rows emit `heartbeat` (liveness only, not useful work), `expired`
    rows emit exact `expires`, and `completed`/`cancelled` rows emit
    `time_known: false` so no synthetic stall duration is invented.
  - `from_github_snapshot(snapshot, repo, observed_minute, epoch_iso=...)`
    calls `integrations.github.outcomes.reconstruct(snapshot)` and returns a
    structured dict (`prs`, `checks`, `observed_prs`, `observed_checks`,
    `prs_complete`, `checks_complete`, `incomplete_sources`,
    `unidentified_links`, `reopened_issues`, `unresolved_references`).
    Incomplete pull/issue/event pages yield `prs = None` (never a verified
    empty list), unknown or incomplete check-run pages yield `checks = None`,
    individual head check runs preserve suite identity (`pr-<n>:s<suite>:<name>`)
    so concurrent suites never cancel each other and a failed check never hides
    a still-running check, uncertain mentions and unresolved `closes`/`mentions`
    references are preserved alongside firm links, issues with
    `unidentified_links` or `unidentified_commits` emit `unidentified_link` PR
    records suppressing reclaim, earlier merged PRs on `reopened` issues are
    emitted as historical `closed` PRs so reopened work is never hidden, closed
    unmerged PRs and merges preserve a dated opening separately from the
    terminal event, and entries without an explicit `epoch_iso` mapping carry
    `time_known: false` so repeated polls do not reset useful-work age. When a
    merge cannot be ordered against an assignment or reopening, refresh the
    snapshot with a common epoch before acting.
  - `from_scorecard_events(events, repo=..., worker_map=..., slot_map=...)`
    materializes iterable inputs once (safe for one-shot iterators) and returns
    `(assignments, checks)` validated via `scorecard.collect` and
    `scorecard.score_issue` so completion is emitted only for verified,
    un-reopened acceptances that reached the default branch. Reopened issues
    emit `"reopened"`, and `stopped` events without a preceding `started`
    preserve missing-start status cleanly in the analyzer. Callers assembling
    a pre-PR export from scorecard events alone must explicitly pass
    `leases: None`, `progress: None`, and `prs: None` (with `null` observation
    timestamps) so absent signals remain visible. Both `from_leases_db` and
    `from_scorecard_events` use `attempt-<id>` as the default worker.
    Scorecard event IDs and default
    slots (`slot-<owner/repo>:<attempt>`) include the repository so independent
    exports can be combined. Use `slot_map` for intentionally shared slots.

## Using this from an existing workflow

Before diagnosing quiet issues or reclaiming slots:

1. Collect authorized, point-in-time exports from your dispatcher
   (`assignments`), lease store (`leases`), worker checkpoint/stage telemetry
   (`progress`), local/CI test runner (`checks`), and repository PR list
   (`prs`) on a common integer minute clock.
2. Place all five streams and their per-source (or per-repository) observation
   timestamps into one local v1 JSON export outside this repository. Use
   canonical lowercase `owner/repo#number` issue IDs and opaque worker, slot,
   and attempt labels. Never include transcripts, issue prose, tokens, paths, or
   operator identities.
3. Run `python3 -m metrics.pre_pr /path/to/export.json --minute <now>` (adding
   `--repo <owner/repo>` when scoping to a single repository's access
   boundary).
4. Act only on the recommended smallest safe intervention. Re-collect fresh
   signals and re-run after any action; this tool never mutates state or grants
   authority to reclaim or dispatch.

### Local v1 export format (proposed local extension)

No shared repository schema is modified. The local export object has:

| Field | Required | Meaning |
| --- | --- | --- |
| `version` | yes | Integer `1`. |
| `now_minute` | yes | Nonnegative integer observation clock (overridable via `--minute`). |
| `repos` | yes | Nonempty list of authorized lowercase `owner/repo` names. Events outside this list are rejected. |
| `observed` | yes | Object with all five keys (`assignments`, `leases`, `progress`, `checks`, `prs`). Each value is an integer minute, `null` (missing), `"denied"` (access refused), or a per-repo map covering every repo in `repos`. |
| `assignments` | yes | List of assignment events (`queued`, `reopened`, `assigned`, `reassigned`, `released`, `completed`) or `null` when unavailable. |
| `leases` | yes | List of lease events (`claimed`, `heartbeat`, `expired`, `released`, `completed`, `cancelled`, optional `time_known` boolean defaulting to `true`) or `null`. |
| `progress` | yes | List of worker stage/work events (`stage_entered`, `edit`, `commit`, `build_started`, `build_finished`, `branch_pushed`, `status_ping`) or `null`. |
| `checks` | yes | List of check events (`started`, `passed`, `failed`, `cancelled`, optional `attempt`, `name`, `revision`, `time_known` boolean defaulting to `true`) or `null`. |
| `prs` | yes | List of PR events (`opened`, `updated`, `closed`, `merged`, or `unidentified_link` with `pr: null`) scoped to `repo` (`issue` canonical or `null`, `link_strength` in `confirmed`/`stated`/`uncertain`/`missing`, optional `attempt`, `worker`, `mentions`, `time_known` boolean defaulting to `true`) or `null`. |
| `max_source_age` | no | Maximum fresh source age in minutes (default `5`). |
| `lease_ttl` | no | Default lease duration in minutes when `expires_minute` is omitted (default `workers.leases.LEASE_MINUTES = 5`). |
| `baselines` | no | Optional overrides for per-stage `{"warn_minutes": W, "stall_minutes": S}` (`1 <= W <= S`). |

Exact duplicate events (same `id` and identical typed payload within a stream)
are deduplicated and counted under `deduplicated_events`. Conflicting IDs fail
with exit code `2`.

## Missing data vs negative result vs access denied

Every source distinguishes three states explicitly:

- **Verified negative result (`[]` with fresh `observed` minute):** The source
  was queried inside the freshness window (`0 <= now - observed <= max_source_age`)
  and returned zero matching rows. A repository is certified `idle_queue` only
  when all five sources are fresh and no pre-PR work is open.
- **Missing or stale data (`null`, `age > max_source_age`, or `age < 0` future):**
  Absence of rows proves nothing. Any non-fresh source prevents `idle_queue`
  and yields `signal_degraded`. Missing, stale, or denied `assignments` or
  `leases` marks both total and active blocked slot-hours as lower bounds
  (`>=`), even when zero issue rows are present, and sets
  `blocked_slot_minutes: null` on affected issues. Missing or denied PR history
  makes recovered time unknown at issue, repository and fleet level. Unverified
  recovery intervals are excluded from the total lower bound. Stale or missing signals
  take precedence over acting on cached pre-PR diagnostics.
- **Access denied (`"denied"` in `observed`):** The operator lacks read access
  to that source (globally or for one repository). Any event supplied for a
  denied `(repo, source)` is rejected. Pre-PR issues in that repository
  classify as `signal_unknown` with `check_access_boundary`, while other
  authorized repositories remain unaffected. When `--repo` filters output,
  cross-repository shared-slot conflicts still suppress reclaim without
  disclosing out-of-scope repository names, issue IDs, or deduplication counts.

Lease deadlines that fall inside the observation lag
(`observed_leases < expires_minute <= now_minute`) are marked
`unconfirmed_expiry` rather than `expired`, because a renewal could have
occurred after the lease snapshot was taken.

## Per-stage baselines and classifications

Default baselines compare `age_since_useful_work_minutes` (measured from the
latest useful progress, check, or PR event — `heartbeat` and `status_ping` do
not reset useful work):

| Stage | Warn | Stall |
| --- | --- | --- |
| `intake` | 10m | 20m |
| `investigating` | 25m | 45m |
| `implementing` | 30m | 60m |
| `building` | 40m | 75m |
| `testing` | 30m | 60m |
| `preparing_pr` | 15m | 30m |

When the final assignment is released, the intake wait starts again at
release. The report keeps the last useful work timestamp separate from that wait.

### Classifications and smallest safe interventions

| Classification | Meaning | Smallest safe intervention | Safe to reclaim |
| --- | --- | --- | --- |
| `healthy_active` | Live lease (or freshly assigned) within stage warn baseline | `none` | no |
| `healthy_long_build` | Live lease in a quiet build/test or between warn and stall baselines | `none` | no |
| `queued_fresh` | Unassigned in queue within `intake` stall baseline | `none` | no |
| `pr_opened` | Confirmed or stated open/merged PR exists for the issue | `none` | no |
| `completed` | Issue reached completed state | `none` | no |
| `stalled_intake` | Queued without assignment, or assigned without lease claim, past `intake` baseline | `dispatch_or_unblock_intake` | no |
| `missing_pr_link` | Unlinked or uncertain PR in the same repo matches the issue/attempt | `link_existing_pr` | no |
| `live_stalled` | Lease is still live (or work occurred after lease expiry), but useful work exceeded stage stall baseline | `inspect_live_worker` | **no** |
| `ambiguous_ownership` | Concurrent assignments/leases, worker mismatch, shared-slot collision, unassigned active lease, or ambiguous unlinked PR | `reconcile_ownership` | **no** |
| `signal_unknown` | Missing, stale, future, or access-denied signal blocks a safe decision | `refresh_signals` or `check_access_boundary` | **no** |
| `orphaned_claim` | All 5 signals current (`observed == now_minute`) and covering the latest lease expiry across all attempts on the issue; single open dispatcher assignment whose lease is strictly `expired` with `expires <= observed.leases` (matching `workers.leases.Leases.advance()`); no live, unconfirmed, or conflicting lease, activity at or after expiry (`minute >= lease_ended_at`), or unfinished build/check (tracked by open-execution counts across all attempts and ambiguous attempt-less checks); unambiguous ownership; and no linked, candidate, or unidentified PR | `reclaim_and_requeue` | **yes** |

**Live-task invariant:** `reclaim_and_requeue` is never recommended for any
live lease, premature explicit expiry contradicting a live deadline,
heartbeat/claim after terminal lease event, contradictory terminal lease
sequence, lease predating its assignment, unconfirmed expiry, activity at or
after the expiry boundary (`minute >= lease_ended_at`) on any attempt,
unfinished concurrent build or check (tracked by execution count and
`(name, revision)` across all attempts and ambiguous attempt-less checks),
completed/cancelled/released lease with an open assignment, unassigned expired
lease, unleased worker activity, ambiguous ownership (including cross-repo
shared-slot conflicts from open assignments or live leases under `--repo`),
candidate/mentioned/unidentified PR link, snapshot lagging `now_minute` or any
attempt's expiry horizon, or missing/stale/denied signal. A closed, unmerged
PR can still show work at or after expiry. An undated terminal lease on a
predecessor also prevents reclaiming a replacement. Because analysis is
point-in-time and read-only, `safe_to_reclaim: true` certifies only the
observed snapshot; live reclamation must still revalidate lease state
atomically against the authoritative lease store immediately before acting.

## Blocked slot-hours and no double counting

- Each issue is counted **once** across reassignments, retries, and duplicate
  event redeliveries.
- Blocked intervals are bounded by actual slot occupancy (`>= assigned_at`),
  unioned per slot with `scorecard.covered_minutes`, and partitioned strictly
  without overlap (`total = union(active ∪ recovered)`,
  `recovered = total - active`), so `active + recovered == total` and no slot
  can ever exceed 1.0 blocked slot-hour per wall-clock hour.
- Only an uninterrupted live stall continuing into expiry carries into active
  orphaned-claim time; earlier recovered stalls remain in recovered time.
  Recovered blocked slot-hours preserve historical orphaned claims, stalled
  assigned-intake waits, resolved same-issue and cross-issue slot overlaps
  (regardless of which holder closed first), pre-PR stalls after a PR opens
  without releasing the assignment, and recovered live-stall gaps. Unassigned
  queued items (`stalled_intake` before assignment) hold zero slots and
  contribute `0.00h`.

## Synthetic two-repo fixture worked by hand

The default fixture ([fixtures/replay.json](fixtures/replay.json)) replays nine
issues across `demo/alpha` and `demo/beta` at minute 62 (with one redelivered
`reassigned` event deduplicated):

| Issue | Story | Classification | Age since work | Blocked slot-min | Intervention |
| --- | --- | --- | --- | --- | --- |
| `demo/alpha#10` | Quiet `building` since minute 15 with live heartbeats (last at 61) | `healthy_long_build` | 47m (<= 75m) | 0 | `none` |
| `demo/alpha#11` | Claimed at 2, lease expired at 12, no PR, all signals fresh | `orphaned_claim` | 59m | 50 active (`slot-a2`) | `reclaim_and_requeue` |
| `demo/alpha#12` | Queued at 5, never assigned | `stalled_intake` | 57m (> 20m) | 0 | `dispatch_or_unblock_intake` |
| `demo/alpha#13` | Live heartbeat at 60, stuck in `preparing_pr` since 15 (`status_ping` at 55 ignored) | `live_stalled` | 47m (> 30m) | 17 active (`slot-a3`) | `inspect_live_worker` |
| `demo/alpha#14` | Adjacent task opened PR #41 (`stated`) at 18 and released slot | `pr_opened` | - | 0 | `none` |
| `demo/beta#20` | First attempt expired at 11, reassigned at 41 (`att-b20-2` live, commit at 52) | `healthy_active` | 10m | 0 active + 30 recovered (`slot-b1`) | `none` |
| `demo/beta#21` | Opened unlinked PR #88 at 28 (`attempt: att-b21-1`), lease expired at 32 | `missing_pr_link` | 34m | 30 active (`slot-b3`) | `link_existing_pr` |
| `demo/beta#22` | Concurrent open assignments on `slot-b4` (10) and `slot-b5` (22), both live | `ambiguous_ownership` | 38m | 40 active (`slot-b5`) | `reconcile_ownership` |
| `demo/beta#23` | Queued at 55 within `intake` baseline | `queued_fresh` | 7m (<= 20m) | 0 | `none` |

Totals: **9 issues** (counted once each), **4 stuck pre-PR**, **1 stalled
intake**, **3 healthy pre-PR**, **1 PR opened**, **1 safe to reclaim**
(`demo/alpha#11`). Blocked slot-time: `50 + 17 = 67` min (`1.12h`) in
`demo/alpha` and `30 + 40 + 30 = 100` min (`1.67h`, of which `70` min active
and `30` min recovered) in `demo/beta`; fleet total `167` min (`2.78h`:
`2.28h` active + `0.50h` recovered).

## Limitations

- **Clock alignment:** All five streams must share one integer minute clock.
  Unsynchronized clocks across dispatcher, lease store, and GitHub can skew
  ages or trigger false `future` / `stale` rejections.
- **Silent omissions and mislabeled freshness:** The analyzer trusts supplied
  `observed` timestamps. If an exporter stamps a partial or cached snapshot
  with a fresh minute, missing events look like verified empty results.
- **Unlinked PR matching heuristics:** Unlinked PR matching uses exact
  same-repository `attempt`, `mentions`, or unique `worker` identity. A PR
  opened from an unknown branch/worker with no mention appears only in
  `unmatched_prs` and cannot prevent an orphaned-claim recommendation once the
  lease expires.
- **Multi-issue PRs in GitHub adapter:** `from_github_snapshot` maps a PR that
  firmly closes multiple issues into `mentions` with `issue: null` so no second
  issue is silently dropped; callers that rely on one-PR-to-many-issues closing
  links should inspect those entries explicitly.
- **Stage baselines are static heuristics:** Per-stage warn/stall thresholds do
  not model per-task complexity or host load. Tune `baselines` per repository
  or inspect `live_stalled` tasks before intervening.
- **Read-only scope:** This tool diagnoses and recommends; it never executes
  reclaims, dispatches work, or reconciles GitHub links.
