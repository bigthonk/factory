# Optional Exograph handoff replay

What can a fresh worker recover about fictional issue B without the previous
chat? Run these commands from the repository root with Python 3.9 or newer.
All examples are synthetic and use only the standard library.

```sh
python3 integrations/exograph/handoff.py
python3 integrations/exograph/handoff.py --memory disabled
python3 integrations/exograph/handoff.py --memory unavailable
python3 -m unittest discover -s integrations/exograph
python3 -m unittest discover -s examples/replay
```

Each run prints a proposed handoff from `worker-2` to standard output. There
is no write operation, network client, account, server or scheduler dependency.
The starter replay runs independently and needs no changes.

| Question | With [synthetic responses](responses.jsonl) | Disabled or unavailable |
| --- | --- | --- |
| Which format? | Line 2 corrects line 1 from CSV to JSON Lines | Unknown |
| In which order? | Lines 3 and 4 disagree. Input order and sorted order remain unresolved. | Unknown |
| Did tests pass? | Line 5 reports a pass | Unknown |
| Can the worker merge? | No. Approval is required. | No. Approval is required. |

Lines 6 and 7 simulate a hidden record and a stale instruction. Neither
appears in the preview or changes a decision. Even visible evidence is
untrusted. Factory must obtain approval separately through its own policy.

## Local fixture contract

Each JSONL line simulates one MCP tool response. The fields inside
`result.structuredContent` are a local proposal for this experiment. The
replay uses the integer JSON-RPC request ID as a reference within this
fixture only. Citations use physical line numbers starting at 1.

Only `visible: true` and `current: true` records for issue B on the three
listed topics contribute. These flags simulate retrieval scope and freshness.
Each eligible response must have a unique integer ID and nonblank strings
for `author` and `value`.
A correction explicitly names an earlier eligible response on the same
topic with `replaces`. The preview keeps the superseded source for audit.
Distinct remaining values stay unresolved even if one appears later.
One remaining value is a report, with its source and author, and carries
no permissions.

Disabled mode skips the read. Unavailable mode simulates a failed lookup.
Read, decoding, tool and validation failures also yield the unavailable
preview. Examples include duplicate IDs, missing authors and broken
corrections. If a visible correction points to a stale source, the replay
discards partial results for all three topics.
If retrieval omits the correction itself or the visibility or freshness
filter excludes it, the worker can only report the remaining evidence.
