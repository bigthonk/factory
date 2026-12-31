# Rehearse a memory outage

Run this from the repository root before changing a launcher or its refresh
policy. Python 3.9+ and the standard library suffice. The drill starts a
[disposable HTTP service](../../integrations/exograph/client/fixture_server.py)
on loopback, uses a temporary cache and launches short Python builds in an
empty home. It takes no endpoint, settings or account. All observations are
synthetic.

```sh
(
  set -eu
  export HOME="$(mktemp -d)"
  trap 'rmdir "$HOME"' EXIT
  python3 -m unittest discover -s examples/replay
  python3 -m unittest discover -s workers/memory
  python3 -m unittest discover -s workers/outage_drill -v
  python3 -m workers.outage_drill
)
```

Expect three suites ending in `OK`, then seven JSON lines. The last command
reports observations. Use the tests for pass/fail automation.

## Operator runbook

Inspect the rows in order. These checks use existing output only. For a
workflow that records equivalent observations, compare its sanitized
receipts privately. Leave the service, leases and cache untouched. Never
print a raw request, response, environment or cache file.

| Second | Transition | Read-only check |
| ---: | --- | --- |
| 0 | Healthy | Look for a cold lookup with requests, `ok`, complete coverage and `handoff:1`. The child checked the current CSV decision. |
| 9 | Service down, cache warm | Check age 9, zero requests and the same citation. Coverage is unknown. This establishes cached availability only. |
| 10 | Expired, refresh failed | Check age 10, `expired`, one request and `unavailable` from the simulated HTTP 503. Require `brief: false` and a null citation even though old bytes remain on disk. |
| 11 | Cooldown | Check `cooldown`, zero requests and no brief. The failed refresh did not renew the entry. |
| 15 | Recovery | Require new requests, `ok`, complete coverage and `handoff:2`. The child verified the new JSON Lines decision and current revision. An open connection or the old citation is insufficient. |
| 15 | Redelivery | Match the earlier `outage` attempt. Expect `duplicate` and zero launches. |
| 16 | Explicit disable | Check `bypassed`, disabled coverage, zero requests and no brief despite a recent successful read. |

Count six distinct builds, each with one launch and `pass`. Treat a failed
build as a failure regardless of memory. Compare `wait_ms` (real elapsed
preparation time, excluding build time) with the 500 ms supervisor budget.
The stall test holds a reply for up to four seconds and allows 400 ms of
scheduler slack beyond that budget. The restart tests replace the supervisor
with a malformed cache still present. A refused read must yield no evidence.
A successful read must replace the file with the new cited result.

If a row is missing, mark it unknown. Only `complete` with `no_hits` means
the scoped lookup found no matches. A missing note, refusal, timeout,
partial result or stale response cannot establish that. On an unexpected
brief, duplicate, excessive delay or unverified recovery, hold rollout,
report the attempt and fixed reason privately, and follow the operator's
existing disable procedure. Continue eligible work without optional evidence.
Check subsequent receipts for zero memory calls and keep normal build and
review gates. Never replay a build just to retry a lookup.

## Workflow and limits

Use [the drill](./__init__.py) alongside the [worker read hook](../../integrations/exograph/worker_read/).
It calls that hook with a shared [supervisor](../memory/) and the fixture's
read-only principal. Only the launcher handles the short-lived grant.
The worker gets the untrusted portion of a read-only provider request on
stdin. Its environment contains only a temporary home. The child checks
a JSON round trip independently of the citation. No provider or writer runs.

* The cache is a local example for one fixed repository, issue, revision,
  path, catalog and reader. A launcher receipt binds the original lookup
  second, settings and exact brief bytes. Only a complete successful brief
  can populate it. Reuse ends at age 10, including during the final lease
  check. Hits never extend the deadline. Refresh is demand-driven on the
  next attempt. Synthetic seconds drive age and cooldown. Network deadlines
  and grant lifetime use real clocks.
* Keep caches private to the trusted launcher and partition by the entire
  scope above, including credential generation. Invalidate on revocation,
  rotation or disable. A warm hit cannot detect an unseen revocation or
  changed note. Where access requires an online check, omit cached evidence.
  Keep provider isolation enabled and set direct memory access to
  `disabled` as described in the hook guide. Retain ownership and approval checks.
* The example models serial dispatch and supervisor restart within a single
  launcher. A new launcher has no trusted receipt. Use the real dispatcher's
  durable ownership and duplicate checks across crashes or concurrent
  dispatchers. Previously delivered context cannot be recalled. This drill
  does not verify production service health, filesystem stalls, actual
  provider isolation, a live timer or crash recovery. It installs nothing.
