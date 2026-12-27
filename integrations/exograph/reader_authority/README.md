# Check a disposable reader before releasing a worker brief

From the Factory root, with Python 3.9+ and the standard library, run

```sh
python3 -m unittest discover -s examples/replay
python3 -m unittest discover -s integrations/exograph/reader_authority
```

The focused suite uses temporary homes, a disposable MCP server on loopback
and a protocol fixture for the audit module. It needs no account or model.
To repeat with a trusted local copy of the
[Exograph access audit](https://github.com/bigthonk/exograph/tree/581beaa2da6d2eead86b224d733233c15091fd3e/scripts/access-audit),
set `AUDIT` to the absolute path to `scripts/access-audit/audit.py` in that
checkout, including its hosted-smoke dependencies, and run

```sh
python3 -B -m integrations.exograph.reader_authority.test_reader_authority --audit "$AUDIT"
```

| Synthetic case | Wrapper result | Memory passed to a child |
| --- | --- | --- |
| Existing reader succeeds despite three write grants | `policy_mismatch` | None |
| Revoked after a successful attempt | `denied` | None |
| Omitted write list, missing note or unconfirmed close | `indeterminate` | None |
| Complete note with no matching records | `no_hits` | None |
| Exact delegated chain, one read grant, zero writes | `handed_off` | One untrusted claim citing `handoff:2` |

## Opt in from a trusted launcher

Use the Python wrapper in place of the [worker read hook](../worker_read/)
for this attempt. Keep provider memory disabled. Start in a clean interpreter
with only trusted imports. Load the reviewed audit module once in the parent.
The audit script adds its hosted-smoke directory to the import path.
Never let a task choose code, policy, endpoint, settings, broker or catalog.

```python
import importlib.util
from dataclasses import replace
from integrations.exograph.preflight import Query
from integrations.exograph.reader_authority import preflight

def load_audit(trusted_path):
    spec = importlib.util.spec_from_file_location("access_audit", trusted_path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module

def prepare(task, request, config, audit, policy_path, approved_url, broker, catalog):
    query = Query(task["repository"], task["issue"], task["revision"], tuple(task["paths"]))
    additions = []
    state = preflight(query, config, expected_endpoint=approved_url, policy_path=policy_path,
                      audit=audit, broker=broker, catalog=catalog, handoff=additions.extend)
    if state == "handed_off":
        request = replace(request, untrusted=request.untrusted + tuple(additions))
    return state, request
```

Use a fresh request each time. Check the assignment and lease before dispatch.
Pass only the resulting request to the isolated worker. Follow the existing
[environment and provider controls](../../../providers/memory/), including
a clean home and an explicit environment allowlist. Keep credentials out of
child environments, files, arguments, logs and stdin. The wrapper starts no
process. The callback runs in the parent after the session closes and the
local secret copy is cleared. `handed_off` means the callback returned,
without proving child receipt. On `handoff_unknown` reconcile a callback
failure before retrying anything.

Use `retrieval_only` [settings](../../../providers/memory/settings.py), an
independently approved exact HTTPS MCP URL including path, a broker returning
a short-lived `Secret`, and the reader's public claim catalog and plain note
format. Only explicit loopback fixtures may use HTTP. Supply a private policy
file independently of status. Here is a synthetic example.

```json
{"organisation":"smoke","chain":["person:sample","agent:smoke-reader"],
 "required_reads":["team/smoke"],"allowed_writes":[]}
```

The configured identity must end the exact chain. Require just the configured
vault and allow no writes anywhere. The wrapper also refuses extra reads,
which the upstream comparison permits. A different policy, identity or grant
yields `policy_mismatch`. Authentication or access refusal yields `denied`.
Unavailable inputs, rate limits, incomplete evidence and stale checks yield
`indeterminate`. A missing note says nothing about whether a decision exists.
Disabled settings skip all work. Never fall back to an unchecked reader.
Ordinary dispatch, review and approval rules still apply without memory.

## Boundaries

* The wrapper uses the audit's `policy_file` and `compare` in process. It
  accepts no stored report, CLI exit code or separate credential for a read.
  Factory's hosted client binds one broker resolution and one MCP session
  to both checks and the intervening read. Only `status` and `read` tools
  run. The index role cannot establish write scope.
* This local adapter uses the hosted client's internal read parser hook and
  session ID because typed status omits the organisation and normalizes missing
  lists. Recheck compatibility on upgrades. It uses Factory's TLS and session
  handling, without the audit CLI's anonymous and post-close pings. Require a
  trusted endpoint and a confirmed session deletion. Each request has a
  one-second timeout. A five-second freshness window covers session setup
  through release. Permissions can still change afterward.
* This is a point-in-time check of reported vault access. It cannot prove
  server enforcement, repository isolation or future access. A service that
  couples team reads and writes cannot satisfy this example. Do not loosen
  the policy to make it pass. The default tests simulate delegation. They
  do not exercise a production service, a live launcher or a model.
* This opt-in path reuses the existing snapshot and brief rules. It has no
  supervisor retries, lease management or stamped-note projection. Neither
  the reader in #77 nor any installed launcher is changed.
