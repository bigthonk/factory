# Rehearse a reader credential renewal while queued workers keep starting

Run offline from the root of a Factory checkout with Python 3.9+.
The example imports the local Factory packages and the standard library.
No account, live service, external endpoint, model call, or installation step is
required. Everything runs against the
[disposable loopback server](../../integrations/exograph/client/fixture_server.py),
isolated temporary homes, and a controlled integer clock.

```sh
(
  set -eu
  test_home="$(mktemp -d)"
  export HOME="$test_home"
  trap 'python3 -c "import shutil, sys; shutil.rmtree(sys.argv[1])" "$test_home"' EXIT
  python3 -m unittest discover -s examples/replay
  python3 -m unittest discover -s integrations/exograph/renewal
  python3 -m unittest discover -s workers/outage_drill
  python3 -m unittest discover -s examples/reader_rotation -v
  python3 -m examples.reader_rotation
)
```

Expect all four suites to end in `OK`, followed by one sanitized JSON report
with `"state": "passed"`, `unique_assignments: 6`, `total_launches: 6`, and
`writes: 0`. The CLI exits `0` only when `"state"` is `"passed"` and exits `1`
for `"failed"` or `"unknown"` outcomes. All results are synthetic.

## Default rehearsal sequence

The default rehearsal composes the [renewal monitor](../../integrations/exograph/renewal/),
the [read-only worker hook](../../integrations/exograph/worker_read/),
the [memory supervisor](../../workers/memory/), and the
[outage drill](../../workers/outage_drill/) conventions over one synthetic
repository (`sample/export`), vault (`team/smoke`), and read-only scope:

| Second | Step | Renewal state (`loss_at`) | Active gen | Cache / reason | Launches | Verified evidence |
| ---: | --- | --- | ---: | --- | ---: | --- |
| 100 | `baseline` | `warning` (400, `[300]`) | 1 | `cold` / `ok` | 1 | `handoff:1` (`CSV`) |
| 105 | `warm-before-rotation` | `warning` (400) | 1 | `warm` (age 5) / `cached` | 1 | `handoff:1` (`CSV`), fresh status only |
| 350 | Stage gen 2 | `warning` (400, `[300, 60]`) -> `covered` (800, `[]`) | 1 | Fresh project check (`handoff:2`) | 0 | Queued for assignment boundary |
| 355 | `post-cutover` | `covered` (800) | 2 | `1->2:activated`, `cold` / `ok` | 1 | `handoff:2` (`JSON Lines`) |
| 356 | Retire gen 1 | `covered` (800), reader 1 `revocation` | 2 | Fresh session probe -> HTTP 401 | 0 | Retained `credential_refused` |
| 360 | `warm-after-rotation` | `covered` (800) | 2 | `warm` (age 5) / `cached` | 1 | `handoff:2` (`JSON Lines`), fresh status only |
| 365 | `post-cutover` (redelivery) | `covered` (800) | 2 | `bypassed` / `duplicate` | 0 | Deduplicated, 0 launches |
| 366 | `fallback-disabled` | `covered` (800) | 2 | `bypassed` / `disabled` | 1 | No brief, build passes |
| 400 | `after-old-deadline` | `covered` (800) | 2 | `cold` / `ok` | 1 | `handoff:2` (`JSON Lines`) |

## Using this from the existing workflow

Use this rehearsal before changing a launcher's credential rotation, cache
invalidation, or supervisor reset flow, and follow the same boundaries in a
real trusted launcher:

1. **Monitor coverage outside the assignment path.** Feed a sanitized,
   single-scope inventory to `integrations.exograph.renewal.report` on a timer
   and after refresh or revocation events. Do not add an unverified or
   wrong-project candidate to the scope's coverage inventory.
2. **Stage and verify before switching.** The replacement must already have
   started and have more than 60 and at most 3,600 seconds remaining. A
   future start returns `credential_ineligible` before any request. Retry
   once the grant starts. Open a fresh read-only client session
   with the replacement credential. Reject any previously issued or revoked
   credential value (tracked only by digest). Check `identity_trust == "credential"`,
   a distinct authenticated identity, `role == "reader"`, the exact target vault,
   empty `write_vaults`, the expected server release, the exact project note
   path (`factory/<owner>/<project>/handoffs.md`), and one current decision
   with a fresh citation. This example gives each new decision a unique
   handoff number. It rejects ambiguous notes and previously used citations.
   A second staging request returns `cutover_pending` until the first
   candidate activates or is discarded.
3. **Cut over only at the assignment boundary.** Queue a verified replacement
   and apply it only before starting a new assignment, never mid-attempt:
   - re-check that the staged generation is still authorized under the renewal
     monitor (keep it pending if only waiting for skew-adjusted activation;
     abandon it and exclude it from actionable coverage if revoked, expired, or
     under unknown skew),
   - switch `MemoryConfig` to the new generation's `identity` and `secret_ref`,
   - invalidate the old cache, drop the former reader from future coverage,
     and suppress old citations if the project note rolls back, and
   - call `supervisor.credentials_replaced()` so a latched refusal clears cleanly.
4. **Retire and prove refusal of the old credential.** Only after cutover
   activates, withdraw the old grant and probe it in a fresh session. Retain
   only sanitized refusal metadata (generation alias, timestamp, HTTP 401
   `credential_refused`) and record the refusal in the renewal inventory. An
   inconclusive outage probe (`state="unknown"`) may be retried within a small
   probe bound until explicit refusal is confirmed; clear the retired secret
   immediately on confirmation or bound exhaustion.
5. **Keep workers isolated and able to run without memory.** Pass only
   `result.untrusted()` (`memory_brief`) to the child worker, keep provider
   direct memory access `disabled` per [provider isolation](../../providers/memory/README.md),
   and never pass tokens, `secret_ref` values, endpoints, or raw server errors
   in worker inputs, environments, logs, or receipts. After a separately
   approved live rotation, verify a fresh worker through
   [runtime status](../../integrations/exograph/runtime_status/).

## Access boundaries

- **Read-only scope**: the launcher rejects any staged principal with non-empty
  `write_vaults`, unexpected `vaults`, non-`reader` role, reused identity or
  previously issued credential, or wrong project note path, and re-enforces
  the same exact-vault, read-only, release, and note-location checks on every
  fresh assignment read via `worker_read.preflight(..., project=...)`. The
  fixture asserts `writes == 0` and only `status` and `read` tool calls.
- **Authorization-bound cache**: cache receipts pin `(generation, MemoryConfig,
  project, checked, auth_until, sha256(bytes))` privately inside the launcher.
  A warm entry saves a note read. Each hit still requires a fresh supervised
  session and a successful read-only status check (four HTTP requests including
  setup and teardown). A refusal, changed scope or outage discards the entry
  and the worker proceeds without memory. The default TTL is 10 controlled
  seconds, measured from the original read. A hit never extends it. Warm hits
  are refused if `now >= auth_until`, if the generation is revoked, if clock
  skew is unknown, if the clock rolls back, if `age >= ttl`, or if a cutover
  activated a new generation. The launcher checks authorization again after
  a fresh read and the final `owns(attempt)` lease check. With unknown skew,
  a successful online read can serve only that same controlled second within
  the broker lifetime. It cannot populate the cache.
- **Credential containment**: the launcher uses `Secret` containers. The
  disposable fixture holds raw synthetic credentials in memory, including
  request headers. Never export its request log. Worker subprocesses run with
  `python3 -I -S`, an empty temporary `HOME`, and only `memory_brief` on stdin.
- **One launch per assignment**: redelivered attempts return `duplicate` with
  zero launches; lost or unknown leases return `superseded` or
  `ownership_unknown` with zero launches.

## Missing data vs negative results

Read `brief` and `citation` to check what the worker received and cited.
The `coverage` field describes how much of the **current note** was checked
on this assignment. For example, at second 105 the launcher returns
`reason="cached"`, `brief=true` and `citation="handoff:1"`. The worker
successfully used the cached decision. Coverage remains `"unknown"` because
the launcher checked the reader's status without rereading the note. Only
a complete fresh lookup can establish a negative result.

| Surface | Missing or indeterminate data | Negative result |
| --- | --- | --- |
| Launcher renewal check (`monitor`) | `state="unknown"` for unknown skew, missing or stale receipts, clock rollback or invalid inputs | `state="uncovered"` for confirmed loss of coverage through expiry, revocation or refusal |
| Fresh worker preflight (`worker_read`) | `coverage="unknown"` (`not_found`, `unavailable`, `timeout`, `credentials`, `denied`) or `coverage="partial"` (`partial`, `stale`) | `coverage="complete"` with `reason="no_hits"` (authorized project note was read completely and contained no matching records) |
| Staged verification (`stage`) | `state="unknown"` for a missing note (`note_missing`), partial or ambiguous evidence (`lookup_unverified`), or outage (`validation_unavailable`) | `state="failed"` for a complete read with no match (`no_hits`), access or lifetime mismatch, refusal, or stale citation |
| Prior refusal probe (`retire_prior`) | `state="unknown"` (`probe_incomplete` on HTTP 503 or transport failure; never treated as refused) | `state="refused"` (explicit HTTP 401 `credential_refused`) vs `state="still_accepted"` (old grant still returned HTTP 200) |

## Limitations and unverified conditions

- **Offline synthetic simulation only**: uses the disposable loopback
  `FixtureServer`, synthetic decisions, and a serial single-launcher process.
  No live Exograph server, real credential broker, real model provider,
  deployment hook, or production rotation is exercised.
- **Freshness**: a status check verifies the reader at the time of the check.
  It cannot detect a note edit, a change to note visibility within the vault,
  or a revocation after the check. Use `ttl=0` to read the note on every
  eligible assignment. The fixture assumes a fixed project and vault with
  one decision per note and unique citation numbers across revisions.
- **Controlled vs real clocks**: renewal windows, cooldowns, cache age, and
  controlled broker lifetimes use the synthetic integer clock; HTTP deadlines
  and `resolve_secret` wall-clock bounds use real time.
- **Concurrency and crash recovery**: multi-dispatcher coordination, durable
  cross-process deduplication, OS-level process sandboxing, and provider
  runtime isolation are outside this example and remain launcher responsibilities.
