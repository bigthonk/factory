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
| Approved, complete premises | One saved ID after retry. The fixture refutes duplication. |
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
   `outage`. Missing history or an unfinished trial requires review.

## What was measured

One attempt includes a save, loss of its acknowledgement and a retry of
the same exclusive create in a fresh temporary directory. Two simulated
units cover the insertion and the retry's existence check. The request
retains its 60-second attempt, 360-second total, two units per attempt
and total, and zero spend. The [scheduler simulation](../../scheduling/exploration)
uses two separate steps and cannot finish this one-attempt proposal.

The executor reads the closed file back before cleanup. The inline
`artifact` carries every stored ID plus the request ID, executor ID and
reviewed source bindings. Only one or two complete matching records map
to `single_save` or `duplicate_save` under the request's outcome rules.
Unavailable or invalid observations yield `outage` without a verdict.
Withheld offers return only a status.

This checks one local store's behavior. It does not test crash durability,
measure real provider usage or enforce wall-clock deadlines. Each invocation
starts a fresh simulation. Use one trusted serial caller. There is no
authentication, persistent history, concurrency control, live queue,
provider or external CLI. Real dispatch would still need independent
approval, ownership, capacity and budget checks.
