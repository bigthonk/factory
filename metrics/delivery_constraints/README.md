# Delivery constraints for one cohort

Review backlog and slow CI overlap. Adding their elapsed times double-counts
hours and can push engineering effort toward the wrong constraint. This tool
joins the existing read-only outputs of
[`metrics/check_pressure`](../check_pressure/README.md),
[`metrics/review_yield`](../review_yield/README.md),
[`metrics/timeline`](../timeline/README.md) and
[`metrics/verified`](../verified/README.md) by issue and revision for one
cohort.

It runs offline with Python 3.9+ and the standard library only. It changes no
shared schema, makes no network requests, reads no credentials, and performs
no external actions. All fixture data is **synthetic**.

## Run it

From the repository root:

```sh
python3 -m metrics.delivery_constraints
python3 -m metrics.delivery_constraints --format json
python3 -m metrics.delivery_constraints --aggregate
python3 -m unittest discover -s metrics/delivery_constraints
python3 -m unittest discover -s examples/replay
```

The first command runs the four existing upstream tools on the synthetic
[fixtures](fixtures/) and prints the joined Markdown report. The third strips
all issue, repository, PR, SHA, finding and event identifiers for aggregate
sharing.

You can also run the four upstream tools separately and pass their JSON
outputs directly:

```sh
scratch=$(mktemp -d)
python3 -m metrics.check_pressure.pressure metrics/delivery_constraints/fixtures/check_pressure_jobs.json metrics/delivery_constraints/fixtures/check_pressure_checks.json > "$scratch/cp.json"
python3 -m metrics.review_yield.report metrics/delivery_constraints/fixtures/review_yield_events.jsonl > "$scratch/ry.json"
python3 -m metrics.timeline.timeline metrics/delivery_constraints/fixtures/timeline_events.jsonl --spans metrics/delivery_constraints/fixtures/timeline_spans.jsonl --as-of 90 --format json > "$scratch/tl.json"
python3 -m metrics.verified.report --outcomes metrics/delivery_constraints/fixtures/verified_outcomes.jsonl --log metrics/delivery_constraints/fixtures/verified_log.jsonl --as-of 2026-01-12T01:30:00Z --format json > "$scratch/ver.json"
python3 -m metrics.delivery_constraints \
  --manifest metrics/delivery_constraints/fixtures/cohort.json \
  --check-pressure-output "$scratch/cp.json" \
  --review-yield-output "$scratch/ry.json" \
  --timeline-output "$scratch/tl.json" \
  --verified-output "$scratch/ver.json"
```

When only precomputed outputs are passed (without `--intervals`), the joiner
uses `timeline`'s non-overlapping critical path and stage summaries
(`granularity: "timeline_critical_path_only"`), and marks confidence
accordingly. Passing native inputs (default / `--inputs-dir`) or `--intervals`
enables exact sweep-line partitioning (`granularity: "exact_intervals"`).

Use `--intervals` only with `--timeline-output`. Supply JSONL with one row
per placed timeline span, including review waits derived from events. Use a
unique `id` for each span (`(events)` may repeat), the timeline issue key,
a timeline stage and integer milliseconds relative to the origin after clock
correction. Optional fields are `running`, `revision`, `pr`, `attempt` and
`change`. For example, the following row describes one of the fixture waits.

```json
{"id":"o1-ciq-lint","issue":"overlap-1","stage":"ci_queue","start_ms":600000,"end_ms":900000,"revision":"r1","pr":101}
```

Supply the **whole** placed interval set. The join checks the union for
each stage and the unrecorded time against the original timeline before
clipping to abandonment. Running and completed spans crossing the
abandonment date contribute only through that instant. Later spans count
toward full timeline validation and contribute no active time. Job seconds
and review counts describe the cohort export through its cutoff. Matching
totals cannot prove individual placements are correct. Native mode uses
the same filenames as the fixtures and derives
these intervals directly. Missing sources can be omitted. Check jobs and
checks must be paired, as must verified outcomes and log.

## Synthetic cohort worked by hand

Origin `2026-01-12T00:00:00Z`, cutoff `as_of = 2026-01-12T01:30:00Z` (minute
90). CI spans use a `+1 min` (`60000 ms`) clock offset to exercise clock
alignment.

| Issue | Scenario | Delivery | PRs | Elapsed | Sole wait | Sole work | Parallel | Unrecorded | Earliest blocker | Confidence |
| --- | --- | --- | ---: | ---: | ---: | ---: | ---: | ---: | --- | --- |
| `overlap-1` | CI (`lint` 10-22m, `native` 10-35m) finishes during review (15-45m) | accepted @ 50m | 1 (`101`) | 50m | 20m | 10m | 20m | 0m | `ci_queue` @ 10m | high |
| `late-reset-2` | Round-3 verified late blocker (`f-race`) on `r3` resets CI on `r4` | accepted @ 85m | 1 (`102`) | 85m | 50m | 35m | 0m | 0m | `ci_queue` @ 5m | high |
| `multi-pr-3` | Delivered by PR `103` (0-40m) and PR `104` (20-60m) with 20m overlap | accepted @ 60m | 2 (`103, 104`) | 60m | 17m | 23m | 20m | 0m | `ci_queue` @ 10m | high |
| `abandoned-4` | Failed CI (`native`) + blocker (`f-design`), abandoned @ 45m | censored (`abandoned`) | 1 (`105`) | 45m (+45m post) | 18m | 22m | 0m | 5m | `ci_queue` @ 12m | medium |
| `pending-5` | Still in review @ 90m; missing CI start & missing review yield | censored (`in_progress`) | 1 (`106`) | 60m so far | 40m | 10m | 0m | 10m | `review_wait` @ 50m (gap) | low |

Key reconciled results:

- **Accepted output**: **3 accepted issues** delivered by **4 landed PRs**
  (`101`, `102`, `103`, `104`), matching `verified` (3) and `timeline` (3).
  `multi-pr-3` counts once even though two PRs landed.
- **Censored work**: **2 unresolved issues** (`1` abandoned, `1` in progress).
  Cohort acceptance rate is `3/5 = 60.0%` (95% Wilson CI `[23.1%, 88.2%]`),
  with censoring bounds `[60.0%, 80.0%]` because `pending-5` can still accept
  or be abandoned while `abandoned-4` is terminal (`3/4 = 75.0%` of terminal).
- **Wall-clock reconciliation**:
  - Accepted: `87m sole wait + 68m sole work + 40m parallel + 0m unrecorded = 195m`
    (naive stage sum `240m`; **45m** of double-counting avoided; `25m` of CI+review
    overlap and `20m` of multi-PR overlap exposed separately).
  - Censored active: `58m sole wait + 32m sole work + 0m parallel + 15m unrecorded = 105m`.
  - Grand total: `195m accepted + 105m censored active + 45m post-abandonment = 345m == timeline total`.
- **Late-blocker CI reset**: `late-reset-2` round 3 (`r3`) reports verified
  late blocker `f-race`, obsoleting `r3` CI (`120s` queue, `180s` runner) and
  triggering `r4` reset CI (`240s` queue, `360s` runner, `10m` wall time).

## Use from the existing workflow

1. Keep all four upstream exports and the local cohort manifest inside **one
   authorized access boundary** for the same observation cutoff `as_of`.
   Never mix repositories or reviewer arms with different access scopes.
2. Create a local `cohort.json` (like [fixtures/cohort.json](fixtures/cohort.json))
   with:
   - `cohort_id`: opaque label (no URLs, whitespace, or `..`)
   - `origin`: UTC ISO-8601 timestamp (`YYYY-MM-DDTHH:MM:SSZ`) matching minute
     `0` of `timeline` and `review_yield`
   - `as_of`: cohort cutoff in UTC, on a whole minute for native timelines.
     Set it explicitly unless a check export end, verified report or timeline
     supplies the cutoff. `--as-of` overrides the manifest.
   - `issues`: each cohort issue with its identifiers across the four tools
     (`repository`, `github_issue`, `timeline_issue`, `review_issue`),
     optional explicit `disposition` (`"in_progress"` or `"abandoned"`) and
     `abandoned_at`, and its ordered `revisions` (`revision`, `pr`,
     `head_sha`, optional `span_ids`, `attempts`, `changes`, `review_issue`,
     and `triggered_by_review`).
3. Run `python3 -m metrics.delivery_constraints --manifest <path> --inputs-dir <dir>`
   (or pass the four precomputed `--*-output` files).
4. Keep detailed per-issue JSON/Markdown under the same access controls as the
   underlying exports. Use `--aggregate` to strip identifiers before sharing
   cohort totals, and inspect small cells for disclosure risk before publishing.

Use de-identified opaque labels throughout, including workflow and check
names. The local adapter accepts letters, digits, dots, underscores, slashes,
hash marks, colons and hyphens, starting with a letter or digit, up to 80
characters. Do not put sensitive values into labels. Validation cannot tell
whether a syntactically valid label is confidential. Native check exports
must cover exactly the cohort window, with whole-second UTC timestamps
(`Z` or `+00:00`). Freeze inputs before joining. Native review events,
aligned spans and job timestamps are checked against the cutoff, and verified
delivery applies its own as-of filter. Precomputed review and check outputs
lack complete timing metadata. Confirm their windows at export time.

## Definitions and missing-data rules

- **Non-overlapping partition**: Every millisecond of an issue's window
  `[claim_ms, close_ms]` falls into exactly one bucket: `sole_wait` (one wait
  stage active), `sole_work` (one work stage active), `parallel_cross_stage`
  (two or more distinct stages active at once), or `unrecorded`. Same-stage
  concurrency (e.g. parallel CI jobs) and multi-PR overlap are reported
  separately under `parallel_activity`.
- **Wait attribution bounds**: For each wait stage, `exclusive_ms` is the lower
  bound (only that stage blocking), `binding_ms` adds overlap segments where
  that stage strictly ends latest (leaving exact ties in `binding_tie_ms`),
  `gross_observed_ms` is the stage's full union, and `max_with_unrecorded_ms`
  adds unrecorded time. These describe recorded spans. An omitted parallel
  stage can change exclusivity even when the whole window is covered.
- **Authoritative acceptance**: `verified` determines whether an issue is
  accepted. A landing without standing acceptance evidence (`unverified`) is
  reported as censored (`unverified_landing`), even if `timeline` recorded an
  acceptance event, and the mismatch is surfaced under `reconciliation.discrepancies`.
- **Missing data vs negative result**: Absent upstream sources, omitted finding
  lists, missing job start times, or missing acceptance records produce `null`
  (or `"missing"`/`"unknown"`), never `0` or `false`. When no blocker is
  observed on an issue with coverage gaps, `earliest_blocker.status` is
  `"unknown"` rather than `"none_observed"`.
- **Earliest observable blocker**: Wait starts, pending checks, completed
  failures, eligible review findings or change requests, and explicit
  abandonment are candidates. A wait may overlap another stage. Equal
  timestamps are reported together. Untimed candidates do not establish an
  order. Check `may_be_earlier_unobserved` and `untimed_blockers` in JSON.
- **Coverage**: `observed_*` subtotals retain incomplete observations.
  A stage marked missing has a null gross total even if some spans were
  placed. The naive stage sum, overlap excess and partition use only placed
  spans. The per-stage time attributed to recorded intervals can be zero.
  A present review stream with no matching round records zero rounds for
  that revision. A missing stream leaves the count unknown. Unmapped spans
  can leave multi-PR or revision overlap unknown with an observed minimum.
  An unverified issue that outlasts its timeline reports the remaining gap
  under `post_timeline_to_censor_ms`, outside the measured window.
- **Reset attribution**: An explicit trigger must match an earlier finding
  and round, plus the review event when specified. A link to an earlier
  finding outside the late-blocker definition is flagged as
  `trigger_not_late_blocker`. Without an explicit
  trigger, a following revision on the same PR with CI is labeled
  `inferred_sequence`. Sequence alone cannot prove that a finding caused a
  restart. Job seconds measure resource use separately from elapsed time.
  One reset is observed in the fixtures. The complete cohort count is
  unknown because `pending-5` lacks coverage.
- **Access boundaries**: Opaque identifier validation refuses URLs, path
  traversal, and free-form text. Claims, commands, observed evidence prose,
  and author/reviewer identities are never copied into the output. Invalid
  input exits with status `2` and prints no partial output.

## Limitations

- **Observational, not causal**: Wait bounds and overlap counts show where
  wall-clock time accumulated in one cohort; removing a constraint only helps
  until the next parallel chain or downstream queue becomes binding.
- **Precomputed summary mode**: Without raw spans or `--intervals`, `timeline`
  output exposes only its critical path and per-stage unions. Exclusive wait,
  binding time and exact overlap are unknown. Wait candidates for earliest
  blocker use the critical path alone in this mode. An earlier wait off
  that path can be missed. `stage_overlap_excess_ms`
  measures excess stage time, which can exceed parallel wall time. When
  clipping a summary, only the critical steps can be placed. The remaining
  time is treated as unrecorded for that slice, and stage unions are unknown.
- **Explicit links required**: The joiner never infers issue-to-PR mappings,
  abandonment times, or finding aliases from free text. Unmapped upstream
  records and unmapped revisions are surfaced explicitly rather than guessed.
- **Small cohorts**: Wilson 95% intervals and censoring bounds remain wide for
  small cohorts; `small_sample_warning` flags cohorts under 10 issues or 5
  accepted issues.
