# Hosted Exograph client

A worker can ask a hosted [Exograph](https://github.com/bigthonk/exograph) service what others decided, and append a note of its own. This client speaks MCP over Streamable HTTP. **It is off unless you turn it on**, and nothing else in Factory uses it yet. The [offline replay](../README.md) beside it is unchanged.

It needs Python 3.9 or newer and only the standard library.

## Try it

From the repository root:

```sh
python3 -m integrations.exograph.client.smoke
```

This starts a small imitation of the service on loopback, with invented notes and a random token, and walks through every tool. It ends with:

```text
{"step": "append to a stale copy", "result": {"kind": "conflict", "reason": "stale_checksum", "operation": "note_append"}}
{"step": "write without permission", "result": {"kind": "denied", "reason": "refused", "operation": "note_append"}}
{"step": "close", "result": {"kind": "invalid_request", "reason": "not_open", "operation": "status"}}
{"step": "passed", "service": "fixture"}
```

If you have an Exograph binary, run the same steps against the real thing. It gets a temporary root on loopback, which is removed afterwards. The last line then says `"service": "exograph"`. The smoke command has no option for any other service.

```sh
python3 -m integrations.exograph.client.smoke --exograph path/to/exograph
```

## Use it

```python
from integrations.exograph.client.hosted import ClientConfig, HostedClient, secret_from_env
from integrations.exograph.client.model import Observation, UncertainWrite

config = ClientConfig(enabled=True, endpoint="https://memory.example/mcp")
with HostedClient(config, secret_from_env("WORKER_A_MEMORY_TOKEN")) as memory:
    page = memory.search("queue format", vaults=["team/demo"], detailed=True)
    note = memory.read(note="queue.md", vault="team/demo")
    try:
        memory.note_append(
            "queue.md", vault="team/demo", expected_checksum=note.location.checksum,
            observations=[Observation("decision", "Use JSON Lines", "stated", unsourced="demo")])
    except UncertainWrite:
        ...  # Read the note again before deciding. Never just repeat the call.
```

| Call | Returns |
| --- | --- |
| `status()` | `Status`, with who the service says this worker is and the vaults it reaches |
| `search(query, ...)` | `SearchPage` of `Hit`. `incomplete` names what the service left out |
| `read(note=... \| repo=... \| anchor=...)` | `Document` |
| `links(note=... \| repo=...)` | `LinkPage` of `Link` |
| `note_append(note, vault=..., ...)` | `AppendReceipt`. Give `title` to create a note, or `expected_checksum` to add to one |

The types are in [model.py](model.py). Retrieved text is untrusted evidence. It grants no permission to act.

- **One client is one worker.** The second argument is a function that returns that worker's token. It is called on each `open`, and `close` drops the token. `secret_from_env` and `secret_from_file` cover the common cases. The file must be closed to other users.
- **One call at a time.** A second call from another thread fails at once as `busy`. To end a call early, pass `cancel=Cancellation()` (from [wire.py](wire.py)) and call its `cancel()` from any thread.
- **`close` never raises.** It cancels a running call, ends the session and returns whether the service confirmed that.
- **`transport` replaces the network** in tests. It receives the credential, so give it only code you trust.

## When a call fails

Every failure is a `ClientError` with a `kind`, a finer `reason` and a `diagnostic()` that is safe to log.

| `kind` | Meaning |
| --- | --- |
| `disabled`, `configuration`, `invalid_request` | The client is off, a setting or secret is unusable, or the request is wrong |
| `authentication` | The credential is unknown, expired or revoked |
| `denied` | The worker is known and may not do this |
| `not_found` | Nothing by that name is visible to this worker |
| `conflict` | The note or index changed since it was read |
| `busy` | Too many calls, requests or sessions. `retry_after` has the wait in seconds, if the service gave one |
| `unavailable` | No whole answer, a server fault or a lost session |
| `unsupported` | No shared protocol version, not an MCP endpoint, not Exograph, or a redirect |
| `protocol` | An answer that breaks the contract or the size limit |
| `cancelled` | A read that was cancelled, or a write cancelled before it was sent |
| `uncertain_write` | The append was sent and nothing settles whether it landed |

**Nothing is retried**, reads included. A write that was sent is reported as anything other than `uncertain_write` only if the answer shows it was turned away before it could land. A timeout, a cancellation, a cut connection, a `5xx`, the tool error `internal` and an unreadable receipt are all uncertain.

## Limits

| Setting | Default | Highest |
| --- | --- | --- |
| `timeout`, for one request from name lookup to last byte | 10 s | 600 s |
| `write_timeout`. The service may wait 30 s for its write lock | 40 s | 600 s |
| `max_request_bytes` | 256 KiB | 16 MiB |
| `max_response_bytes` | 2 MiB | 16 MiB |

After a timeout or a cancellation the client takes up to one more second to tell the service that it stopped waiting. A server cannot stretch a limit by sending slowly.

- Certificates and host names are always checked, and there is no setting to turn that off. `ca_file` trusts a private authority instead of the system's list.
- Plain HTTP works only for a loopback IP address, with `allow_loopback_http=True`. It is meant for disposable fixtures.
- The credential goes to the configured origin and nowhere else. Redirects are refused, and proxy variables such as `HTTPS_PROXY` are ignored.
- Errors, `repr` and `diagnostic()` never contain tokens, the endpoint, note text or server messages. Tools that record the local variables of a traceback can still see them, so keep those off in workers.

It has no resumption of a cut event stream, and no way to list tools or call any but the five above. An older service that supports only protocol `2024-11-05` is refused.

## Tests

```sh
python3 -m unittest discover -s integrations/exograph/client
python3 -m unittest discover -s integrations/exograph
python3 -m unittest discover -s examples/replay
```

These run 46, 7 and 4 tests and each prints `OK`. They need no network or account and use fake transports and loopback servers. The two HTTPS tests create a throwaway certificate with `openssl`, and are skipped without it.

## A possible next step

The replay's `preview()` could take its records from this client. That needs a shared format for an attributed claim, which does not exist yet, so it is left as a proposal: one `Hit` with `detailed=True` has the author (`actor`), the value (`text`), the source (`location`) and its corrections (`superseded_by`).
