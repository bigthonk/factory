# Can a read replace the shared trial?

In this synthetic replay, three authorized reads release **one simulated
token and 90 worker-seconds** versus the shared trial. With one restricted
reader, two answers cost less but the audit question still needs work.

Run from the repository root with Python 3.9 or newer. The trial simulations
use disposable ledgers. Nothing runs a job, contacts a reader or releases
evidence.

```sh
(set -eu
export HOME="$(mktemp -d)" PYTHONNOUSERSITE=1 PYTHONDONTWRITEBYTECODE=1
export TMPDIR="$HOME"
trap 'rmdir "$HOME"' EXIT
python3 -m unittest discover -s examples/replay
python3 -m unittest discover -s experiments/capacity_shadow
python3 -m unittest discover -s scheduling/exploration/portfolio_replay
python3 -m experiments.capacity_shadow.evidence
)
```

## Results at six minutes

All four cases reuse the same three questions and trial grants. A priority
build arrives at second 75. The first two rows apply to every case.

| Path | Tokens | Worker-seconds | Priority wait | Questions covered |
| --- | ---: | ---: | ---: | --- |
| Separate trials | 8 | 300 | 45 s | edit, review |
| Shared trial | 3 | 120 | 45 s | edit, review, audit |
| All readable | 2 | 30 | 0 s | edit, review, audit |
| Audit read restricted | 1 | 20 | 0 s | edit, review |
| Result expired | 2 | 30 | 0 s | None |
| Expensive reads | 9 | 150 | 35 s | edit, review, audit |

The separate audit stops at a checkpoint. The expired case pays for three
lookups because the reader discovers expiry on return. The expensive case
uses six more tokens and 30 more worker-seconds than the shared trial.
`simulated_release_vs` subtracts read costs from each trial total only
when all declared questions have identical answers on both paths. A null
difference means there is no such comparison. `realized_savings` is always
null. There is no measurement of billing or productive reuse.

## From the dispatcher

1. Follow the [portfolio workflow](../../scheduling/exploration/portfolio_replay)
   to freeze the ordered questions and independent grants. Keep all inputs
   and output inside the trusted dispatcher. Use only the registered
   in-memory set retry. A receipt for another operation, revision or source
   set cannot answer it.
2. Independently verify recipient access, receipt binding, freshness and
   disputes upstream. For each cleared lookup supply one local
   [Read](evidence.py) with the exact retained question, actual simulated
   token and worker-second charge, outcome and exclusive result expiry in
   seconds from the same clock origin. Include failed lookups with their
   costs. Use `None` for missing evidence and `"disputed"` for a contested
   answer. Omit unauthorized lookups. A trial grant alone never permits a
   read. The [demo](evidence.py) invents observations from fixed fixtures.
3. Call `compare(questions, grants, reads, arrival=75, allowance=14)` from
   `experiments.capacity_shadow.evidence`. The two trial paths come from
   the existing portfolio comparison. Reads require a unique exact match,
   shared use permission and valid access at start and finish. The adapter
   reuses the portfolio's local indexing and authorization helpers. Grant
   expiry and withdrawal remain in minutes. Only `supported` and `refuted`
   count. Disputed or contradictory views of one shared measurement leave
   its answers open.
4. Join each path's `questions`, `covered` and `unresolved` to the frozen
   demand by separate request ID. Read `attempts` give the charge per ID.
   No attempt means zero simulated cost. Even a withdrawn result retains
   its charge. Review unresolved work separately. There is no automatic
   fallback, follow-up estimate or permission to deliver a result in this
   comparison. Use the [residual replay](residual.md) to simulate follow-up
   trials with the remaining time and allowance.

## Limits

The read path models the portfolio's single general slot, leaving the
review and recovery slots untouched. It admits at most one lookup per
minute in portfolio order, lasting 1–60 seconds. The fixed synthetic cost
is known before admission. The 11-token allocation and equal, constant
allowance windows must leave two allowance tokens for review and one for
priority. Missing allowance blocks reads. The one-token priority probe
waits only for a running lookup and blocks exploration the following
minute. A null wait means no arrival or no observed admission.

This arithmetic assumes the same idle host and absence of outside draws
as the portfolio demo. It measures admission opportunity only. It cannot
authenticate observations, forecast live contention, model changing
permissions within a minute or convert these units to money. The local
read record makes no change to shared interfaces.
