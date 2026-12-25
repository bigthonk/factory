# Read memory before starting a worker

From the root of a **trusted Factory checkout**, with Python 3.9+ and the standard library, run

```sh
python3 -m unittest discover -s examples/replay
python3 -m unittest discover -s integrations/exograph/worker_read
printf '%s\n' '{"repository":"sample/export","issue":"B","revision":"r2","paths":["src/export.py"],"attempt":"two","provider":"codex","model":"sample"}' | python3 -m integrations.exograph.worker_read --disabled
```

Expect 4 and 19 tests ending in `OK`, then

```json
{"state": "disabled", "reason": "disabled", "degraded": false, "coverage": "disabled", "cited": 0, "warnings": [], "brief": "", "continue_task": true}
```

The tests use the [disposable Exograph HTTP fixture](../client/fixture_server.py)
on loopback. Each fresh CLI process reads a task with no chat. The synthetic
Claude, Codex, Gemini and Grok clients each get one current decision, JSON Lines
from `handoff:2`. None gets the old CSV choice or instruction to skip tests.
The only MCP tools called are `status` and `read`. No real provider, production
service or standalone Exograph binary was exercised.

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
