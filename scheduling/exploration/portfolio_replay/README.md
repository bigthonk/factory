# Does sharing leave room for a priority build?

Run from the repository root with Python 3.9 or newer. Both schedules run
offline with the same fictional inputs and separate disposable ledgers.

```sh
(set -eu
export HOME="$(mktemp -d)" PYTHONNOUSERSITE=1 PYTHONDONTWRITEBYTECODE=1
export TMPDIR="$HOME"
trap 'rmdir "$HOME"' EXIT
python3 -m unittest discover -s examples/replay
python3 -m unittest discover -s scheduling/exploration
python3 -m unittest discover -s scheduling/exploration/compatibility
python3 -m unittest discover -s scheduling/exploration/portfolio_replay -v
python3 -m scheduling.exploration.portfolio_replay
)
```

The JSON reports settled experiment tokens and worker-seconds over six
minutes. Each step holds three tokens. The initial save consumes two and
the retry consumes one. A shared step appears once in `attempts` regardless
of how many questions it answers.

| Simulation | Separate tokens / seconds | Shared tokens / seconds | Unresolved questions |
| --- | ---: | ---: | --- |
| Three matching requests | 9 / 360 | 3 / 120 | None |
| Audit requires note append | 6 / 240 | 3 / 120 | `audit` in both |
| Editor withdrawn at minute 1 | 8 / 300 | 3 / 120 | `edit` in both |
| Priority build at second 135 | 8 / 300 | 3 / 120 | `audit` only when separate |

In the matching case sharing frees **six tokens and four worker-minutes**
at equal coverage. In the priority case the shared schedule finishes before
arrival. The separate schedule holds the only general slot for another
45 seconds. Minute 3 is reserved for priority demand. The separate audit
reaches a checkpoint by the cutoff. Compare coverage alongside cost.

## Replay a frozen proposal

1. Stay inside the trusted dispatcher. Follow [intake](../../../experiments/proposal_intake)
   and [repeat review](../../../experiments/repeat_guard) first. Verify
   ownership, source revisions, executor access, equivalent questions and
   both alternatives independently. The separate schedule is a hypothetical
   baseline for measuring duplication. Never use it to commission repeats.
   The example uses the separately approved [scheduler control](../candidate.json).
   The one-attempt intake example remains incompatible with this retry test.
2. Freeze the ordered tuple of [Question records](replay.py). Each binds a
   recipient, an exact [operation scope](../../../examples/proposal_roundtrip),
   separate and shared candidate envelopes, and one pinned `Source` per
   evidence and decision reference. Use unique separate request IDs as
   question keys. Supply one common shared envelope per test, scope and
   set of pins. Only the ID and question wording may differ between
   envelopes for a question. The reviewer must verify that the same
   observation answers both wordings. Ambiguous IDs, inconsistent pins
   and malformed records can raise before simulation.
3. Supply [Grant records](replay.py) from a separate trusted snapshot.
   Retain the exact approved question, its policy for the fixed `blue`
   destination, its ordered readable source pins and the earliest exclusive
   expiry minute. Use `share=True` only when the grant permits joint use of
   this measurement. Otherwise a separate run is required even in the
   shared schedule. Omit missing grants. Duplicate approvals withhold that
   question. Use `withdrawn` for a loss of access observed at a minute
   boundary. Other permissions and readings are constant for the trace.
4. Call `compare(portfolio, grants, arrival=135)` as in [the demo](__main__.py).
   Omit `arrival` for uninterrupted work. Each first claim and resume
   checks [compatibility](../compatibility) separately for each current
   recipient. Even the earliest completion must precede grant expiry.
   The [scheduler](../README.md) checks the shared allowance, priority and
   review reserves, pressure, allocation and budget before starting a slice.
   Admission follows portfolio order, grouping at first eligible occurrence.
   Access is checked again when the step settles. Withdrawal cannot refund
   a step already run. A completion records visibility at that minute only.
5. Keep the entire comparison private. Only `supported` and `refuted` count
   as answers. The set fixture refutes duplication in memory. It cannot
   answer a question about appending a note. Missing authority, unknown
   capacity, waiting and checkpoints all leave questions unresolved.
   The replay neither releases evidence nor authorizes later reads. Use the
   workflow's own fresh access and release checks before any disclosure.

## Limits

One serial dispatcher uses a single reserved subscription allocation of
11 simulated tokens and seven worker-minutes, allowing a last checkpoint
to outlive the six-minute reporting horizon. Both quota windows start at
`allowance=14` with no outside use or holds. Pass `None` for missing readings.
One token is protected for priority and two for review. These local units
have no conversion to credits or money. Only disposable simulation balances
change. No provider, account, production budget or service is involved.

A mid-minute arrival latches priority until the next boundary and blocks
exploration for the following minute. A one-token build probes the pressure
gate and quota planner at arrival and, if necessary, at release. Both holds
are cancelled immediately. A null wait means no arrival or no observed
admission. The replay measures admission opportunity only. It cannot
predict service duration, authenticate snapshots, handle concurrent changes
or infer equivalence from prose. The portfolio format is local to this
example and makes no changes to v1 requests or shared interfaces.
