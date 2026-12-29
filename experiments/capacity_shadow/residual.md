# What can we measure after a lookup misses?

Three expired lookups still leave enough time for one shared retry test.
It answers all three questions by minute six. Separate retries answer only
the first. A single failed lookup costing all 11 exploration tokens leaves
no room for either follow-up.

Run this synthetic comparison offline from the repository root with Python
3.9 or newer. Only temporary ledgers change.

```sh
(set -eu
export HOME="$(mktemp -d)" PYTHONNOUSERSITE=1 PYTHONDONTWRITEBYTECODE=1
export TMPDIR="$HOME"
trap 'rmdir "$HOME"' EXIT
python3 -m unittest discover -s examples/replay
python3 -m unittest discover -s experiments/capacity_shadow
python3 -m unittest discover -s scheduling/exploration/portfolio_replay
python3 -m experiments.capacity_shadow.residual
)
```

## Results at six minutes

Cells show **tokens / worker-seconds / priority wait in seconds / questions
covered out of three**. Questions are ordered edit, review, audit. The
priority build arrives at second 75 except in the fourth row, where it
arrives at second 15 of a 50-second failed read.

| Case | Immediate shared | Immediate separate | Read then shared | Read then separate |
| --- | --- | --- | --- | --- |
| Expired | 3 / 120 / 45 / 3 | 8 / 300 / 45 / 2 | 5 / 150 / 0 / 3 | 5 / 150 / 0 / 1 |
| Partial sharing | 6 / 240 / 45 / 3 | 8 / 300 / 45 / 2 | 4 / 140 / 0 / 3 | 4 / 140 / 0 / 3 |
| Failed read | 3 / 120 / 45 / 3 | 8 / 300 / 45 / 2 | 4 / 130 / 45 / 3 | 7 / 250 / 45 / 2 |
| Arrival during read | 3 / 120 / 45 / 3 | 8 / 300 / 45 / 2 | 4 / 170 / 35 / 3 | 7 / 290 / 35 / 2 |
| Expensive miss | 3 / 120 / 45 / 3 | 8 / 300 / 45 / 2 | 11 / 10 / 0 / 0 | 11 / 10 / 0 / 0 |

In the first row the read pass spends two tokens and 30 seconds in minutes
0, 1 and 3. Priority owns minute 2. The shared trial uses minutes 4 and 5.
In the second row audit has a separate trial grant only. Its trial costs
three tokens even though the other two readers already have answers.

## Use from the dispatcher

1. Follow the [evidence workflow](evidence.md) to freeze ordered questions,
   independently verified trial grants and recipient-cleared `Read` records.
   Keep the same pins, scope, clock and exclusive expiries. Omit a lookup
   without clearance. Supply the measured cost and `outcome=None` for an
   attempted lookup that returned no evidence.
2. Call `compare(questions, grants, reads, arrival=75, allowance=14)` from
   [experiments.capacity_shadow.residual](residual.py). The `separate`,
   `shared` and `read` paths preserve the previous comparison. Both
   `read_then_shared` and `read_then_separate` include that same read pass
   in their totals. Never add the read path twice.
3. Inspect `paths.read.questions` for the original observations. Only
   `supported` and `refuted` count. Missing, disputed, expired or withheld
   answers can proceed to a new trial if independently authorized. Each
   question gets at most one lookup, even on a miss. Duplicate lookup
   records authorize none. A different recipient needs separate clearance.
4. Inspect the combined paths' `attempts`, `covered` and `unresolved` IDs.
   Trial attempts list eligible members at claim time. The shared plan
   groups only matching approved requests with sharing permission. Each
   claim and resume checks compatibility and access. Settlement rechecks
   access before recording the verdict. Withdrawal never refunds work.
   A checkpoint or the last admission delay can remain at cutoff.
5. Compare `full_coverage` before choosing a plan. It lists paths answering
   every question in a nonempty portfolio. Immediate plans are alternatives
   from time zero. After a read, only the two continuations show what is
   still possible. `exploration_tokens_after_reads` is the smaller of the
   remaining allocation and quota above reserves, or null for missing
   quota. The example trial needs five tokens of headroom for compatibility
   with the allocation (two settled plus a three-token hold). With none
   left the plan is `incompatible`. Quota is checked per step, so even a
   plan that fits the allocation can stall before its retry. To compare
   these declared costs against retained per-read observations, use the
   [observed-cost replay](observed.md).

## Assumptions and limits

This reuses the [portfolio scheduler](../../scheduling/exploration/portfolio_replay)
and its local helpers. It subtracts read charges from the 11-token,
420-worker-second allocation and both 14-token windows. Two tokens remain
protected for review and one for priority. Only the general slot is used.
Each lookup occupies a scheduling minute, even when it releases the slot
earlier for priority work. The priority probe waits for actual release and
blocks exploration in the following minute. A null wait means no arrival
or no observed admission. All paths stop at the same six-minute boundary.

The replay tries affordable reads in order without predicting their
outcomes or guaranteeing a fallback. To preserve coverage, check the cost
of a miss against the remaining trial holds and minutes before committing
to reads. The scenarios use known costs, constant quota and an idle host.
Coverage records visibility at completion. It grants no later access.
Keep all reports inside the trusted dispatcher. This simulation cannot
authenticate inputs, resolve conflicting evidence in production, dispatch
a job, release results or measure billing or realized savings.
