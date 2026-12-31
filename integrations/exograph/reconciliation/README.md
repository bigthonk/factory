# From an approved handoff to what landed

One worker leaves a handoff. Did anyone use it, did it survive review, and does memory still say the right thing after the merge is reversed? This directory connects the existing memory parts to answer that. The reader, the corrections and the report approve nothing, merge nothing and change no record. Only the demonstration plays the operator who approves.

It needs Python 3.9 or newer and only the standard library. All data is **synthetic**.

## Try it

From the repository root:

```sh
python3 -m integrations.exograph.reconciliation
python3 -m unittest discover -s integrations/exograph/reconciliation
python3 -m unittest discover -s examples/replay
```

Both unittest suites print `OK`. The separate demo (`python3 -m integrations.exograph.reconciliation`) follows two workers through real processes and a disposable HTTP service on loopback. It checks every step itself. The first surprise or error prints `{"step": "failed", ...}` and exits 1. Otherwise it prints exactly this:

```text
{"step": "worker A hands off an approved ruling", "check": ["nested-values"], "author": "agent:writer-a", "records": 1, "appends": 1}
{"step": "worker B retrieves it and acts on it", "cites": ["ruling"], "check": [], "records": 1, "appends": 1}
{"step": "review rejects worker B's change", "finding": "shortcut", "problem": ["empty-export"], "records": 2, "appends": 2}
{"step": "GitHub is unreachable", "outcome": "unknown", "correction": "unsettled", "records": 2, "appends": 2}
{"step": "the replacement lands", "accepted": 13, "ruling": "routine", "records": 2, "appends": 2}
{"step": "a correction goes through approval", "author": "agent:writer-a", "corrects": ["shortcut"], "says": "Review rejected the finding behind pull request 12. Pull request 13 landed in its place.", "records": 3, "appends": 3}
{"step": "reordered and repeated events", "same_candidate": true, "commit": "saved", "records": 3, "appends": 3}
{"step": "memory is down when issue 8 starts", "lookup": "unavailable", "repeats": ["nested-values"], "accepted": 15, "lesson": "routine", "records": 4, "appends": 4}
{"step": "the merge is reversed", "corrects": ["ruling", "shortcut"], "says": "Review rejected the finding behind pull request 12. Pull request 13 landed in its place. Pull request 14 reversed it later.", "records": 6, "appends": 6}
{"step": "the report is ready", "verified_uses": 1, "missed": 2, "failures": {"neither": 1, "memory_only": 1, "job_only": 2, "both": 0, "unknown": 0}, "records": 6, "appends": 6}
{"step": "the next worker asks before it follows a disputed ruling", "asks": ["ruling"], "current": ["ruling-reversed", "shortcut-reversed"], "older": ["correction", "ruling", "shortcut"], "records": 6, "appends": 6}
{"step": "passed"}
```

`records` counts approved records and `appends` counts write requests, so every append here made one record. The numbers stay the same through the outage of GitHub, the repeated events and the outage of memory.

1. Worker A exports rows as CSV, fails the check and gets a ruling from the owner. The ruling is previewed, approved and saved.
2. Worker B is a new process with its own credential and no chat. It finds the ruling, exports JSON Lines and passes. Without the brief the same worker writes CSV.
3. A reviewer rejects B's shortcut for empty files. A replacement lands, and it counts as accepted only with passing checks and an independent review of that very revision.
4. B's saved shortcut is now wrong. A correction goes through the same `preview`, `decide` and `commit`. Events in another order, sent twice or read again later lead to the same record.
5. Memory is down when issue 8 starts. The worker repeats A's failure and fixes it. Memory is back in time for its handoff, and the change lands after the same proof as the first one.
6. The merge is reversed. Both handoffs of issue 7 get a new correction. The next worker reads those first, and asks about the ruling instead of following it.

If you have an Exograph binary, the same steps run against the real thing in a temporary folder, with the same output:

```sh
python3 -m integrations.exograph.reconciliation --exograph path/to/exograph
```

Add `--report FOLDER` to write the report and the logs behind it. They are published in [fixtures/report](fixtures/report), and [report.md](fixtures/report/report.md) is the place to start. The [memory report](../../../metrics/memory/README.md) reads the same logs:

```sh
python3 -m metrics.memory.report --events integrations/exograph/reconciliation/fixtures/report/job.jsonl \
  --memory integrations/exograph/reconciliation/fixtures/report/memory.jsonl
```

## Cross-check an interrupted local append

This separate, opt-in trial adds a second opinion to [worker recovery](../../../workers/append_recovery/README.md).
The offline tests simulate only the Exograph subprocess. To run the trial with a trusted local
Cargo build that supports [reconcile-append](https://github.com/bigthonk/exograph/blob/main/rattle/rust/crates/exograph/cargo/reconcile.md),
set `BINARY` to its absolute path. Run from the repository root.

```sh
python3 -m unittest integrations.exograph.reconciliation.test_cross_check -v
python3 -m integrations.exograph.reconciliation.cross_check --binary "$BINARY"
```

Two builds can both report 0.2.0. The trial probes `reconcile-append --help` before
creating a note. Missing support prints a hold with zero sends and exits 1.
Each supported case has its own temporary home, local team and SQLite journal.
All subprocesses in that case share one 30-second deadline. The trial exits 1
on an unexpected result.

| Case | Worker | CLI | Combined decision | Physical observations, including seed |
| --- | --- | --- | --- | ---: |
| Lost reply to a marked append | already_recorded | matched | already_recorded | 2 |
| Prior identical observation, lost reply to an unmarked copy | hold | matched | hold | 2 |
| Request dropped before launch | retry_original | unchanged | retry_original | 1 |

Use [CrossCheck](cross_check.py) at the first delivery in the disposable worker workflow.

1. Supply the worker's synthetic `Trial` and exact approval lookup. Call `capture()` and
   stop unless it returns `captured`. Keep the same object and private home. Capture
   saves the worker's original snapshot and a private CLI baseline outside the store.
   The adapter follows the current CLI reader's 150-byte baseline limit.
2. Call `send_once()` once. The worker rechecks approval and the original checksum.
   The trial withholds stdout or drops the request to produce `review`.
3. On interruption, use **only** `recover().decision`. Both the worker's detailed
   read and the CLI check use the same executable, root and writer. Capture and
   check receive the exact append arguments on stdin. A match requires one new
   physical line with the same line number, line ID and distinct write ID, full
   author and approved worker markers. Identical unmarked observations share a
   citation ID and lack the attempt and evidence IDs. The worker veto stands.
4. A hold means unknown. Stop on disagreement, unavailable or incomplete evidence,
   changed identity or lost access. Never switch callers or fall back from hosted
   access to local files. Only two unchanged verdicts allow considering a separately
   approved retry with the original checksum. The request could still be in flight.
   This trial never retries. The worker can journal its own result before comparison.

Only after the decision does the existing test observer count physical lines,
rebuild the index locally and compare citations and journal writes. Its separate
access supplies no evidence to recovery. The adapter accepts only the fixed
synthetic decision format and a single local caller. It assumes trusted files,
serial append-only history and an intact in-memory attempt. It cannot distinguish
another session reusing the same author and markers. It does not exercise a
restart, real transport loss, concurrent writers, hosted access or the launcher.

### Explain a hold privately

In step 3, keep the result of the **one** recovery and inspect the same client
in memory. On a capture or initial send failure, stop there and call only
`client.explain()`. The offline test command above exercises both paths.

```python
result = client.recover()
decision = result.decision
detail = client.explain()
```

Use `result.worker`, `result.cli` and `result.exact_match` to see what the clients
reported. Only `decision` controls the workflow. The frozen explanation uses
fixed labels and makes no calls. Keep it with the authorized reviewer. It
describes the latest check on this serial client, expires with the workflow
and is omitted from the command output. Do not publish the client, request,
exception, baseline or decision object.

For the identical unmarked copy, the CLI matches the new write exactly but
the worker holds. The explanation records `scope=matched` for the checked
caller and destination, `condition=changed` for the checksum against capture,
`occurrence=repeated_line_id` for one new write sharing a prior citation,
and `attribution=unmarked`. The `reason` is `missing_markers`. The minimum
missing evidence (`needed=attempt_and_evidence_for_write`) would bind the
approved attempt and evidence to that specific write. Another copy of the
text cannot establish that link.

| Observation | What the reviewer still needs |
| --- | --- |
| Two new writes with the same markers (`ambiguous_writes`) | Independent evidence binding the attempt to a unique write. Picking either CLI match leaves the hold in place. |
| `scope_changed` or `prefix_changed` | Confirmation of the original scope or an intact sequence of prior writes, respectively. |
| `read_unavailable` at capture or recovery | A complete authorized read for the original caller. |
| `cli_unavailable` or `invalid_cli_answer` | A usable CLI check. The command failed to return, or it returned invalid output or an unexpected exit status, respectively. |
| `cli_unresolved` or `condition_disagreement` | A conclusive check or observations of the same condition, respectively. |
| `incomplete_match` or `occurrence_mismatch` | A complete CLI occurrence or agreement on the same new line and write, respectively. |
| `capability_unavailable` | Confirmation that the CLI supports both capture and check. |
| `access_unconfirmed` | Usable status for the original caller. This applies during capture and recovery alike. |
| `access_denied` at capture or `access_lost` on recheck | The original caller's grants. A grant list explicitly excludes the required vault. Stop without an alternate reader. |
| `markers_already_present` at capture | Evidence explaining the prior use of these markers. |
| `cli_capture_unconfirmed` | A successful CLI capture result. A file left behind by a failed command is insufficient. |
| `baseline_unavailable` or `stale_baseline` | The original private file. It was missing or unusable, or it differed from the captured baseline. |

Capture and send are single-use after interruption. `recapture_blocked` and
`resend_blocked` refer to the original delivery. Neither call can establish
its outcome. Do not recapture after sending, as this invalidates the trial.

`unknown` means the check lacks usable evidence. Only a complete authorized
read can show `none_new` or `unchanged`. A failed scope recheck discards the
read details. When the CLI cannot confirm an unmarked write, `reason` describes
the CLI gap and `attribution` still records `unmarked`. Both gaps matter.
`needed` names one missing observation, which may be impossible
to fill in this trial. It grants no permission to retry or override a hold.
On agreement it is `None`, even when a retry would still require approval.

## Give a new worker the approved handoffs

[worker_read](../worker_read/README.md) reads a note of its own that no writer fills yet. This reader takes the same task and returns the same fields, but reads the records that [worker_write](../worker_write/README.md) saved.

```sh
python3 -m integrations.exograph.reconciliation.reader --settings settings.json \
  --identity agent:writer-b --previews previews/ < task.json
```

- `settings.json` is the operator's file for `worker_write`. `"enabled": false` switches this off too, before any request.
- `previews/` is the operator's folder with the outputs of `worker_write preview`, each named `*.preview.json`. Workers must not be able to write there.
- `task.json` is the envelope of `worker_read`. Set the credential of this one worker only for this command.

A record reaches the brief only if it equals a preview that the operator's latest decision approves. Any other record gives the warning `unknown_claim`, and other lines of the note are ignored. Records of another revision are marked `drift`. A correction carries `disagrees_with` and the record it contradicts `disputed_by`, each with a list of locators. Both lines stay visible. A worker should ask a person before it follows a disputed one. This comes from the approved previews, read after the service answered, so it holds even if the note or the search has lost the correction, or if it was approved during the lookup. A correction also disputes its target if the note had lost the target when the correction was written. An approval counts only for the service and the vault that it names. Nothing from another vault reaches the brief, not even a locator.

Pass only `brief` to the worker, as untrusted text. `found` lists the relevant records with the author that the service stamped, for the launcher. An outage or a refused credential gives an empty brief and `"continue_task": true`. The exit status is 2 only for unusable input. In Python, `reader.preflight` also takes a `Supervisor` and the lease check of [workers/memory](../../../workers/memory/README.md).

## Propose a correction

```python
from integrations.exograph.outcomes import GitHub, reconcile
from integrations.exograph.reconciliation.corrections import correct, link

github = GitHub(repository, snapshot_id, snapshot)  # A complete read, or None during an outage.
outcome = reconcile(link(record, pull, finding), event_lines, github, reverts=reverts)
settings = load_settings("settings.json")  # From worker_write. It says where this worker saves.
proposal = correct(record, outcome, github, "agent:writer-a", settings, anchor)
```

`record` is an entry of `reader.preflight(...).records` that the brief shows, and `finding` the name that reviewers use for its claim. If `proposal.status` is `proposed`, write `proposal.task` and `proposal.result` to files and save them:

```sh
python3 -m integrations.exograph.reconciliation.save preview --settings settings.json \
  --task task.json --result result.json --current-revision COMMIT > correction.preview.json
python3 -m integrations.exograph.worker_write decide --settings settings.json \
  --preview correction.preview.json --approver person:NAME --approve
python3 -m integrations.exograph.reconciliation.save commit --settings settings.json \
  --task task.json --result result.json --current-revision COMMIT
```

`save` is `worker_write` with one more check. The task names its `destination`, which is the service and the vault that the settings gave the worker when `correct` ran. If the settings lead anywhere else at `preview` or `commit`, the answer is `rejected` with `wrong_target`, and nothing is sent. That holds after an approval too. `worker_write` itself refuses a task with a `destination` as invalid, so nobody saves a correction without this check by mistake. If a worker moves to another vault or service, look the record up there and run `correct` with that copy.

Use the commit that a fresh reconciliation names as `--current-revision`. An approved correction is then refused as `stale_revision` once a reversal is known.

| `status` | Meaning |
| --- | --- |
| `proposed` | Review rejected or disputed the finding and something landed, or the landing was reversed |
| `routine` | It landed and no review spoke against it. Nothing is saved |
| `unsettled` | No landing is certain. This includes open or closed pull requests, green checks and a GitHub outage |
| `ambiguous` | Several pull requests claim to reverse the landing. A person has to look |

- The correction cites the earlier record with its author, the merge and, if you pass one, a line of the settled commit as `anchor`. For a stacked merge, that commit is the one of the pull request that carried it to the default branch. Without an anchor it is saved as a hypothesis. The earlier record counts as shared only if it was read from the same service and vault that the correction goes to, and the line only if `anchor["shared"]` is `True`. The policy answers `private_source` to anything else. The reader notes the service, because two services can have vaults of the same name. The event `handoff` in the task names both. A service is known by its `endpoint`, so another address of the same service counts as another one.
- The texts are fixed sentences with pull request numbers. No comment or worker text is copied.
- The author of a record cannot correct it. The policy answers `self_endorsement`.
- Its attempt ID comes from the facts, not from the snapshot. The same facts find the same record, and a second identity with the same facts gets `duplicate`. Another review, attestation or anchor gives a new proposal, which the policy compares with the saved one. The text gives only the number of reviews. The event `landing` in the task names all reviews and attestations, and the approved record holds its digest. Keep the task file.

## The report

`report.build(trace, stored)` joins the logs of a run with the records that a separate client read back.

| Section | Meaning |
| --- | --- |
| Origin | **Made in** is the attempt that wrote the handoff, or `reconciliation` for a correction. **Stored as approved** means exactly one record with this ID that equals the approved one. **Author kept** means that the service's stamp names the worker who was assigned the attempt, or for a correction the identity that proposed it. **Evidence kept** counts citations whose origin, author and digest match both the launcher's sources and the stored record. **Link kept** means that a correction still cites and contradicts its record. |
| Used | Other workers whose lookup found the record, who were shown it and who cited it, and uses that a reviewer confirmed. A lookup can find a record that the brief leaves out. A worker's own record never counts, and neither does a check by the worker or a writer of the record. If the assignment and the record name different authors, both count as one worker here, so nothing between them is reuse. The conflict is listed under **handoff authors** in the unavailable measurements. |
| Failures | **Memory failed**: a lookup or save that did not work. **Job failed**: the last check of the last revision failed, an independent review rejected that revision, or it did not land. If the `started` event names no author, nobody can tell whether a review was independent. The review is then unknown. A later reversal does not change that. It shows under **Landing** and in the reopened issues. Without a record of the lookup, the handoff or that check the answer is unknown. An earlier failed check is in the list of checks and among the repeat failures. |
| Costs, unavailable | Sums cover only attempts with a figure. What is missing is counted and never estimated. |

Loopback times say nothing about a real service, so lookup latency stays unavailable here. Lookup tokens are the upper bound that the preflight charges, one for each byte. Token and dollar figures of attempts are invented.

The report has counts, fixed words and labels such as `evidence-2`, which is the label the memory report uses for the same record. A word that is not on the list stops the report. The memory log has no place for work outside an attempt, so it files a correction under the latest attempt of its writer. Whoever holds the logs can trace a label. Keep real logs out of this repository. Neither the logs nor the report are written to memory.

## Limits

- A finding that review rejected is not corrected until something lands, because a correction needs a commit on the default branch.
- The [outcome adapter](../outcomes/README.md) does not follow a change that lands again after its reversal, and it raises `ValueError` for a reversal that the snapshot does not show yet. Read GitHub again before passing it.
- In the story worker A corrects B's handoff and also wrote the replacement. Use a separate identity if that matters to you.
- The reader looks up the operator's decisions one preview at a time. If one approval is withdrawn and another given in that moment, the brief can hold both records.
- If only the assignment of an attempt is missing from the memory log and its other events are there, the memory report refuses the log and there is no report.
- The report does not check the type of `Trace.routine`, a counter that only the caller's code sets.
- The first attempt of the story fails its check, but the result of its handoff says `succeeded`.
- A `--previews` folder that does not exist gives a degraded lookup and exit status 0 instead of 2.
- Records of other issues come from the service's search and can lag by a few seconds.
- The story has two issues and no attempt without memory. It shows that the parts and measures work, not how much memory helps.

## Possible next steps

This would change another directory and is a proposal only. `worker_read.preflight` could take the note reader as an argument, for example `read=approved_records`, so that launchers need one hook. Input: the saved ruling from the story and the task of attempt `7:2`. Expected: `"state": "ready"` and the one `decision` line that this reader returns.

`worker_write` could accept an optional `destination` in its task and refuse any other, which would make `save` unnecessary. Input: the task of a correction and settings with another vault. Expected: `"status": "rejected"`, `"reasons": ["wrong_target"]` and no request.
