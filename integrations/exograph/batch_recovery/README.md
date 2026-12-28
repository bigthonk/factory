# Check one interrupted local batch

The [single-record worker](../../../workers/append_recovery/) can recover
one marked append. For a local delivery of several observations, keep the
whole approved request together. This opt-in adapter checks an existing
[CLI baseline](https://github.com/bigthonk/exograph/blob/main/rattle/rust/crates/exograph/cargo/reconcile.md)
and corroborates the answer with a complete detailed read by the same caller.
It has no send, retry or capture operation. An optional private checkpoint
keeps the binding across launcher replacement.

## Run from the repository root

Python 3.9+ on POSIX, standard library only. The default tests simulate the
CLI with synthetic responses in isolated homes. They check the exact command
sequence and stdin, including **zero write calls** for every outcome.

```sh
python3 -m unittest discover -s examples/replay
python3 -m unittest discover -s integrations/exograph/batch_recovery -v
```

For a separate disposable trial, supply the absolute path of a trusted local
Cargo build supporting ordered reconciliation. The trial trusts that path
directly and uses the [existing synthetic team](../../../workers/append_recovery/__main__.py).
It never opens your store. No installation, model, account or network is needed.

```sh
python3 -m integrations.exograph.batch_recovery --binary "$BINARY"
```

The trial checks help before setup. An unavailable command exits 1 with a
capability hold and zero appends. Otherwise each case starts in a fresh home,
seeds a note and captures a private baseline. All three requested observations
say the same thing with provenance `stated`, `inferred`, `stated`. The first
and last share a line ID. Only the setup code sees append receipts. Split
and reordered deliveries are separate negative controls created before checking.

| Case | Setup appends after seed | Outcome | Files changed during check |
| --- | ---: | --- | ---: |
| lost_reply | 1 | matched | 0 |
| split | 2 | hold | 0 |
| reordered | 1 | hold | 0 |
| dropped | 0 | unchanged | 0 |

An unexpected result or file change fails the trial. The observer compares
file names and bytes including the journal and baseline. It cannot detect a
transient change reverted before the second snapshot.

## Use at the local handoff boundary

1. Follow the [local cross-check workflow](../reconciliation/README.md#cross-check-an-interrupted-local-append)
   for authorization, caller identity, complete initial read and approval.
   Select the absolute executable and independently approved
   [Build](../preflight/capabilities.py) for this assignment. Verify batch
   support before delivery. Version and single-observation support alone
   are insufficient. The preflight example's short synthetic help grammar
   differs from Cargo's full batch synopsis. Keep the exact executable
   in place from capture through check, including any private copy.
2. After approval, use the CLI's `reconcile-append capture` once, with the
   original request bytes on stdin, a new private file outside the root and
   the original `--root` and `--as` flags. Require exit 0 and
   `{"status":"captured"}`. Keep the original request and baseline private.
   The CLI binds the prior history, request, launch and caller. Its baseline
   is separate from the single-record worker checkpoint.
3. Before sending, pin this exact capture in the trusted launcher. Use
   canonical absolute `Path` objects. Stop on `None`. Retain the attempt
   privately through the one approved conditional delivery by the existing
   sender. Never rebuild it from a later read.

```python
from integrations.exograph.batch_recovery import bind, check
from integrations.exograph.preflight.capabilities import Build

build = Build(approved_sha256, system, machine)
attempt = bind(binary, build, root, actor, baseline, request_bytes)
if attempt is None:
    raise RuntimeError("Hold for review")
# After the original sender loses the reply, in the same launcher
outcome = check(attempt, authorized=still_authorized)
```

The launcher supplies a bounded `still_authorized(attempt)` that returns
literal `True` only for the current lease, local identity, destination and
exact approved request. It runs before each command and before returning
evidence. The launcher must also enforce these checks at initial capture
and delivery. Pass only the outcome back to this attempt's authorized
owner. No status grants access, approval or permission to retry.

* **matched** requires one new write ID covering exactly the requested
  ordered lines, full author, provenance, evidence and text. Distinct
  physical line numbers distinguish repeated IDs. Stop the delivery.
* **unchanged** requires CLI confirmation of the baseline and a complete
  read with the original checksum. No change was visible at that read.
  The request could still be in flight.
* **hold** means unknown. Stop on missing evidence, changed scope, denied
  access, unsupported commands, ambiguous delivery or any disagreement.
  Never change caller, switch from hosted to local access, recapture,
  resend or split the batch.

## Carry the capture through a launcher restart

Opt in at step 3, **before the original send**. The supervisor assigns one
stable, unique delivery ID and one new file in a trusted, owner-only
directory (mode `0700`) outside the store and the disposable workspace.
Keep the successful CLI capture separately in place. Supply the same
canonical absolute paths, approved build, caller and delivery ID from
trusted settings in both processes. A temporary binary removed at launcher
exit cannot be used here.

```python
from integrations.exograph.batch_recovery.restart import Checkpoint

# First launcher, after successful capture and bind above
state = Checkpoint(path, delivery, binary, build, root, actor, baseline)
if not state.save(attempt, owns=owns, authorized=approved):
    raise RuntimeError("Hold for review")
# Recheck authority at the existing sender for the one conditional delivery.

# Replacement launcher, after loss of the reply
state = Checkpoint(path, delivery, binary, build, root, actor, baseline)
outcome = state.restore(owns=current_lease, authorized=current_approval)
```

Each launcher supplies its own bounded callbacks. Both must return literal
`True`. The lease callback takes the delivery ID and checks the current
owner and its assignment. With [Leases](../../../workers/leases.py), check
the dispatcher's task mapping as well as the heartbeat. The approval
callback takes `(delivery, attempt)` and verifies current delivery authority
for the exact request, destination, scope and caller against independent
policy. Only trusted launcher code may inspect the attempt. Restore checks
the lease before opening state and both callbacks before invoking `check`,
before each CLI command and before releasing the result. Keep enforcing
access at the CLI. Give only the scoped outcome to the authorized owner.

The new file (mode `0600`) contains the **private original request bytes**
and a SHA-256 digest binding them to the delivery, file path, CLI path and
build, actor, root, configuration and original CLI baseline (including
its bytes). File identities come from `bind`. No grant or lease is saved.
Restore rebuilds that binding with the supplied selection and requires
an exact match. Never log the file or include it in a worker handoff.
Existing files prevent another save. Stop on failure, even if a file
remains. Missing, unsafe or conflicting evidence means **hold**. A complete
checkpoint alone cannot tell whether the send started. Only the two
corroborating reads described above can establish **unchanged**.

Run `python3 -m unittest integrations.exograph.batch_recovery.test_restart -v`
from the repository root. A child exits after one synthetic batch write
without returning a receipt. An expired owner and an unrelated owner each
get zero CLI calls. The successor checks help, status, the original batch
and one detailed note read, with zero memory writes. The tests simulate
the CLI and count every invocation, including on holds.

## Boundaries

This adapter supports a single local agent using `call`, an existing LF
note ending in the worker's Observations section, and 2–50 unsourced
observations with only category (decision, observation or hypothesis),
text, provenance and unsourced reason. It requires an explicit vault,
note and original checksum. It accepts only an exact suffix against that
checksum. Later unrelated writes, additional sections after observations,
explicit dates, sources, delegated callers and harnesses require separate
review. The request and each parsed answer are limited to 256 KiB, the
read to 2,000 lines and the commands together to 30 seconds.

Use trusted private directories, a trusted self-contained executable
(up to 128 MiB) and serial append-only storage. The adapter checks file
identities around subprocesses. It cannot fence concurrent replacements,
sandbox executables, bound output before collection or prove which session
sent an identical request as the same author. The checkpoint assumes a
trusted local filesystem with stable file stamps. Its digest cannot prevent
malicious rewriting or rollback. It records no outcomes and cannot detect
a later stale read. Storage migration, cleanup, power loss, hosted access
and real transport failures remain untested.
