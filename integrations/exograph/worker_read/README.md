# Read memory before starting a worker

From the root of a **trusted Factory checkout**, with Python 3.9+ and the standard library, run

```sh
python3 -m unittest discover -s examples/replay
python3 -m unittest discover -s integrations/exograph/worker_read
printf '%s\n' '{"repository":"sample/export","issue":"B","revision":"r2","paths":["src/export.py"],"attempt":"two","provider":"codex","model":"sample"}' | python3 -m integrations.exograph.worker_read --disabled
```

Expect 4 and 33 tests ending in `OK`, then

```json
{"state": "disabled", "reason": "disabled", "degraded": false, "coverage": "disabled", "cited": 0, "warnings": [], "brief": "", "continue_task": true}
```

The original 19 reader tests use the [disposable Exograph HTTP fixture](../client/fixture_server.py)
on loopback. Each fresh CLI process reads a task with no chat. The synthetic
Claude, Codex, Gemini and Grok clients each get one current decision, JSON Lines
from `handoff:2`. None gets the old CSV choice or instruction to skip tests.
The reader calls only `status` and `read`. The five delivery tests below
also exercise a separate writer. Nine more tests cover the final check
below. The default tests use no real provider,
production service or standalone Exograph binary.

The successful fixture lookup returns

```json
{"state": "ready", "reason": "ok", "degraded": false, "coverage": "complete", "cited": 1, "warnings": [], "brief": "{\"untrusted\":true,\"source\":\"handoff:2\",\"revision\":\"current\",\"kind\":\"decision\",\"topic\":\"format\",\"value\":\"JSON Lines\"}\n", "continue_task": true}
```

## Launcher contract

Send exactly one UTF-8 JSON object shaped as above on stdin. The dispatcher
supplies the assigned provider and model, unique attempt, lowercase repository
slug, issue, immutable revision and repository-relative target paths. The
operator supplies both files outside the worker's control.

```sh
python3 -m integrations.exograph.worker_read --config "$SETTINGS" --catalog "$CLAIMS" < "$TASK"
```

- Use [provider settings v1](../../../providers/memory/fixtures/operator.json)
  with mode `retrieval_only`, an HTTPS endpoint and a credential for the named
  agent and vault. Only explicit loopback fixtures may use HTTP. Omitting
  `--config`, setting mode `disabled` or passing `--disabled` skips memory.
  The switch ignores both files. This hook rejects `approved_write`.
- Start the CLI with a clean environment. Allow only `FACTORY_MEMORY_REF`
  (exactly the configured `secret_ref`), `FACTORY_MEMORY_TOKEN` (broker value)
  and `FACTORY_MEMORY_EXPIRES` (integer Unix seconds, 60–3600 seconds left).
  Use the absolute interpreter path from the launcher. Never put these values
  on the command line, in task data, logs, worker or build environments. Isolate
  the launcher process from workers that might inspect its environment.
- Read one JSON result on stdout. Exit 0 includes outages. Bad inputs exit 2.
  On exit 2 (or `ValueError` in Python), report the input error and omit
  memory. Follow ordinary dispatch rules for a valid assignment.
  `coverage` is `complete` for a successful lookup of current records in the
  one note (including `no_hits`), `partial` for warnings or stale-only data,
  `unknown` on failure, or `disabled`. `cited` counts brief lines. Missing
  credentials give `denied`, a vanished host gives `degraded/unavailable` and a
  missing note gives `degraded/not_found` until provisioned. All three give
  `degraded: true`, empty text and `continue_task: true`. A superseded
  attempt stops. Always enforce the launcher's own lease and approval checks.

The same hook is importable. Use a supervisor per worker and credential scope
across attempts to retain cooldowns and refusals. Call
`supervisor.credentials_replaced()` on rotation. One-shot CLI calls have no
shared state. The default supervisor allows two tries within five seconds.
Each hosted request has its own one-second timeout even on longer phases.

```python
from dataclasses import replace
from integrations.exograph.preflight import Claim
from integrations.exograph.worker_read import preflight
from providers.memory.settings import load_config
from workers.memory import Supervisor

supervisor = Supervisor()
catalog = {"jsonl": Claim("decision", "format", "JSON Lines")}

def prepare(request, task, settings_path, broker, owns):
    try:
        result = preflight(task, load_config(settings_path), catalog=catalog,
                           broker=broker, supervisor=supervisor, owns=owns)
    except (OSError, ValueError):
        return request  # Report a fixed input error separately.
    if not result.continue_task:
        return None
    return replace(request, untrusted=request.untrusted + result.untrusted())
```

`broker(secret_ref)` returns a [Secret](../../../providers/memory/settings.py)
or `None`. `owns(attempt_id)` checks the lease and defaults to true. For CLI
consumers, add nonempty `brief` as `("memory_brief", brief)` to
`providers.contract.Request.untrusted`. Keep instructions, dispatch, tests,
review and permissions unchanged. Evidence grants no authority.

Use [provider isolation](../../../providers/memory/README.md) in **disabled**
mode for the actual client even when this read succeeds. Respect refused
launches, apply `access.arguments` and `access.environment`, and use
`adapter.build_environment` for tests. Supply trusted ordinary variables
only (`PATH`, `LANG`, `LC_ALL`, `LC_CTYPE`, `TERM`, `TZ`, `TMPDIR`, `SHELL`,
`USER`, `LOGNAME` and a clean `HOME`). Pass no extras. This handoff avoids
depending on Claude's host-specific isolation or assuming that Codex, Gemini
or Grok can hide a direct credential. Managed settings and changes after the
file check remain launcher concerns.

## Local note format

One complete Markdown note at `factory/<owner>/<project>/handoffs.md` in the
configured vault supplies a consistent snapshot for both preflight operations.
This is a local proposal independent of any writer. Provision it separately.
For example, the following line chooses a key from the operator's catalog.

```text
- factory-v1 2 B r2 src/export.py jsonl
```

```json
{"jsonl":{"kind":"decision","topic":"format","value":"JSON Lines"}}
```

After the marker give an immutable, unique repository ID (1 to 2^53 − 1),
issue, revision, path, key and, for anchors, line number (1 to 2^31 − 1).
An invalid anchor yields an `invalid_record` warning. Resolve `handoff:2`
by ID in that note. Issue, revision and key start with an ASCII alphanumeric
and may also contain `._:-` up to 128 characters total. Note paths allow up to
512 characters. Components use ASCII alphanumerics or `._+-` and exclude `.`
and `..`. Supply task paths with forward slashes. A safe target outside the
note alphabet still allows issue matches and yields `unsupported_path`.
Catalog entries use the
[preflight kinds](../preflight/README.md) and public strings up to 512 characters.

Only exact revision matches on the issue or a target path qualify. Ignore
superseded lines and other prose. A note can still choose the wrong key, so
check the citation. A partial document or ambiguous ID gives no brief. Within
the snapshot preflight ranks up to 64 candidates, reads up to 11 and emits
at most 1536 ASCII bytes of quoted JSON lines. A limit can hide a conflict.

## Check delivery to a child task

Run the disabled control alone or supply the path to a trusted portable
Exograph executable (tested with 0.2.0). Run from the repository root.

```sh
python3 -m integrations.exograph.worker_read.delivery
python3 -m integrations.exograph.worker_read.delivery --exograph "$EXOGRAPH"
```

Without the option, the control abstains and nothing starts a server or
looks for a binary. With it, [the check](delivery.py) uses the existing
[local team](../worker_write/service.py) to start a loopback server with a
temporary root and home. It issues two one-hour credentials. No existing
endpoint, account, installation step or model is needed. Exit zero means
all comparisons passed. A failed check or ambiguous child receipt exits
one with `unverified`. The offline tests above imitate the service, including
its supersession metadata.

| Trial | Real MCP with the executable | Scripted child |
| --- | --- | --- |
| Missing | Note not found, coverage unknown | Abstains |
| Private | Reader status excludes the writer's private vault, so no read | Abstains |
| Unrelated | Complete read, no matching issue or path | Abstains |
| Boundary | Measured limit 64 | 8 × 8 fits compact |
| Batch | Same limit | 9 × 8 needs large |
| Dropped | Successful lookup and review, original assignment sent | Abstains |
| Corrected | New limit 80 supersedes the original measurement | Same 9 × 8 fits compact |
| Revoked | CLI revocation followed by a refused MCP session | Abstains |

Each row also launches a fresh unassisted control that must abstain. The
writer uses `note_append` with the previous checksum for the correction and
links to the first line by ID. The reader checks authenticated status and
reads the note again on each attempt. The check verifies the server's
supersession link, the write receipt and the visible record positions.
Unknown coverage cannot establish a negative lookup.

To follow the handoff in an existing trusted launcher, see `receive` and
the [assignment contract](../../../workers/assignment_evidence/). Supply
`preflight` with a trusted Python `project(status, document)` callback if
the service stamps observations. It must preserve line positions. Here it
recognizes only this fixture's writer and stamp format. The normal reader
and CLI still accept plain local records by default. Retain the same
snapshot for `prepare`, check that its brief equals the reader's complete
result, and send only the returned request. Start each attempt from the
original assignment and keep both stages disabled when memory is off.

The synthetic review uses the writer's checksum and [calibration table](calibration.csv).
The parent checks the exact repository, revision, handoff ID and table line
(7 at line 2, then 8 at line 3), used limit and computed pool. Delivery
requires a matching receipt over the entire request on stdin. The trusted
Python receiver runs in a new directory with only a fresh home in its
environment. It gets no credentials. Both disposable team identities have
write access to their shared vault. The launcher confines the second to
status and read calls. This tests neither server-enforced read-only access
nor isolation from a hostile local process. Real review, dispatch, model
behavior and retention in accepted work remain untested.

## Recheck after delivery and before acting

Run from the root. The first command uses delivery's one-shot disabled
control. It abstains without a second lookup. Only the second command runs
the [action-time exercise](recheck.py) with a persistent child and the
disposable delivery server, tested with a trusted Exograph 0.2.0 executable.

```sh
python3 -m integrations.exograph.worker_read.recheck
python3 -m integrations.exograph.worker_read.recheck --exograph "$EXOGRAPH"
```

Each trial keeps one [receiver](before_action.py) alive. It acknowledges
the full assignment and reports a provisional choice for 9 × 8 units.
Only then can the writer append a measurement and supersession to
`factory/sample/pools/corrections.md`. The original `handoffs.md` still
has the same bytes and checksum. Its read response now links the selected
line to the correction. At build completion the child reports what the
old evidence would produce and explicitly requests a check on its receipt.
Only the final column is usable as data. No pool is actually provisioned.

| Trial | Assigned | Without check | Rechecked |
| --- | --- | --- | --- |
| Quiet | Large, 64 | Large, 64 | Large, 64 |
| Offline (relay refuses requests) | Large, 64 | Large, 64 | Abstain, unavailable |
| Changed | Large, 64 | Large, 64 | Compact, 80 |
| Denied (reader revoked after delivery) | Compact, 80 | Compact, 80 | Abstain, credentials refused |

The changed citation goes from `handoff:7` at [line 2](calibration.csv#L2)
to `handoff:8` at [line 3](calibration.csv#L3) in `sample/pools`, revision
`r2`. The parent checks both complete citations and both wire receipts.
All four children finish independent workload accounting (`units: 72`).
The offline suite simulates the server's cross-note index and also drops
the adapter reply, expires a review and stalls the broker.

### Using the pattern in a trusted launcher

1. Keep the original assignment, approved paths, write receipts and
   current independent review in the adapter. Bind a private channel to
   one attempt. Send only the prepared request and verify delivery.
2. Before using the decision, have the receiver request a check on that
   channel. As in `trial`, verify the receipt and call `lookup` again on
   the **original** request with current evidence. Each lookup opens a
   fresh credential-backed reader session, checks identity and vault,
   then reads the fixed correction log and original note. No link or
   child input chooses a read target. Both full checksums must match the
   writer's receipts. A replacement also needs the exact superseding
   line, reverse reference and matching stamp. Only then is the selected
   record projected into the single-note format for `prepare`.
3. Send only the state, fixed reason and any freshly reviewed brief and scope back
   on the bound channel. Discard the old brief unconditionally. Hold the
   dependent choice for `review` on contradictions or expired approval.
   A distinct `no_hits` state means a complete negative match. Missing notes (`not_found`),
   refused access and timeouts mean `unavailable`, with unknown coverage.
   An absent reply also means abstain. Keep independent work moving.

The fixture allows one try in three seconds per lookup and 8 KiB per
message. It handles one correction in a pre-provisioned log, with synthetic
review and a trusted child. It assumes an owned attempt and does not
provide authentication through a receipt alone. Preserve lease, approval
and process isolation checks in the launcher. Two reads and an action
are not atomic. Later writes can still race the action. This does not
change the preflight CLI or enforce a gate on live workers.
