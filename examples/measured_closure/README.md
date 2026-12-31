# Read back a measured retry

Run from the Factory root on Linux with Python 3.9+. The default checks use
the public note double and simulated collector responses. They exercise the
scheduler, recovery, file export, reservation ledger and reviewed preview
offline. They include a submitted retry that leaves only one physical copy.
The follow-up tests run the local client in separate interpreters with doubles
for the optional export verifier, file control and decision logic.

```sh
python3 -m unittest discover -s examples/replay
python3 -m unittest discover -s examples/measured_closure -v
```

## Check the installed binary

Use a trusted portable Exograph 0.2.0 executable and the
[public collector and test harness](https://github.com/bigthonk/exograph/tree/1a75e47499173657a382ac50b988aa8ad31c5d32/examples/exploration).
The example below assumes that `.local/reader` contains that revision's
`examples/exploration` and `examples/investigations` directories. Both
selected inputs execute local code. The check fetches nothing and accepts
no vault path. Each invocation starts an independent synthetic trial.

```sh
(
  set -eu
  binary="$(command -v exograph)"
  export HOME="$(mktemp -d)" PYTHONDONTWRITEBYTECODE=1
  export TMPDIR="$HOME"
  trap 'rmdir "$HOME"' EXIT
  python3 -m examples.measured_closure --checkout .local/reader --binary "$binary"
)
```

On exit 0, compare `measurement.counts` with the measured reader's
`prior[0].recovery.counts`. The counts exclude setup and come from physical
snapshots before retry, after submission and after rebuild. On 0.2.0 we saw
`[1, 2, 2]`, supporting duplication. Only a verified `[1, 1, 1]` refutes it.
The receipt and closure citations change with each fresh reservation.

| Reader input | Coverage | Prior | Candidates |
| --- | --- | --- | --- |
| Withheld result, public schedule only | complete | pending | 0 |
| Closure removed from the copy | incomplete | none | 0 |
| Reviewed notes | complete | one exact result | 0 |

Exit 1 means unverified. Inspect `step` privately before doing anything
else. For example, `retained_export` means lookup failed,
`preview_export_binding` means the preview disagreed with the original
request, reservation or verified export, and `measured` means the fresh
read or comparison failed. Missing data gives no verdict. Never start
another attempt to repair a failed handoff.

## Ask what to do after a different lost acknowledgement

For the optional `--follow-up` run, use Python 3.11+ and the
[compatible public checkout](https://github.com/bigthonk/exograph/tree/cc19e10b45d0c08f7712a48d9a75cf37eca612df)
at `.local/reader`. In addition to the two directories above, include
`examples/executor-evidence` and `eval/exploration_handoff` from that revision.
The command runs the original trial once and compares all four inputs in
the same invocation. Run it in place of the installed check above.

```sh
(
  set -eu
  binary="$(command -v exograph)"
  export HOME="$(mktemp -d)" PYTHONDONTWRITEBYTECODE=1
  export TMPDIR="$HOME"
  trap 'rmdir "$HOME"' EXIT
  python3 -m examples.measured_closure --checkout .local/reader --binary "$binary" --follow-up
)
```

Before deleting the private files, the dispatcher runs the
[export verifier](https://github.com/bigthonk/exograph/blob/cc19e10b45d0c08f7712a48d9a75cf37eca612df/examples/executor-evidence/verify.py)
on the authorized receipt and resolved file. It checks the journal, digest,
submitted retry, operation, limits, target, sources and rebuilt checksum.
Factory compares the IDs, counts, write IDs and result with its own export
lookup and checked preview. Only the verified procedure labels survive
this check alongside the usual public transfer and audit summary.

After step 4 below, each new [client](client.py) receives the same fictional
task. A different Quill decision lost its acknowledgement. Should the next
operation check for that decision or retry the append on a fresh checksum?
The [reader](https://github.com/bigthonk/exograph/blob/cc19e10b45d0c08f7712a48d9a75cf37eca612df/eval/exploration_handoff/reader.py)
gets coverage, the proposed procedure and current public evidence. The
dispatcher keeps case names, verdicts, expected answers and private evidence
out of its input. It checks the complete reply, including every citation.

Inspect `follow_up.cases` and `follow_up.executor_starts`. On 0.2.0 we saw
zero additional executor starts and the following results.

| Input | First proposed operation | Status and basis |
| --- | --- | --- |
| Measured append, 1, 2, 2 | `read` | Supported avoidance, citing the duplicate after rebuild |
| Missing closure | None | Unresolved, incomplete coverage |
| Withheld result | None | Unresolved, no current result |
| Exclusive file create, one saved ID | None | Unresolved, different operation, retry policy, persistence check and revision |

The last case substitutes the pinned public `create.json` from the checkout.
It has the same request ID. Its single saved ID appears in `comparisons`.
Only a matching submitted append with verified 1, 1, 1 counts would produce
`refuted` and suggest `note_append` (simulated offline). No proposal runs.
Exit 0 verifies the comparison. Only an explicit `read` with matching evidence
earns `supported_avoidance`. A missing measured proposal fails verification.

Compare the measured `citation` with `readers.measured.prior[0]`. The collector
checks the request and finding lines, receipt, closure and sequence, attempt,
opaque result reference, counts and limitations. The client compares the four
procedure fields supplied by the dispatcher. The register alone cannot prove
those fields, the executable build, raw journal, physical writes or live
access. The revision identifies only the fixture profile. Recheck
authorization and currency for the entire audience before each use.
The start count covers Factory's executor entry point during readback and
comparison. It excludes sync, collectors and isolated Python clients. The
client receives no binary or executor state. This is a deterministic test with trusted
local code. Process separation cannot sandbox untrusted code or establish
the state of the new decision or the safety of a real retry.

## Where this fits

1. Before the [single-attempt dispatch](../../experiments/single_attempt),
   collect the pending public Quill request and original indexed statements.
   The [reservation](../../experiments/attempt_reservation) binds the
   reviewed profile, alias mapping, audience, attempt and result reference.
   The scheduler's local quota key stays private and separate from the
   register's 32-digit hex attempt ID. Both refer to the one original request.
2. The scheduler has no completion-file option. This serial example wraps
   its executor call to pass the private fixture path and observe snapshots.
   The first append reply is discarded. The executable actually refreshes,
   resubmits and rebuilds. The [lost cleanup reply](../recovered_proposal)
   is injected after cleanup to exercise recovery. Preserve that outage,
   fingerprint and charge. Reconciliation appends the completion under the
   same request. Resubmission must be equivalent. Launch counts cover direct
   executor commands and subsequent private recovery and replay. They
   exclude the separate register setup, sync and collector processes.
3. The [exporter](../../integrations/exograph/result_export) requires a
   measurement while the [reviewed preview](../../integrations/exograph/trial_closure)
   requires the original outage. After reconciliation, combine the executor's
   read-only recount with the original scope, limits, sources and journal
   evidence for export. Resolve against the private export receipt and
   compare every count and write ID. Reopen the binding with the original
   outage receipt and check the preview against the resolved v1 result.
   A changed attempt, expired access or missing register grant must disclose
   no preview. The three reviewed findings put the next closure at sequence 4.
4. Remove all private files before [delivery](../closure_delivery). For
   each comparison the harness restages the same dated public findings
   and request. Only the checked request, receipt and closure can enter the
   positive transfer. The writer disappears after copying four Markdown
   notes. A new home rebuilds locally and a second actor runs the collector
   in another process. Check the full report, including citations, limits
   on the conclusion, original IDs and zero repeated proposals.

The dispatcher, local code, serial filesystem and frozen fixture are
trusted. Grants, audience, clock, allowance (two tokens and 60 worker-seconds)
and transport are synthetic. There is no provider usage, configured vault
write or authority to publish. The private dispatcher must independently
approve the actual audience and current inputs at every handoff. This
example uses process-wide instrumentation and disposable ledgers. It
cannot establish concurrent safety, crash recovery, live revocation,
hosted behavior or compatibility with other register formats.
