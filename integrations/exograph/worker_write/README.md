# Save a reviewed handoff

When a worker finishes, this turns its result into one short record, shows the operator exactly what would be saved and where, and saves it to [Exograph](https://github.com/bigthonk/exograph) only if the operator approves that same content. The worker gets no write tool, no credential and no way to try again. **It is off unless the operator turns it on.**

It joins four existing parts: [drafts](../drafts/README.md), [policy](../policy/README.md), [append](../append/README.md) and the [hosted client](../client/README.md). It needs Python 3.9 or newer and only the standard library.

## Try it

From the repository root:

```sh
python3 -m integrations.exograph.worker_write.demo
python3 -m unittest discover -s integrations/exograph/worker_write
python3 -m unittest discover -s examples/replay
```

The suites run 42 and 4 tests and each prints `OK`. The demonstration takes two invented tasks through real processes and a disposable HTTP service on loopback. It prints exactly this:

```text
{"step": "preview the first handoff", "status": "needs_approval", "reasons": ["approval_required"], "records": [], "appends": 0}
{"step": "commit without a decision", "status": "needs_approval", "reasons": ["approval_required"], "records": [], "appends": 0}
{"step": "approve it", "status": "recorded", "reasons": [], "records": [], "appends": 0}
{"step": "commit changed content", "status": "needs_approval", "reasons": ["approval_mismatch"], "records": [], "appends": 0}
{"step": "preview the second handoff", "status": "needs_approval", "reasons": ["approval_required"], "records": [], "appends": 0}
{"step": "decline it", "status": "recorded", "reasons": [], "records": [], "appends": 0}
{"step": "commit the declined handoff", "status": "rejected", "reasons": ["operator_rejected"], "records": [], "appends": 0}
{"step": "crash after the append", "status": "killed", "reasons": [], "records": ["7:1 by agent:writer-a"], "appends": 1}
{"step": "restart", "status": "saved", "reasons": [], "records": ["7:1 by agent:writer-a"], "appends": 1}
{"step": "deliver again", "status": "saved", "reasons": [], "records": ["7:1 by agent:writer-a"], "appends": 1}
{"step": "another machine writes first", "status": "saved", "reasons": [], "records": ["7:1 by agent:writer-a", "7:3 by agent:writer-a", "7:2 by agent:writer-b"], "appends": 4}
{"step": "the slower writer", "status": "saved", "reasons": [], "records": ["7:1 by agent:writer-a", "7:3 by agent:writer-a", "7:2 by agent:writer-b"], "appends": 4}
{"step": "earlier lines unchanged", "holds": true}
{"step": "switched off", "status": "disabled", "reasons": [], "records": ["7:1 by agent:writer-a", "7:3 by agent:writer-a", "7:2 by agent:writer-b"], "appends": 4}
{"step": "requests while switched off", "count": 0}
```

`records` is what a separate client reads from the issue's note, with the author that the service stamped. `appends` counts the write requests so far. The process is killed after its write landed and before it heard so. After the restart it finds its record and sends nothing. Of the four appends, one was refused because the other machine had written first, and was sent again on top of that machine's line.

The service in the demonstration is a small imitation. If you have an Exograph binary, the same steps run against the real thing in a temporary folder, with the same output:

```sh
python3 -m integrations.exograph.worker_write.demo --exograph path/to/exograph
```

## Use it from a launcher

1. Copy [settings.json](fixtures/settings.json) to a folder that workers cannot write to, and adapt it. Keep the file closed to writes by others (`chmod 600`).
2. For each attempt the launcher writes a task file like [format.task.json](fixtures/format.task.json). The worker's own output is the result file, like [format.result.json](fixtures/format.result.json).
3. After the worker has exited, and with its credential set only for this command, run

```sh
python3 -m integrations.exograph.worker_write preview --settings settings.json \
  --task task.json --result result.json --current-revision "$(git rev-parse HEAD)" > preview.json
```

4. The operator reads `preview.json` and decides, from an account that workers cannot use. This needs no credential and contacts nothing.

```sh
python3 -m integrations.exograph.worker_write decide --settings settings.json \
  --preview preview.json --approver person:oscar --approve    # or --reject
```

5. The launcher or the operator commits with the same task and result.

```sh
python3 -m integrations.exograph.worker_write commit --settings settings.json \
  --task task.json --result result.json --current-revision "$(git rev-parse HEAD)" ||
  echo "memory needs an operator" >&2
```

Take the exit status of build checks before this step and use only that one afterwards. `commit` can be repeated at any time.

A launcher in Python can use the hook instead. It adds the deadlines, the cooldown and the ownership checks of [workers/memory](../../../workers/memory/README.md).

```python
from integrations.exograph.worker_write import Writer, postflight
from integrations.exograph.worker_write.settings import load_settings
from integrations.exograph.worker_write.task import load_task

writer = Writer(load_settings(path), current_revision)       # a function returning the commit
session = supervisor.session(attempt_id, leases.heartbeat)
report = postflight(session, writer, load_task(task), result, notify_operator)
if checks_passed and report.continue_task:
    leases.complete(attempt_id)
```

Without an approval the hook prepares the preview and stops. `notify_operator(outcome)` then gets it in `outcome.preview`. The report is coarser: `denied` covers every handoff that is not approved in its current form, and `degraded` a duplicate or an outage. Send neither the outcome nor the report to the worker. `continue_task` is false only if the attempt itself was cancelled or replaced.

### Switch it off

Set `"enabled": false` in the settings file. The next command prints `{"status": "disabled"}`, exits 0 and reads no other file, credential or service. A launcher that keeps a `Writer` has to load the settings again. To stop a single handoff, record a `--reject`. It is looked up again right before every write.

## Settings

| Field | Meaning |
| --- | --- |
| `enabled` | Only `true` turns it on. Without it, no other field is read |
| `endpoint` | The one service. HTTPS, unless `allow_loopback_http` is `true` for a disposable fixture |
| `ca_file` | Optional private certificate authority |
| `journal` | Local SQLite file, shared by all writers on one machine |
| `approvals` | The operator's decisions, one JSON object per line. The last one for a handoff counts |
| `owners`, `approvers` | `person:` names. Owners make decisions, approvers allow writes |
| `workers` | For each `agent:` identity its one `vault` (`team/…`), its `repositories` and `token_env` or `token_file` |

Relative paths start at the settings file. The service must report exactly the configured identity for the token, with no person or other agent in front of it, and list the vault as writable. Otherwise nothing is written.

## The task file

Everything in it comes from the launcher. Copying worker output into it would let the worker vouch for itself.

- `attempt` holds the fields of the [draft's](../drafts/README.md) `Attempt`. `issue` is the issue number, `actor` the worker's identity and `revision` a full commit ID. Attempt IDs must be unique within a run.
- `topic` names the question in the [policy's](../policy/README.md) form. Records with the same topic are compared.
- `events` are [v1 events](../../../contracts/events/README.md), and `decisions`, `reproductions` and `anchors` the evidence records of the draft.
- `sources` says for each piece of evidence who produced it (`author`), what it goes back to (`origin`) and whether everyone who reads the vault may see it (`shared`). `conversation` and `repository` are optional. Evidence without an entry cannot be cited.

## What an approval covers

The digest covers the whole `preview`: the content, the evidence behind it, the commit, the worker's identity, the server, vault and note, and the parts that will not be saved. A change to any of these gives a new digest, and `commit` answers `approval_mismatch`. If a record that disagrees has been saved since, the new preview shows it under `related` and links it in `disagrees_with`.

| `status` | Meaning |
| --- | --- |
| `saved` | The record is in the note, under this worker's name. Also after a repeated delivery |
| `needs_approval` | There is no approval for this content. `reasons` says why |
| `approved` | `preview` only. `commit` would save it |
| `rejected` | The operator declined, or the content broke a rule |
| `duplicate`, `no_record` | There is nothing new to save |
| `denied` | The credential, identity, vault or repository does not fit |
| `unavailable` | The service or a local file could not be read. Nothing was written |
| `unresolved` | Read the note before doing anything else. Running `commit` again does that |
| `not_attempted` | Hook only. The supervisor stopped first, for example in a cooldown |
| `disabled` | It is switched off |

`written` is `true`, `false` or `null` for unknown. The exit status is 1 for `denied`, `unavailable` and `unresolved`, 2 for unusable input and 0 for the rest. The output of `commit` is safe to log. The output of `preview` holds the content and the server address, so give it only to the operator.

## How it avoids double and lost records

- A handoff's key comes from repository, issue, run and attempt. If a record with that key is there, nothing more is written. If its content is different, the answer is `unresolved` and both the record and the note stay as they are.
- The coordinator's IDs come from the key and the approved digest. They are the same after a restart, on another machine and with a lost journal.
- Before each append the note, the other records of the repository, the approval and the current commit are read again. The append then names the checksum of the note it was checked against, so a writer in between makes it fail instead of being overwritten. There are at most two appends per run.
- The author is the one the service stamped on the line that was read back, never a name in the text.

## Limits

- Whoever can write the approvals file can approve. The command checks that other accounts cannot, but it cannot tell a worker from Factory if both run under one account. Use separate accounts.
- `failed` and `rejected` approaches and the outcome are shown to the operator and **not saved**, because the policy has no fields for them. The preview lists them under `not_saved`.
- One record has to fit the service's 2,000 characters. A larger one is rejected as `record_too_large`. Shorten the text or cite less.
- The issue's own note is read directly. Records of other issues come from the service's search, which can lag behind by a few seconds, so a very recent duplicate or disagreement there can be missed.
- A line that looks like a record and is not readable stops all writes for that repository until an operator has looked at it.
- The service requires a source in its own vault or an "owner fiat" marker. The record uses the marker with the words "approved by a Factory operator". The evidence is in the record's citations.
- While the hook prepares a preview, a failure of the service appears in the `Report` only as `no_approval`. The operator's outcome has the real reason.

## Possible next steps

These would change other directories and are proposals only. The policy could take `failed` and `rejected` entries, each with its scope and citations, so that they can be screened and saved. Input: a candidate with `"rejected": [{"approach": "Export rows as CSV", ...}]`. Expected: the same dispositions as for `finding`, and `invalid_field:rejected` for a malformed entry.
