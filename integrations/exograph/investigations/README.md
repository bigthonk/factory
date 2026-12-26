# Run an approved investigation

Exograph can ask Factory to settle a question with a small experiment. Factory accepts the request only if an operator approved that exact content, runs one locally registered test, and returns a result whose evidence can be checked without trusting the runner.

Everything here is local and synthetic. No account, model, network service or live dispatcher is involved. It needs Linux or macOS, Python 3.9 or newer and the standard library.

## Try it

From the repository root:

```sh
python3 -m integrations.exograph.investigations replay
python3 -m unittest discover -s integrations/exograph/investigations
python3 -m unittest discover -s examples/replay
```

Two workers disagree on whether a retry duplicates a saved decision. The [request](fixtures/request.json) asks for the test `retry_after_ack_loss`. The replay sends it through intake, the test, export and verification, and prints:

```text
{"step": "intake without approval", "status": "held", "reasons": ["approval_required"]}
{"step": "intake", "status": "accepted", "reasons": [], "queue_item": "settle-retry-question", "duplicate": false}
{"step": "intake again after restart", "status": "accepted", "reasons": [], "queue_item": "settle-retry-question", "duplicate": true}
{"step": "run reconcile", "outcome": "refuted", "attempt_id": "investigation-1:1"}
{"step": "verify reconcile", "outcome": "refuted", "verified": true, "attempts": ["refuted"]}
{"step": "run append_again", "outcome": "supported", "attempt_id": "investigation-1:1"}
{"step": "verify append_again", "outcome": "supported", "verified": true, "attempts": ["supported"]}
{"step": "run ack_kept", "outcome": "inconclusive", "attempt_id": "investigation-1:2"}
{"step": "verify ack_kept", "outcome": "inconclusive", "verified": true, "attempts": ["inconclusive", "inconclusive"]}
{"step": "run stalled", "outcome": "failed", "attempt_id": "investigation-1:2"}
{"step": "verify stalled", "outcome": "failed", "verified": true, "attempts": ["failed", "failed"]}
```

Add `--out DIR` to keep the results. The test delivers one decision twice to a disposable note and drops the acknowledgement of the first save. The operator's policy picks which variant to test.

| Variant | What it does | Saved records | Outcome under the sample rules |
| --- | --- | --- | --- |
| `reconcile` | Uses Factory's own [append coordinator](../append/README.md) for both deliveries | 1 | `refuted` |
| `append_again` | Appends without looking for its earlier record | 2 | `supported` |
| `ack_kept` | Control. No acknowledgement is lost, so the question is never tested | 1 | `inconclusive` |
| `stalled` | Hangs after the first delivery until it is stopped | 1 | `failed` |

So both workers can be right. The answer depends on the writer, which is why every result names the variant it tested.

## Use it in the existing workflow

The operator keeps one private directory with three files. Copy the [fixtures](fixtures) to start.

| File | Contents |
| --- | --- |
| `policy.json` | The project, who may approve, the total attempt quota, the most attempts per request, and each allowed test with its variant and time limit |
| `approvals.json` | The operator's decisions. A worker or a request must never be able to write here |
| `queue.json` | The [dispatcher's snapshot](../../../dispatcher/README.md#snapshot), unchanged |

1. Queue an ordinary Factory issue for the investigation. Intake never creates one.
2. Preview the request. This prints everything an approval covers and an unfinished approval row.

   ```sh
   python3 -m integrations.exograph.investigations preview request.json --project sample/export --queue-item settle-retry-question --config CONFIG
   ```

3. To approve, fill in the row's `id`, `approver` and `decision` (`approve` or `reject`) and add it to `approvals.json`. Its digest covers the project, queue item, whole request, test variant and time limit. Changing any of them needs a new approval.
4. Accept the request, then make one attempt. Repeat `run` to retry.

   ```sh
   python3 -m integrations.exograph.investigations intake request.json --project sample/export --config CONFIG --state STATE
   python3 -m integrations.exograph.investigations run investigation-1 --config CONFIG --state STATE
   ```

5. Export to a new directory, check it, and hand it to whoever sent the request.

   ```sh
   python3 -m integrations.exograph.investigations export investigation-1 OUT --state STATE
   python3 -m integrations.exograph.investigations verify OUT
   ```

6. Mark the issue as completed in the queue through your usual process. A result grants no authority to merge, save a record or start more work.

Exit status 0 means the command did what it names, including a `failed` outcome. 1 means the request was held or denied, or `verify` found different sources. 2 means the input, export, state or an operator file is unusable. Keep one `STATE` directory per project. It holds the accepted requests and every attempt, and it is what makes a redelivery recognizable after a restart. If you lose it, attempt IDs start again from 1.

## What intake checks

The first delivery assigns the request to one queue item. Later deliveries return the same item with `"duplicate": true` and start nothing. `run` repeats every check before each attempt, so withdrawing an approval stops further attempts.

| Status | Reasons |
| --- | --- |
| `denied`. Needs a different request or policy | `invalid_request`, `request_id_reused`, `request_unknown`, `project_not_allowed`, `test_not_allowed`, `unknown_observation`, `attempt_limit`, `approval_rejected`, `queue_item_taken`, `recursive_request` |
| `held`. Can succeed later as is | `approval_required`, `approval_mismatch`, `approval_ambiguous`, `quota_exhausted`, `runner_busy`, and `queue:` followed by the [planner's reason](../../../dispatcher/README.md#plan) or `not_queued` |

An open request reserves its `max_attempts` from the quota. A finished one counts only the attempts it made. If any matching decision is a rejection, it wins.

Neither status is a result, and neither starts an attempt. `export` refuses a request that has never been attempted. Attempts made before a later hold or denial stay in the history and can still be exported.

## Request and result

Both use the shared JSON v1 fields. These readings are local proposals where the shared format leaves room.

- `id` is 1 to 100 letters, digits, `.`, `_`, `:` or `-`, starting with a letter or digit. Reusing it for different content is denied.
- `decision_refs` and `evidence_refs` are opaque. Factory returns them with the evidence and never opens them.
- `outcome_rules` maps an observation the test can make to `supported`, `refuted` or `inconclusive`. For `retry_after_ack_loss` the observations are `single_save` and `duplicate_save`. Factory applies the rules and does not judge the hypotheses. State in the request which hypothesis the outcomes are about. The sample refers to the first.
- `attempt_id` is the request ID, a colon and the attempt number.
- `result_refs` holds `sha256:` and the digest of a file in the export's `evidence` directory. That file links to the previous attempt through `previous`, so the whole history can be followed.
- `limitations` are sentences that start with a fixed code.

| Outcome | Meaning |
| --- | --- |
| `supported`, `refuted` | The test made an observation and the request's own rule gives this outcome |
| `inconclusive` | The test ended normally, but its evidence is missing, contradictory or unconfirmed (`no_observation`), the request has no rule for what it observed (`no_rule`), or its rule says so |
| `failed` | The attempt broke: `not_started`, `timeout`, `test_error` or `interrupted` |

`no_observation` marks missing data in either of the last two. Never read it as "no duplicate was found". Only an attempt without an observation can be retried, so nobody can repeat a test until it gives a preferred answer.

## Check a result yourself

`verify` recomputes the observation, outcome, limitations and approval digest for every attempt. It accepts an observation only from a complete history that fits the tested writer (`ANSWERS` in [evidence.py](evidence.py)). Histories that differ only in how often an unchanged note was read count as the same, and a second save by the coordinator would count as a duplicate. The two controls can never support or refute anything. To check without this code, hash the bytes of the evidence file and compare its name, find the lost `ack` between two `deliver` events in `trace`, see whether another `saved` event follows the second one, count the rows in `saved`, and look that observation up in `request.outcome_rules`. `sources` has the digest of the test, the coordinator and the evidence rules that ran. If they differ from your checkout but the outcome still follows, `verify` prints `"verified": false` with `changed_sources`. If the outcome no longer follows, it exits with status 2 and names them in the error. Either way, use the checkout that made the export. When the same sources, approved request, approval ID and earlier attempts lead to the same trace, the evidence bytes are identical. The two finishing variants `reconcile` and `append_again` do this on every fresh `STATE`.

Digests show that an export is consistent. They do not show who made it. Receive exports over a channel you already trust.

## Limits

- One fault on one local note says nothing about a live Exograph service, concurrent writers or a lost request.
- The test runs as a separate process with an empty home, no inherited environment and a time limit. It receives the variant name and time limit, and no request text. This is not a sandbox. Safety comes from running only tests registered in [evidence.py](evidence.py) and reviewed like any other code.
- A test that calls intake or run is refused through an environment marker. This catches accidents, not hostile code.
- `STATE` is checked with the current evidence rules each time it is read. Finish open requests before changing those rules. If any record does not pass or a table is missing, the state is reported as damaged. Nothing runs and nothing is removed. This finds accidents. Someone who can edit the journal can still rewrite it.
- One attempt runs at a time per `STATE`. If a runner is killed, its test stops too. The next `run` records that attempt as `interrupted`, removes its disposable home and counts it toward the limit.
- The dispatcher only plans, so it cannot reserve the queue item. Do not give the item to another worker. If its snapshot shows a claim on the item, intake and new attempts are held.
- Text in a request may be sensitive and is copied into `STATE` and the export. New directories for both are readable only by the current user. An existing `STATE` directory keeps its permissions. Approver names stay out of evidence.
- Exporting to Exograph itself is not implemented. Someone delivers the directory.
