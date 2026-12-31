# Review held claims after a dispatcher restart

Run once before considering a new assignment. This offline reader compares
the **pre-restart** [observer snapshot](../dispatch_observer/) with
authorized evidence from the new generation. It prints advice only. Keep
every observer hold in force until the existing owner independently
reconciles it. No report marks work eligible, edits leases, changes the
observer, matches launches (#196) or dispatches workers.

After a gap in dispatcher visibility, [compare the saved attempts with
current assignments and landings](gap.md) using `--gap` before any resume.

If a worker may already have submitted a batch, also
[compare first actions with final answers](#inspect-first-actions-after-a-crash)
using `--actions`.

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

## Compare successive restarts

Save each reconciliation's JSON stdout in the same private directory with
`umask 077`. Before sizing the queue, pass one final report per restart to
`--compare`. Use only reports authorized for the same reader, producer and
repository boundary. Include earlier reports even when the latest report
omits a hold. The comparison reads only these private files
and prints an advisory snapshot as of the last report minute.

To run the offline checks and replay two synthetic restarts from the
repository root, run the following. For the replay alone, omit the three
`unittest` commands.

```sh
(
  set -eu
  umask 077
  export HOME="$(mktemp -d)"
  trap 'for sample in first second quota; do
    if test -f "$HOME/$sample"; then unlink "$HOME/$sample"; fi
  done
  rmdir "$HOME"' EXIT
  python3 -m unittest discover -s examples/replay
  python3 -m unittest discover -s operations/dispatch_observer
  python3 -m unittest discover -s operations/restart_reconciliation
  for sample in first second quota; do
    python3 -m operations.restart_reconciliation.example "$sample" > "$HOME/$sample"
  done
  python3 -m operations.restart_reconciliation --compare "$HOME/first" "$HOME/second" --quota-unclaimed "$HOME/quota"
)
```

The [example](example.py) calls the original reconciler for generations
1 → 2 and 2 → 3. A late PR 20 from attempt a keeps Widgets 8 on hold.
Widgets 9 has a running worker and Widgets 10 has the only confirmed
exit. Parts 10 uses the same attempt label but lacks the east shard.

| Repository | `observations` | `unique_issues` | `stale` range | `quota_unclaimed` |
| --- | ---: | ---: | ---: | --- |
| example/widgets | 6 | 3 | 1–1 | issue 11 |
| example/parts | 2 | 1 | 0–1 | none |

### Read the bounds

`observations` counts one claim per repository, issue and report generation.
`unique_issues` counts each issue once within its repository across the
whole input. The `stale` bounds estimate how many of **these observed
issues** may be waiting solely on stale ownership. They say nothing about
unobserved issues, available worker slots, dependencies or provider capacity.

- The lower bound counts `confirmed` issues. The latest report must support
  `release_review` with complete coverage, inactive leases, explicit exits
  for all known attempts and a later clear GitHub check. The existing owner
  still needs to verify the hold independently.
- The upper bound also includes `possible` issues. Missing shards, silent
  workers, lost bindings, a prior attempt absent from the latest binding,
  or a missing latest claim can leave attribution open. They keep a
  `hold`. A complete later inventory can resolve an earlier shard gap.
- Any observed PR, including a historical publication receipt, or a running
  worker on a fresh, matching shard in the last report excludes that issue from both
  bounds. A clean `resume` continues tracking the existing owner.
  `known_pulls` accumulates positive evidence. Inspect `latest_pulls` and
  the project's per-generation `gaps` before interpreting an empty list.
  Null means unavailable. Missing projects retain previously seen claims.

### Inputs and limits

Reports must link by explicit `previous.producer`, `previous.generation`
and `generation`. The next saved heartbeat must be at least as recent as
the preceding report. Order on disk is irrelevant. Identical reimports
collapse. Conflicting reports for one generation, disconnected histories,
missing producer stamps, inconsistent lease proposals and fewer than two
distinct restarts fail with exit 2. Shard and GitHub times are checked at
each report's own minute. Comparison recomputes lease hold reasons, so
a missing reason such as `missing_lease` can be restored even if the
proposal stays the same. The reader trusts the original report's coverage
and GitHub attestations. It cannot reconstruct a missing roster, detect
false input, observe newer events or establish that a worker stopped
between observations. Do not infer termination from expiry or silence.

Optionally supply `--quota-unclaimed` with a private local projection of
independently verified quota-held **unclaimed** issues for the final
producer, generation and minute. For the replay this is

```json
{"producer":"stream-a","generation":3,"minute":71,"projects":{"example/widgets":["11"],"example/parts":[]}}
```

Use exact repository and issue keys. Include only projects in the last
report. Omit the file or project for unknown coverage (`quota_unclaimed`
is null), and use `[]` for confirmed absence. An overlap with any saved
claim goes to `quota_conflicts` and keeps the hold. Never list a paused
attempt as unclaimed. This optional projection is local to the comparison.
It requires no changes to the observer roster (#249) or provider export
(#233). No comparison releases a lease or grants permission to schedule.

## Inspect first actions after a crash

Run `--actions` alongside the lease review above, before considering a retry.
Use the saved attempt ID from that workflow and the original assignment
receipt from the launcher. This mode only compares two kinds of retained
evidence. It never recommends a retry, changes a lease or affects the
other recovery commands.

From the repository root, replay the [synthetic inventory](action_example.py)
with two fresh processes.

```sh
(
  set -eu
  umask 077
  HOME="$(mktemp -d)"
  export HOME PYTHONNOUSERSITE=1 PYTHONDONTWRITEBYTECODE=1
  trap 'for sample in actions.json first second; do
    if test -f "$HOME/$sample"; then unlink "$HOME/$sample"; fi
  done
  rmdir "$HOME"' EXIT
  python3 -m unittest discover -s examples/replay
  python3 -m unittest discover -s operations/dispatch_observer
  python3 -m unittest discover -s operations/restart_reconciliation
  python3 -m operations.restart_reconciliation.action_example > "$HOME/actions.json"
  python3 -m operations.restart_reconciliation --actions "$HOME/actions.json" > "$HOME/first"
  python3 -m operations.restart_reconciliation --actions "$HOME/actions.json" > "$HOME/second"
  cmp "$HOME/first" "$HOME/second"
  cat "$HOME/first"
)
```

The correction requires blue. The five rows show why the two records matter.

| Attempt | Observed first action | Terminal answer | Status |
| --- | --- | --- | --- |
| crash | blue | missing | `pending_report` |
| current | missing | blue | `missing_receipt` |
| match | blue | blue | `concordant_completion` |
| prior | amber | missing | `pending_report` |
| stale | amber | blue | `confirmed_mismatch` |

### Prepare the private inventory

Use one authorized producer, repository and access scope per file. Keep
the file and output private as for the other recovery commands. The reader
rejects unsafe files, duplicate JSON keys and malformed records with exit 2.
Project only opaque labels and receipts, never task text or raw responses.
Use two arrays in one local JSON object. Supply `[]` on either side when
no records survived. Include records even when the other side is missing.

- In `acknowledgements`, use the fields of the observer's retained
  [FirstAction](../../metrics/decision_gain/first_actions.py) plus
  `assignment_receipt`. Only ordinal 1 counts. A batch requires an
  independent observer with an ID, a choice in `observed`, `no_batch=false`
  and a unique target receipt. Explicit restraint requires `observed="abstain"`,
  `no_batch=true` and a null target receipt.
- In `reports`, project the terminal worker answer as `answer` (a choice
  label such as the [receiver](../../workers/assignment_evidence/receiver.py)'s
  `answer.pool`, or null if unknown). Include `attempt_id`, `assignment_receipt`,
  `pair_id`, `task_input_digest` and `revision` from the trusted binding.
  Exclude interim answers and any action inferred from the worker's text.

Join by exact `attempt_id` and `assignment_receipt`. Use the verified digest
of the **original full input bytes** including framing, as in the
[guarded reader](../../examples/guarded_reader/). Its later recheck reply
has a different receipt. Both assignment and target receipts are 64 lowercase
hex characters. The [task digest](../../metrics/decision_gain/workflow.py)
excludes memory and cannot replace the assignment receipt.
The trusted launcher must verify provenance, binding,
observer independence, order and terminality before projection.

### Interpret the comparison

Valid inventories exit 0 even for a mismatch or a pending report.
Read each row's `status` alongside `receipt` and the two record counts.

Each row counts distinct first acknowledgements and terminal reports.
Identical copies collapse. Conflicting first records or a first receipt
shared across bindings or ordinals yield `conflicting_acknowledgements`.
Later actions alone leave the first receipt missing. Multiple
different final reports yield `conflicting_reports`. A conflict suppresses
the choice on that side only. The first applicable status wins, in this
order.

1. Acknowledgement conflicts take priority over report conflicts. Both
   take priority over gaps. For example, two conflicting reports with no
   first record give `conflicting_reports` and `receipt="missing"`.
2. For `missing_receipt`, check `acknowledgements`. Zero means no first
   record survived in this inventory. One can mean a batch observation
   lacks its target receipt. Neither establishes that nothing was sent.
   An unknown observer or inconsistent restraint gives `unverified_receipt`.
3. For `pending_report`, check `receipt`. The observer may have confirmed
   a batch (`submitted`) or explicit restraint (`no_batch`). The terminal
   report is missing in both cases.
4. Only a verified first observation and a single report reach the
   binding check. Disagreement on pair, task digest or barrier revision
   gives `binding_conflict`.
5. A null terminal answer gives `unknown_answer`. Otherwise the choices
   yield `confirmed_mismatch` or `concordant_completion`.

An assignment with neither record is invisible. Compare against the
trusted roster separately. Even `concordant_completion` means only that
the two choices agree. The reader
cannot prove correctness, timing of a recheck, worker exit or safe replay.
It does no capture or [scoring](../../metrics/decision_gain/) and cannot
detect omitted history, forged evidence or changes after collection.
