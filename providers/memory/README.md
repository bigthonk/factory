# Memory access for each worker

Gives one worker attempt a memory mode, chosen by the operator and independent of the provider or model. The adapter decides how each client may reach a hosted Exograph server, builds the client's arguments and environment, and takes the credential away again. It has no network client and starts no process. The server and credentials here are synthetic.

From the repository root, with Python 3.9 or newer, run

```sh
python3 -m unittest discover -s examples/replay
python3 -m unittest discover -s providers
python3 -m unittest discover -s providers/memory
python3 -m providers.memory.demo
python3 -m providers.memory.matrix
```

Expect 4, 53 and 73 passing tests respectively. Two memory tests need Linux and a user other than root, and are skipped elsewhere. The demo prints

```text
worker                   state     path     why
disabled claude          disabled  none     -
disabled codex           disabled  none     -
disabled gemini          disabled  none     -
disabled grok            disabled  none     -
retrieval_only claude    ready     direct   -
retrieval_only codex     ready     handoff  only_named_servers_unmet, hidden_from_children_unmet
retrieval_only gemini    ready     handoff  secret_by_reference_unmet, only_named_servers_unmet, hidden_from_children_unmet
retrieval_only grok      ready     handoff  only_named_servers_unmet, hidden_from_children_unmet
approved_write claude    ready     handoff  writes_stay_with_factory
approved_write codex     ready     handoff  only_named_servers_unmet, hidden_from_children_unmet, writes_stay_with_factory
approved_write gemini    ready     handoff  secret_by_reference_unmet, only_named_servers_unmet, hidden_from_children_unmet, writes_stay_with_factory
approved_write grok      ready     handoff  only_named_servers_unmet, hidden_from_children_unmet, writes_stay_with_factory
outage codex             degraded  none     memory_unavailable
checkout server grok     refused   none     personal_server_configured
write before approval:   pending
write after approval:    written
```

The last command prints the matrix below.

## Modes

| Mode | Worker | Factory |
| --- | --- | --- |
| `disabled` (default) | No memory | Never asks for the credential |
| `retrieval_only` | A brief, or a read-only connection | Reads the configured vault |
| `approved_write` | A brief | Also sends each write an operator approved |

Operator settings ([sample](fixtures/operator.json)) name an `endpoint`, a `vault`, an `identity` and a `secret_ref`. All four are required unless memory is disabled. There are no default values and no second server to try. The endpoint has to be `https` and not loopback. A disposable local fixture needs `allow_loopback_fixture: true`. Load the file from a place that issue authors and agents cannot change, as with the [provider settings](../README.md).

`secret_ref` is a name for the operator's broker to look up. A credential has to have between one minute and one hour left, both when it arrives and when a direct client gets it. A direct client loses memory when the credential expires, and is not given another. Never put a token in this file. Errors name the field and do not repeat its value.

## Which path each client gets

A direct connection means the client holds the credential and talks to the server. On the handoff path Factory holds it, reads before the worker starts and passes on a brief. A direct connection needs every row to be a yes. These answers come from the vendors' documentation, read on 2026-12-25.

| Requirement | Claude Code | Codex CLI | Antigravity CLI | Grok Build |
| --- | --- | --- | --- | --- |
| Hosted HTTP servers | [Yes](https://code.claude.com/docs/en/mcp): `type: http` with `url` and `headers` | [Yes](https://learn.chatgpt.com/docs/extend/mcp): `mcp_servers.<id>.url` | [Yes](https://antigravity.google/docs/mcp): `serverUrl` with `headers` | [Yes](https://docs.x.ai/build/features/mcp-servers): `mcp_servers.<name>.url` |
| Credential by reference | [Yes](https://code.claude.com/docs/en/mcp): `${VAR}` expands in `headers` | [Yes](https://learn.chatgpt.com/docs/extend/mcp): `bearer_token_env_var` | [Not documented](https://antigravity.google/docs/mcp): examples put the token itself in the file | [Yes](https://docs.x.ai/build/settings/reference): `bearer_token_env_var` |
| Loads only named servers | [Yes](https://code.claude.com/docs/en/cli-reference): `--strict-mcp-config`, with account connectors and artifacts turned off | [No](https://learn.chatgpt.com/docs/config-file/config-advanced): `--ignore-user-config` skips the user's file, but system settings still load | [Not documented](https://antigravity.google/docs/mcp): global, workspace and plugin files load, with no switch described | [No](https://github.com/xai-org/grok-build/blob/main/crates/codegen/xai-grok-pager/docs/user-guide/07-mcp-servers.md): project `.grok/config.toml` and `.mcp.json` are merged in |
| Hides it from child commands | [Yes](https://code.claude.com/docs/en/env-vars): `CLAUDE_CODE_SUBPROCESS_ENV_SCRUB=1`, with a separate process view on Linux | [Not documented](https://github.com/openai/codex/blob/main/codex-rs/linux-sandbox/README.md): variables can be filtered, but commands may keep a view of the parent's `/proc` | [Not documented](https://antigravity.google/docs/mcp): nothing about hiding a header value from commands | [Not documented](https://github.com/xai-org/grok-build/blob/main/crates/codegen/xai-grok-pager/docs/user-guide/18-sandbox.md): variables can be filtered, but reading the parent process is not covered |
| Limits tools per server | [Yes](https://code.claude.com/docs/en/permissions): `mcp__<server>__<tool>` permission rules | [Yes](https://learn.chatgpt.com/docs/extend/mcp): `enabled_tools` | [Yes](https://antigravity.google/docs/mcp): `enabledTools` | [Yes](https://docs.x.ai/build/settings/reference): `MCPTool(server__tool)` rules |
| **Path** | **Direct, if the checks below pass** | **Handoff** | **Handoff** | **Handoff** |
| Other servers kept out by | client setting | client setting and file check | file check | client setting and file check |

"Not documented" means those pages do not say. It does not mean that the client lacks the feature. No Codex, Antigravity or Grok session was run. A gap leads to a handoff with the same provider.

Claude Code gets a direct connection only if all of these also hold. Otherwise it gets a handoff and `path_reasons` says why.

- The launcher observed version 2.1.251 or newer on Linux. An unknown value counts as no.
- The launcher ran that client on that machine with a made-up credential, had it start a command, and saw that the command could read the credential neither from its own environment nor from the client's process. This is `Host.child_hides_secret`. The documentation is not enough.
- In the same way, a build that Factory started while the client was running could not read it from the client's process. This is `Host.sibling_hides_secret`. On Linux, processes of one user can usually read each other's environment, so expect to need a separate user.
- Nor could another worker running at the same time, on either path and with any provider, started the way Factory starts them on that machine. This is `Host.peer_hides_secret`. Workers that share an account will usually fail it.
- The mode is `retrieval_only`.
- The server says the credential reaches the configured vault, no other vault, and cannot write.

The current Exograph [access rules](https://github.com/bigthonk/exograph/blob/main/docs/CONTRACT.md) give an agent its own writable vault and the organization's vault. Its credentials therefore fail the last condition, and Claude Code gets a handoff too. The direct path is ready for a narrower credential.

The generated arguments were tried once with Claude Code 2.1.354 against a loopback server and made-up credentials. It connected only to the named server, ignored servers in the checkout and home directory, and hid `note_append`. With the child scrub off, a shell command could read the token, which is why the scrub is required. With it on, the client refused to start on that machine because [bubblewrap](https://github.com/containers/bubblewrap) was missing. **The scrub has therefore not been seen working**, that machine would get a handoff, and the demo's direct result rests on a made-up observation. These trials are not part of the tests.

## Using it from a launcher

```python
adapter = MemoryAdapter(load_config(path), broker, connect, retrieve, approve)
with adapter.open(attempt, checkout, home, host) as access:
    if access.state == "refused":
        ...  # pause for the operator and show access.found
    environment = access.environment(os.environ, pass_names=["CLIENT_LOGIN"])
    command = client_command + list(access.arguments)  # for Codex, after `codex exec`
    untrusted = access.untrusted()  # add to providers.contract.Request
```

| State | Meaning |
| --- | --- |
| `ready` | Memory is available on `access.path` |
| `disabled` | The operator turned memory off |
| `degraded` | Memory failed for `access.reason`. The worker can run without it |
| `refused` | The client could load a server Factory did not name. Do not start it |
| `cancelled` | The attempt was cancelled |

`broker`, `connect`, `retrieve` and `approve` belong to the operator. The [adapter](access.py) documents their shapes and [synthetic.py](synthetic.py) implements them. They should set their own time limits. Cancelling clears the credential, closes an open session and discards whatever arrives later, but it cannot interrupt a callback that ignores the close. The credential is always cleared before the session's `close()`, which may block, so `close()` cannot use it. `append` should raise `Rejected` only if the server refused before changing anything. Nothing is retried.

Each attempt gets its own credential request, session and state. It keeps the settings it was opened with. Replacing `adapter.config` affects only attempts opened afterwards. Moving to another provider is a new attempt, chosen by the [provider policy](../selection.py). It keeps the same endpoint, vault and identity, and its path is worked out again.

### Identity

Factory compares the identity the server reports with the configured one before it reads anything. The match must be exact, so a credential that acts for a person is refused. The attempt, revision, provider and model are Factory's own claims. `access.record()` keeps them under `attempt`, apart from `authenticated`, and a write sends them as `claimed`.

### Writes

`access.propose(note, lines)` describes a write and sends nothing. `access.commit(proposal)` asks `approve` for an approval of that exact proposal, including its server, attempt and revision. Only a `person:` name can approve. One adapter sends a proposal at most once, even if the attempt is closed and opened again. That memory ends with the process, so a launcher that restarts has to keep its own record. If the outcome is unclear the result is `uncertain`, and someone has to check the vault before trying again.

## Where the credential goes

| Place | Handoff | Direct |
| --- | --- | --- |
| Prompts, arguments, files and records | No | No, arguments name a variable |
| Client process | No | One environment variable, until `close()` |
| Commands the client starts | No | No, if the launcher's observation holds |
| Builds and tests Factory starts with `adapter.build_environment` | No | No, if the launcher's observation holds |
| Other workers running at the same time | No | No, if the launcher's observation holds |

Workers get a short list of ordinary variables, with `HOME` set to the directory that was checked. Anything else has to be named in `pass_names`, and that is the launcher's responsibility. All adapters in one process share a hash of each credential any of them received. They refuse a brief, a write, an attempt or a variable that contains one, even from another attempt or adapter. The hashes end with the process, so run the adapters of one Factory run in one process. Pass client output through `access.redact(text)` before storing it. Both find exact copies only. After `close()` the adapter cannot produce the environment again, but it cannot take a variable back from a running process, so stop the client first.

## Personal servers

Turning memory off must not leave a worker connected to someone's own server, so isolation applies in every mode. Claude Code has a flag for it. For the others the adapter also looks at the documented settings files and refuses the attempt if one could add a server. In a checkout, the file existing is enough. This will refuse Grok in any repository with an `.mcp.json`.

The file check has limits. It covers the checkout and, inside a Git repository, each folder up to its root. Start the client in the checkout. It cannot see settings delivered by a vendor's cloud administration, or a file added after the check. Run workers under an account that has no personal servers.
