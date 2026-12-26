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
