# Why is a build slot idle?

Run from the repository root with Python 3.9 or newer. Both modes read one
authorized local file and write to stdout. Omitting the file uses the same
[synthetic snapshot](sample.json). No accounts, network, dispatch or writes
to issues, workers or shared state are involved.

```sh
python3 -m scheduling.idle
python3 -m scheduling.idle scheduling/idle/sample.json --json
python3 -m unittest discover -s examples/replay
python3 -m unittest discover -s scheduling/idle
```

```text
Minute 60  ready/eligible slot 1.0  starvation 40.0 min (observed rate)
first [pine online, spend included] ready - Preview demo/berry#1
second [oak online, spend included] waiting_on_prerequisite - Finish the prerequisite demo/berry#1
third [elm online, spend denied] spend_denied - Check included-use authorization for this provider
```

The two repositories compete for the first slot. Berry's P0 wins over
Apple's P1. The second slot has no compatible ready work. Starting the P0
would still leave its dependent waiting for verified completion. The third
slot has compute but lacks permission to use included turns.

## Local v1 snapshot

Use the sample as the schema. Supply complete observations from a trusted
source. Authorization, approvals and scopes are inputs, never inferred from
issue text. Keep real snapshots outside the repository.

- `minute` is the fixed simulation clock. `observed` records collection
  minutes. Queue observation covers verified `completed` IDs too. Use
  `null` timestamps to mark missing observations. Missing, future or older
  than three minutes stops the plan for these sources. Quota uses five
  minutes and stops only affected providers. History uncertainty only
  suppresses rate projections. Invalid structure or duplicate JSON keys
  cause exit 2.
- `slots` lists only idle build slots, including unavailable ones. Omit busy
  slots. Each has a fixed provider. `permitted` maps explicitly authorized
  included routes to shared pools. No paid fallback exists. `remaining`
  (turns) and `workers` (free concurrency) are net of prior commitments.
  A null balance means unknown. Each new build must leave `review_reserve`
  turns in its pool. The [quota planner](../quota) holds each accepted
  cost across repositories.
- `pressure` supplies the [gate](../pressure) readings and the remaining
  build capacity after existing occupancy and protected slots. Each build
  also needs one free reviewer. This one-shot gate starts open and applies
  the default high thresholds. Supply zero build slots during any known
  cooldown. No previous gate state is reconstructed.
- `queue` combines repositories. Use stable lowercase `owner/repo#number`
  IDs everywhere. Each build needs explicit approval, compatible providers
  and positive whole turns. `claims` and `prs` each have one row per affected
  issue, including those outside the queue. Combine all active PR scopes
  for that issue. Both lists block duplicates and protect their union of
  [dispatcher paths](../../dispatcher) within each repository. Only completed
  IDs satisfy prerequisites.

## Reading the v1 report

`ages` are signed minutes since observation. `unknowns` explains rejected
sources. `ranking` uses the [unlock planner](../unlock) and dispatcher
priority promotion every four waiting passes. Lower effective priority
numbers win, then longer waits, downstream scores for short waits and
lexical issue ID. All durations are one for scoring. A zero-capacity probe
keeps the full ordering and dependency reasons. The preview recomputes
path holds for long-waiting, otherwise admissible builds blocked by
ownership. Each suggestion also protects its own paths.

Only `slots.*.next` constitutes the proposed plan. The greedy pass picks
the least flexible compatible slot (fewest initial options, then slot ID)
for each issue. It does not maximize throughput. `blocked` shows skipped
candidates that were not taken elsewhere before the slot filled. If no
issue fits, the action targets the fewest recorded blockers, preferring
compatible work then rank on ties. For multiple blockers, resolve one
and preview again. No recommendation confers permission to act.

`ready` lists individual alternatives before new reservations. Each
eligible slot could independently start a one-turn build. Fleet depth
divides distinct ready issues by eligible slots, including slots with no
matching work. Shared limits, provider imbalance and path overlap can leave
slots idle sooner. Unknown capacity suppresses fleet estimates.

`history.events` records verified issue completions in (start, observed].
Identical repeats count once. With at least three distinct completions,
minutes until starvation = distinct ready issues × window minutes /
completions. This assumes steady fleet throughput and no arrivals or new
unlocks. Thin or stale history gives no projected time. A known empty ready
set with eligible slots is already starved. Without eligible slots, time
is unknown. The sample has two ready issues and three completions in
60 minutes. All results are simulated.

## Explain a quiet launch log

After [queue_export](../../integrations/queue_export/), give its unchanged
stdout to both [refill](../refill/) and the stall command. Pair it with
[observations.json](observations.json) collected on the same minute clock.
Supply the current minute independently. This replay runs from the repository
root with a temporary home.

```sh
(
  set -eu
  export HOME="$(mktemp -d)"
  python3 -m integrations.queue_export.example > "$HOME/bundle.json"
  python3 -m integrations.queue_export "$HOME/bundle.json" --minute 60 --audit "$HOME/audit.json" > "$HOME/queue.json"
  python3 -m scheduling.refill "$HOME/queue.json" --minute 60
  python3 -m scheduling.idle.stall "$HOME/queue.json" scheduling/idle/observations.json --minute 60
  python3 -m scheduling.idle.stall "$HOME/queue.json" scheduling/idle/observations.json --minute 60 --json
  python3 -m unittest discover -s scheduling/idle
  rm "$HOME/bundle.json" "$HOME/audit.json" "$HOME/queue.json"
  rmdir "$HOME"
)
```

The simulation reports `healthy_saturation` at minute 60. Apple last started
work 54 minutes ago. Implementation, checks and review still occupy all
three slots. Refill's **ready** counts sum to **45 eligible** (15 Apple,
30 Berry). The JSON report also gives each independent count. These are
inventory measures regardless of available workers. The tests replay
a failed timer, a stale roster, an adjudication hold and the return of
Berry's first slot by Apple.

### Local observations

Only join projects and sources the reader may inspect together. Keep inputs,
the audit and both reports in the same private access boundary outside the
checkout. Use opaque labels. The report includes repository and issue IDs.
The stall command only reads the two named files and prints to stdout.
It has no access to a live timer or worker service and cannot dispatch,
reclaim leases or cancel work.

Use the example's local envelope. For each of the first three sources,
supply `observed` (oldest collection minute), `complete` (boolean) and
`data`. Omit unavailable sources or use `null`. Only use empty collections
after a complete check.

- `intake` records the last observed timer result. A current `false`
  establishes `blocked_intake`, even if other evidence is missing.
- `processes` must cover every configured slot exactly once. Use
  `{"role":"idle"}` for a verified vacancy. Otherwise give the exact
  `project`, dispatcher `issue` and role (`implementation`, `checks`,
  `review` or `adjudication`). Include reserved leases even with no
  running process. Mark `adjudication` only for a verified lease holding
  a slot pending a decision. The export must corroborate ownership, but
  folds leases and PRs together. Check the authorized audit and lease
  records when preparing the roster. A claim alone cannot identify a
  running process, a held slot or a lease's expiry.
- `capacity` adds `home` and explicitly allowed `borrowers` to each
  configured slot. Supply the idle planner's existing `pressure`,
  `permitted` and `pools` inputs net of commitments. Include all current
  admission limits in these inputs. Dispatcher capacity is not a live
  process count. Each project's `routes` entry asserts that **all** its
  eligible work has the listed approved providers and turn cost. Use
  `[]` for no allowed providers and a null entry if this uniform policy
  cannot be established.
- `history` uses refill's optional inclusive event window. Only `started`
  events count as assignments. The latest minute includes retries. Use
  null history for incomplete logs. A null latest assignment means unknown
  when `history.problem` is set, otherwise no start in that window. This
  evidence does not decide capacity.

### Interpreting the snapshot

Missing, incomplete, future or over-three-minute-old observations prevent
a fleet diagnosis (`stale_snapshot`). Check `unknowns` for gaps. History
only affects assignment evidence. Unknown inventory gives a null total.
A full roster with any adjudication holds reports `awaiting_adjudication`.

For each verified vacancy, the command passes one independent issue per
authorized project to the existing idle planner. Refill already checks
approval, claims, prerequisites, scope and budget. The home project has
first refusal. Otherwise `options` lists qualifying borrowers and a
witness issue for each. At least one fit gives `unused_eligible_capacity`.
Each probe considers **one** slot in isolation. Options may share work,
budget, reviewers and quota, so never add them together as a plan.
A missing or stale quota (five-minute limit) makes affected options null.
A known fit elsewhere remains visible. With no fits or gaps the result is
`no_eligible_capacity`. Inspect each slot's reason. An unassessed idle
slot has no options field. Valid reports exit 0. Read or validation errors
exit 2. Supplied payloads are validated even during saturation and with
incomplete coverage. Only current, known inventory can establish a claim
mismatch.

This is a point-in-time explanation. Silent omissions, races, inaccurate
attestations and changes since collection cannot be ruled out. Refresh
all observations together before drawing conclusions about a coordinator.
