# Should this exploration request run again?

Run from the repository root with Python 3.9+ and a disposable home.
The replay uses synthetic data, a simulated scheduler and temporary ledgers.
It runs offline without provider access.

```sh
(
  set -eu
  export HOME="$(mktemp -d)"
  trap 'rmdir "$HOME"' EXIT
  python3 -m unittest discover -s examples/replay
  python3 -m unittest discover -s scheduling/exploration
  python3 -m unittest discover -s experiments/repeat_guard -v
  python3 -m experiments.repeat_guard
)
```

The [exploration fixture](../../scheduling/exploration) checkpoints a save,
then observes one copy after retry. That refutes duplication for the tested
conditions. The scheduler recognizes a completed request by ID. The control
test shows that it will still start a renamed request under a new ID.

[The replay](__main__.py) compares six independent offers against specified
histories. The last two columns below show advice only. No follow-up is run.

| Offer | Advice | Why |
| --- | --- | --- |
| First trial | new | No prior trial for the hypothesis |
| Same question with a fresh ID | equivalent | Already refuted |
| Reworded question with a fresh ID | equivalent | Same measured inputs |
| Changed model version | repeat | One material change permits a follow-up |
| Another offer after two outages | review | Neither window supplied a measurement |
| Independent replication | review | Preserve for separate approval |

This leaves two offers for intake, avoids two equivalents and holds two for
review. These are proposal counts. Time and cost savings remain unmeasured.
Model changes and outages are synthetic metadata. The store fixture tests
save behavior only.

## Before commissioning

1. After trusted access checks, supply the authorized project and a
   [Proposal](guard.py). Pass the unchanged candidate JSON and trusted
   project-local metadata separately. Use a stable hypothesis ID across
   rewrites, the tested model version, a fixture revision identifying the
   test setup and one revision per evidence reference. Use short, opaque,
   case-sensitive labels. The existing parser validates the registered test,
   outcome rules and request limits. The guard never follows references.
2. Keep a project-local record of each commissioned proposal. Bind each
   scheduler history row to its original proposal by project and request ID
   before constructing `Trial(proposal, row["outcome"])`. The scheduler's
   history alone lacks project and revision metadata. Only `refuted` and
   `supported` are measurements. Record `pending` before a new commission,
   `outage` for unavailable observations or `None` for a missing result.
   Duplicate completions and checkpoints for one request count once.
   Match retries using the scheduler's canonical JSON. Reusing a request ID
   across hypotheses in the same project requires review.
3. Call `assess(project, proposal, history, replication=False)` with a complete
   list or tuple. Use `[]` only for known empty history and `None` for
   unavailable history. Supply `replication=True` to route an independent
   replication to a reviewer. Continue existing checkpoints through their
   normal resume path. This comparison is for new commissions.
4. Skip `equivalent` offers and hold `review` for a person. Only `new` and
   `repeat` return to normal intake. Require fresh globally unique request
   IDs, approval, ownership, path checks and the scheduler's existing route,
   pressure, grant, priority and budget gates before any claim.

## Policy and limits

The key is the authorized project and explicit hypothesis ID. Compare all
prior requests for that key. Matching measurements take precedence over
missing observations for the same inputs. Conflicting measurements on
those inputs require review. Changes to wording, novelty claims, budgets
or reference order do not create a new test. A changed set of decision or
evidence references needs review, as does incomplete revision coverage.

Allow **one** follow-up after a measured baseline if the model version,
fixture revision or an evidence revision changes. Once a second request is
recorded, further changes need review even across idle windows. A missing
measurement alone never opens a repeat. Check for an outage or unfinished
work before deciding whether to try again.

This is a local, read-only policy for the scheduler's one registered test.
It cannot detect aliases, verify that a revision is meaningful, authenticate
history or enforce access. Keep those responsibilities upstream. Pass only
authorized data. Foreign project trials are ignored. The guard neither
persists nor reserves work. Serialize assessment and recording in one
trusted dispatcher and retain the history across windows. Concurrent
callers with the same stale snapshot can both receive the same advice.
