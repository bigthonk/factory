# Do observed read costs preserve predicted reuse savings?

In [#466](residual.md), three declared reads cost two tokens and 30
worker-seconds and beat the immediate shared trial (three tokens, 120
worker-seconds, 45 s priority wait). When retained per-read observations
include status, permission, provenance, failed or repeated requests, a
copy requiring extra reads spends all 11 exploration tokens and encroaches
on priority's protected minute. The recommended option flips to the
immediate shared trial.

Run this offline synthetic comparison from the repository root with Python
3.9 or newer. Only temporary directories and disposable ledgers are used.

```sh
(set -eu
export HOME="$(mktemp -d)" PYTHONNOUSERSITE=1 PYTHONDONTWRITEBYTECODE=1
export TMPDIR="$HOME"
trap 'rmdir "$HOME"' EXIT
python3 -m unittest discover -s examples/replay
python3 -m unittest discover -s experiments/capacity_shadow
python3 -m unittest discover -s scheduling/exploration/portfolio_replay
python3 -m experiments.capacity_shadow.observed
)
```

## Results at six minutes

All five scenarios keep the same frozen three-question portfolio (`edit`,
`review`, `audit`), independent grants, six-minute cutoff (360 s),
14-token allowance and priority arrival at second 75. The declared #466
plan predicts **2 / 30 / 0 / 3** for `read`, `read_then_shared` and
`read_then_separate`, recommending evidence reuse over `shared`
(**3 / 120 / 45 / 3**) and `separate` (**8 / 300 / 45 / 2**, `audit`
unresolved).

Cells below show **tokens / worker-seconds / priority wait (s) / covered
out of 3** for the observed paths, followed by total read requests
(**total / failed / repeated**), priority capacity protected (**tokens /
minute seconds**) on `read_then_shared`, and the observed recommendation.

| Scenario | Read only | Read then shared | Read then separate | Read requests (total / fail / repeat) | Priority protected (tok / min-s) | Observed recommendation |
| --- | --- | --- | --- | --- | --- | --- |
| Verified direct receipt | 2 / 30 / 0 / 3 | 2 / 30 / 0 / 3 | 2 / 30 / 0 / 3 | 6 / 0 / 0 | 1 / 60 | `read`, `read_then_shared`, `read_then_separate` |
| Copy requiring extra reads | 11 / 165 / 70 / 3 | 11 / 165 / 70 / 3 | 11 / 165 / 70 / 3 | 13 / 1 / 3 | 1 / 35 | `shared` (changed) |
| Access refusal | 4 / 60 / 0 / 2 | 7 / 180 / 0 / 3 | 7 / 180 / 0 / 3 | 7 / 2 / 1 | 1 / 60 | `shared` (changed) |
| Expired result | 3 / 70 / 10 / 0 | 6 / 190 / 10 / 3 | 6 / 190 / 10 / 1 | 8 / 0 / 0 | 1 / 60 | `shared` (changed) |
| Incomparable / missing units | unknown / unknown / unknown / 0 | unknown / unknown / unknown / 0 | unknown / unknown / unknown / 0 | 2 / 0 / 0 | unknown / unknown | unknown |

In **Copy requiring extra reads**, `review` executes six requests (one
failed copy read, one retried copy read, permission, provenance and a
repeated status check) taking five tokens and 85 seconds across `[60, 145)`,
delaying priority by 70 seconds and cutting priority's protected minute 2
from 60 s to 35 s. `audit` spends another five tokens across five requests,
consuming all 11 exploration tokens (`exploration_tokens_after_reads = 0`).
In **Access refusal**, `audit` spends three tokens on a status check and
two failed permission checks (`access_refused`), forcing a two-minute
follow-up trial that fills the remaining six-minute window. In **Expired
result**, extra provenance checks push `edit` and `review` past their
deadlines and `audit` returns already expired, leaving `read` at 0/3 and
`read_then_separate` at 1/3 (`review`, `audit` unresolved). In
**Incomparable / missing units**, observations reported in `calls` without
`seconds` stay explicitly `null`, keeping costs, priority protection and
rankings unknown rather than inventing zero cost or a fake conversion.

## Use from the existing workflow

1. Start from the [residual workflow](residual.md) to freeze the ordered
   `Question` tuple, independent `Grant` records and declared `Read`
   inputs. Keep all inputs and outputs inside the trusted dispatcher.
2. Collect retained per-read observations from an isolated exercise (such
   as a disposable loopback reader run). Supply one record per question
   with its separate request ID, recipient, explicit `scope`, `separate`
   and `shared` request envelopes, and `sources` pin bindings (never
   inherited from the incoming portfolio), outcome (`supported`,
   `refuted`, `disputed`, `access_refused`, `expired`, or `null` for
   missing data), exclusive deadline in seconds or `null`, and ordered
   `requests` entries (`kind` from the closed vocabulary
   `status`/`permission`/`provenance`/`open` and evidence-bearing
   `receipt`/`copy`/`index`/`journal`/`source`/`read`, `ok` as `true`,
   `false`, or `null` when unknown, `tokens`, `seconds`, optional
   `token_unit`, `time_unit`, `repeated` and `target`). Set
   `unattempted=true` with empty `requests` only when zero read attempt
   was confirmed; an omitted observation propagates unknown cost rather
   than fabricating zero.
3. Import JSON or dict payloads with
   `import_observations(payload, questions, grants=grants)` from
   [experiments.capacity_shadow.observed](observed.py). Whole-document
   JSON decoding and syntax validation (rejecting non-finite numbers and
   duplicate object keys) run first; once decoded into records,
   authorization is always enforced (`grants` defaults to empty so omitted
   grants fail closed, and `grants=None` raises) using only the routing
   question ID before inspecting record contents. Ambiguous duplicate
   routing IDs collapse into one payload-free `WithheldObservation` marker
   before payload parsing, and complete question bindings (`recipient`,
   `scope`, `separate`, `shared`, `sources`) are verified against the
   authorized question before parsing requests or outcomes. To adapt a
   count-only phase from `examples.guarded_reader --profile`, use
   `from_guarded_profile(...)`, which preserves only calls actually
   recorded in `by_purpose` with `ok=None`, `token_unit="calls"`,
   `seconds=None` and `target=""` so incomparable units, targetless
   evidence calls and unconfirmed request status stay explicitly unknown.
4. Call `compare(questions, grants, predicted_reads, observed_reads,
   arrival=75, allowance=14)`. The returned `predicted` key preserves the
   exact #466 `residual.compare(...)` output without modifying the
   scheduler or immediate trial baselines. Admission requires a unique
   matching declared prediction in `predicted_reads` (missing predictions
   stay `unknown predicted cost` and duplicate/mismatched predictions stay
   `withheld`). For an admitted read, an omitted observation (`missing`)
   or a duplicate or mismatched observation (`withheld`) advances the
   minimum scheduling clock and leaves path totals for request counts,
   tokens and seconds unknown (`null`). An explicit `unattempted=True`
   confirms zero costs. Once capacity or timing is already
   unknown, subsequent authorized lookups stop immediately as
   `unknown cost` without inspecting observation bindings or altering
   settled counts.
5. Inspect `comparison.per_path`, `comparison.per_question`,
   `comparison.answer_equivalence`, `comparison.ranking` and
   `comparison.unresolved`:
   - `per_path[name]` gives predicted and observed costs, request counts
     (total, failed, repeated — each `null` when unconfirmed or omitted —
     and `requests_by_kind`), deltas (`null` when unknown), unresolved IDs
     and `priority_capacity` (`priority_tokens_protected`,
     `review_tokens_protected`, `reserve_shortfall_tokens`,
     `priority_minute_protected_seconds`, `remaining_window_seconds` and
     `overran_window`). When total duration is unknown, any known
     comparable request-duration lower bound still establishes
     `overran_window=True`, `remaining_window_seconds=0`, or
     `priority_minute_protected_seconds=0` whenever provably exceeded,
     while exact total duration and priority wait remain `null`. A known
     read duration covering the entire priority minute also proves zero
     protected seconds even if tokens and exact wait are unknown. Repeated
     requests are identified only by an explicit `repeated=True` flag, a
     repeated `(kind, target)` with a non-empty target, or a repeated
     targetless administrative check (`status`, `permission`,
     `provenance`, `open`) within one lookup.
   - `answer_equivalence` reports whether each observed path matches the
     predicted question map and flags any answer conflicts against the
     predicted path or immediate trials (`has_conflicts`).
   - `ranking` orders comparable paths by coverage (descending), reserve
     shortfall, tokens, worker-seconds and priority wait (ascending),
     records `rank_shifts` and flags `recommended_changed`. Any path with
     unknown cost, unknown duration, unknown reserve capacity (such as
     `allowance=None`), or conflicting answers (`answer_conflict`) moves
     to `unranked_observed`, setting `ranking.status = "unknown"`,
     `observed_recommended = null` and `rank_shifts[name].observed_rank/shift = null`,
     while `comparable_subset` reports shifts strictly within the shared
     comparable subset.

## Access boundaries and missing vs negative results

- Whole-document JSON decoding validates JSON structure first; once
  records are decoded, dispatcher grant checks (`_can_read`) always run
  before reading or validating record payloads in `import_observations`
  (omitted `grants` fail closed), and before inspecting observations inside
  `compare`. When duration becomes unknown (including omitted observations),
  authorization checks advance the established simulation-time lower bound
  by at least one scheduling minute and by any known comparable request
  durations. This lower bound skips the reserved priority minute even
  when exact completion time is unknown. Missing grants, `share=False`,
  expired or withdrawn grants, mismatched recipient/scope/envelope/source
  bindings and duplicate observation records all produce `withheld` with
  zero requests credited to the question and zero private strings exported.
  A grant denial before admission incurs no read cost. Withholding an
  admitted observation leaves the path expenditure unknown. Exceptions use
  static messages without echoing untrusted values. If access is lost
  before completion — or completion time is unknown so completion
  authorization cannot be verified — settled numerical accounting is
  retained while observation-derived outcomes and string metadata
  (`requests_by_kind`, `incomparable_units`) are suppressed.
- Only `supported` and `refuted` close a question, and only when at least
  one evidence-bearing request (`receipt`, `copy`, `index`, `journal`,
  `source`, or `read`) is confirmed `ok=True`, every failed request had a
  non-empty target cleared by a later `repeated=True` success on the same
  `(kind, target)`, duration is known, completion finishes within the
  six-minute cutoff and before expiry, and access still holds at
  completion.
- `refuted` is a verified **negative result** and closes the question.
  `missing` (omitted observation, `outcome=null`, or no expiry),
  `access_refused`, `expired`, `disputed`, `window_exhausted`,
  `unknown predicted cost` and `unknown cost` are all **unresolved** and
  never treated as negative results. Conflicting cleared views of one
  shared measurement become `disputed`.

## Assumptions and limits

- Admission uses the declared #466 cost against the 11-token exploration
  ceiling and reserves (two review tokens protected first, then one
  priority token above review, matching the quota planner). Settled
  charges come from the observed requests without refund on withdrawal,
  refusal, expiry or window overrun.
- An observed read spanning more than 60 seconds occupies multiple
  scheduling minutes and can encroach on priority's scheduled minute
  (`arrival // 60 + 1`). If an observed read has unknown tokens or
  unknown duration, subsequent reads and follow-up trials stop as
  `unknown cost` rather than guessing remaining capacity.
- No scheduler, quota planner or shared schema changes are made.
  `realized_savings` is always `null`: this offline comparison measures
  simulated admission and capacity opportunity on synthetic fixtures only.
  It cannot authenticate upstream receipts, measure real billing or
  predict live host contention.
