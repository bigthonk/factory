# Review held claims after a dispatcher restart

Run once before considering a new assignment. This offline reader compares
the **pre-restart** [observer snapshot](../dispatch_observer/) with
authorized evidence from the new generation. It prints advice only. Keep
every observer hold in force until the existing owner independently
reconciles it. No report marks work eligible, edits leases, changes the
observer, matches launches (#196) or dispatches workers.

## Replay

From the repository root on a local POSIX system with Python 3.9+ run

```sh
(
  set -eu
  export HOME="$(mktemp -d)"
  here=operations/restart_reconciliation
  install -m 600 "$here/claims.json" "$here/evidence.json" "$HOME/"
  python3 -m unittest discover -s examples/replay
  python3 -m unittest discover -s operations/dispatch_observer
  python3 -m unittest discover -s operations/restart_reconciliation
  python3 -m operations.restart_reconciliation "$HOME/claims.json" "$HOME/evidence.json" --minute 66
  rm "$HOME/claims.json" "$HOME/evidence.json"
  rmdir "$HOME"
)
```

At minute 66 in [the example](evidence.json), Widgets issue 8 has a late
PR (20), so the recommendation is `hold`. Issue 9's running attempt b
gets `resume`. Issue 10 gets `release_review` following a confirmed exit
and a later negative GitHub check. Parts issue 10 stays held despite the
same attempt label and exit evidence because its east shard is missing.
The process test repeats an import with duplicate records. The integration
test reads a real synthetic lease row and replaces a negative observation
with the GitHub adapter's output, which changes the suggestion to a hold.

## Prepare the two files

Keep inputs and reports in a trusted private directory outside the checkout.
Use one producer stream per run and combine repositories only when authorized
to see all of them together. Both input files must be regular files owned by
the caller with no group or other access. Protect redirected stdout equally.
Use opaque IDs, omit task text and retain only needed fields. No account,
network, database access or writable state is needed by the command.

1. Preserve the observer's [version 1 claims.json](claims.json) before its
   heartbeat watermark advances to the new generation. Use a private copy,
   never roll back the original. Keep reporting partial coverage to the
   observer during recovery. Its snapshot remembers issue IDs only.
2. Build a local [evidence file](evidence.json). Set `previous` to the
   heartbeat stamp recorded with the old handoff and `generation` to the
   independently known higher restart generation. Under `projects`, use the
   same canonical repository keys. Supply trusted pre-restart bindings from
   issue string to all outstanding attempt IDs in `attempts`. Never infer
   them from a new lease or the issue number alone. Supply the nonempty
   `expected` shard roster independently of the responses.
3. In `shards`, supply one inventory per expected shard with the producer
   label, new generation, observation minute and boolean `complete`. Attest
   completeness only for a coherent view covering all old and current
   claims and retries. Include terminal records for the bound attempts.
   Use `issue`, `attempt_id`, `state` and `expires` from the authorized
   [lease history](../../workers/), scoped to that repository. For each
   attempt add independently confirmed `worker` status (`running`, `exited`
   or null if unknown). Expiry, cancellation, completion and silence do
   not establish process exit. Include the positive integer `pull` when
   publication by that attempt is known, even if GitHub has no link yet.
4. Collect the latest [GitHub outcomes](../../integrations/github/) after
   the inventories. Put that repository's JSON stdout from
   `python3 integrations/github/run.py` with the appropriate offline fixture
   or its equivalent under `github.data`. The example projects only needed
   issue fields. Use exact issue keys, normally decimal strings. The adapter
   does not identify the repository or worker in its output. Pair the file
   at collection time. Set `complete` true only after checking all pages
   and associations, including drafts and any work the adapter cannot link.
   Issue-level links alone cannot prove which attempt published a PR.
5. Use one minute clock and supply the current minute independently. Shards
   must postdate the saved queue, dispatcher and heartbeat watermarks. Use
   the oldest contributing GitHub minute for `observed`, strictly later
   than every shard observation. All new sources must be at most three
   minutes old, as in [refill](../../scheduling/refill/). Omit unavailable
   projects, shards, bindings or GitHub sources. For partial observations
   set `complete` false. A null payload is missing. Use empty collections
   only for verified absence.

## Interpret the result

Each repository lists source stamps and `gaps`. Each held issue has one
proposal keyed by issue, with attempt IDs, lease witnesses, PR numbers and
hold reasons. A null `pulls` means associations are unavailable. An empty
list records no observed links and is conclusive only with complete,
current coverage and a clear open issue. A publication receipt is checked
against these numbers in `associated`. Any PR evidence, even uncertain or
historical, keeps the hold. Missing attempts, other attempts, multiple
owners, a missing shard and conflicting or incomplete observations also
prevent release review.

- `resume` means continue tracking the single confirmed running attempt
  with its still-active, unexpired lease.
- `release_review` asks the owner to verify that every matched worker
  exited, every lease is inactive and no PR appeared. Recheck live authority
  separately before acting. Never use this output to set the observer's
  reconciliation flag automatically.
- `hold` means investigate the cited evidence and gaps before proceeding.

Reports exit 0, including holds. Invalid inputs or unsafe file permissions
exit 2 without a report. Replace earlier reports by repository and issue,
never append suggestions as dispatch events. This stateless comparison
cannot detect rollback between calls, omissions in the supplied roster
or bindings, false attestations, aliases, clock skew or changes after
collection. The envelope is local to this directory. No shared interface
changes are needed.
