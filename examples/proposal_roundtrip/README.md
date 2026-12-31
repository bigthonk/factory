# One trial for an approved retry proposal

From the repository root, run these offline checks with Python 3.9 or newer.
The example uses the checkout and the standard library only.

```sh
(
  set -eu
  export HOME="$(mktemp -d)" PYTHONDONTWRITEBYTECODE=1
  trap 'rmdir "$HOME"' EXIT
  python3 -m unittest discover -s examples/replay
  python3 -m unittest discover -s scheduling/exploration
  python3 -m unittest discover -s experiments/proposal_intake
  python3 -m unittest discover -s experiments/repeat_guard
  python3 -m unittest discover -s examples/proposal_roundtrip -v
  python3 -m examples.proposal_roundtrip
)
```

The [replay](__main__.py) offers the published [retry proposal](../../experiments/proposal_intake/retry.json)
to one dispatcher. Only the first offer reaches the store.

| Offer | Result |
| --- | --- |
| Approved, complete premises | One saved ID after retry of the exclusive file create. |
| Same offer and history | `equivalent` |
| Revised Loft observation | `changed` |
| Loft grant withdrawn | `denied` |
| Executor needs two attempts | `incompatible` |
| Loft still granted but observation missing | `incomplete` |

## Using the existing workflow

1. Inside the authorized audience, call [run](roundtrip.py) with one offer
   and the trusted [intake](../../experiments/proposal_intake) inputs.
   Keep the approved `Premise` separate from the offer. Supply the fresh
   `current` sources and the policy for executor `exclusive-save-v1`.
   Set `approved_tests` to `frozenset({"retry_after_ack_loss"})` as in
   the [intake replay](../../experiments/proposal_intake/__main__.py).
   This example fixes Quill as the destination and requires grants for it
   and every cited project. No source contents are fetched. Keep the
   result and history within the same audience.
2. Pass the independently known `executor=FIXTURE` capabilities. Only this
   exact profile is registered. A different identity, a requirement to
   replace the request ID or a larger resource requirement stops the offer.
   Neither the proposal text nor the executor can select another route.
3. Supply a complete, mutable list of project-local
   [Trial records](../../experiments/repeat_guard) as `history`. Reuse it
   across offers. Use `[]` only for known empty history and `None` for
   unavailable history. The guard receives the unchanged candidate envelope,
   evidence revisions and fixed synthetic hypothesis, model and fixture
   labels. Only `new` or `repeat` can proceed. The dispatcher records
   `pending` before execution and replaces it with the measured outcome or
   `outage`. That entry and `equivalent` apply only to commissioning this
   file fixture. Missing history or an unfinished trial requires review.
4. Keep the raw `artifact` from a measured run. To use it as evidence,
   call [reuse](roundtrip.py) with fresh intake inputs and an independently
   chosen `Scope(operation, retry_policy, implementation_revision,
   durability_boundary)`. Only `status == "reusable"` carries an `outcome`.
   The local `run` result now reports the observation without an outcome.
   Neither the v1 request nor the candidate envelope gains any fields.

For example, compare the control to two targets without commissioning
another attempt. Run this Python snippet from the repository root.

```python
from examples.proposal_roundtrip.roundtrip import FILE_CREATE, FIXTURE, NOTE_APPEND, reuse, run
from experiments.proposal_intake.__main__ import OFFER, POLICY, PREMISE, SOURCES

inputs = dict(offer=OFFER, premise=PREMISE, current=SOURCES, policy=POLICY)
trial = run(**inputs, executor=FIXTURE, history=[])
for target in (FILE_CREATE, NOTE_APPEND):
    result = reuse(trial.get("artifact"), **inputs, target=target)
    print(target.operation, result["status"], result.get("outcome", result.get("reason")))
```

## Reading the comparison

The replay uses the same question, request ID and source bindings for
both recordings. The [file control](https://github.com/bigthonk/factory/pull/256)
retries the same create once and reads the closed file. The
[note sample](__main__.py) models two physical copies after refreshing
the checksum and retrying the append once. It is synthetic input only.
Its revision names this example fixture. No note client runs here.

| Recording | Target | Result |
| --- | --- | --- |
| One ID in file | Same file scope | `reusable`, `refuted` |
| Two IDs in note | Same note scope | `reusable`, `supported` |
| File | Note | `incompatible`, `operation_mismatch` |
| Note | File | `incompatible`, `operation_mismatch` |
| File | Unspecified | `incomplete`, `missing_target` |
| Note | Read before retry | `incompatible`, `retry_policy_mismatch` |

`reuse` checks current grants and premises before returning evidence.
The recorded ID and ordered source bindings must match. An authorized,
valid recording keeps its saved IDs and observation even when a scope
check fails. A legacy recording without scope stays incomplete. Each
registered executor revision fixes exactly four measured fields. Extra
keys inside `scope` yield `executor_scope_mismatch` because they could
describe unrecognized test conditions. Use a new revision if the
implementation or test conditions change. Supply the
intended target separately, never by copying labels from a result.
Missing data and mismatches yield no verdict. Only trusted, project-local
recordings are supported. The comparison cannot authenticate their origin.

## What was measured

One attempt includes a save, loss of its acknowledgement and a retry of
the same exclusive create in a fresh temporary directory. Two simulated
units cover the insertion and the retry's existence check. The request
retains its 60-second attempt, 360-second total, two units per attempt
and total, and zero spend. The [scheduler simulation](../../scheduling/exploration)
uses two separate steps and cannot finish this one-attempt proposal.

The executor reads the closed file back before cleanup. The inline
`artifact` carries every stored ID plus the request ID, executor ID,
reviewed source bindings and measured `scope`. One or two complete matching
records give `run` the observation `single_save` or `duplicate_save`.
Only `reuse` with a matching target returns the corresponding verdict.
Unavailable or invalid observations yield `outage` without a verdict.
Withheld offers return only a status.

This checks one local store's behavior. It does not test crash durability,
measure real provider usage or enforce wall-clock deadlines. Each invocation
starts a fresh simulation. Use one trusted serial caller. There is no
authentication, persistent history, concurrency control, live queue,
provider or external CLI. Real dispatch would still need independent
approval, ownership, capacity and budget checks.
