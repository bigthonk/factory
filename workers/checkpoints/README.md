# Resume a local investigation

Run from the repository root on Linux with Python 3.9+ and Git (tested with
2.43). Git must be on Python's `os.defpath` because the observer discards
the caller's search path. These offline tests use disposable homes and
fictional local commits.

```sh
python3 -m unittest discover -s examples/replay
python3 -m unittest discover -s workers/checkpoints -v
python3 -m unittest discover -s workers
```

The interruption test sends SIGKILL to a separate writer after it flushes the
new snapshot and before it replaces the old one. Both previous checks survive.
Moving the local base while leaving HEAD alone invalidates both. The expiry
test recreates the same commits in a new workspace and replays the old writer.

## Try a handoff

This shell example claims an attempt through [Leases](../README.md), prepares
a standalone checkout in its workspace and saves a synthetic observation
and approval. The approval makes both handoffs return `requires_resume`
and a null checkpoint, even before the base moves. After moving the base
to HEAD, the example prints the filtered brief on the original lease.
It then resumes a replacement on a newer commit in a second worktree.

```sh
(
  set -eu
  root=$(mktemp -d)
  trap 'rm -rf "$root"' EXIT
  export HOME="$root" GIT_CONFIG_NOSYSTEM=1
  attempt=$(python3 -c 'import sys
from workers.leases import Leases
print(Leases(sys.argv[1]).claim("A").attempt_id)' "$root")
  work="$root/$attempt"
  git init -q -b main "$work"
  git -C "$work" config --local factory.repository fixture
  echo sample > "$work/input"
  git -C "$work" add input
  git -C "$work" -c user.name=Fixture -c user.email=fixture@example.invalid commit -q --allow-empty -m base
  git -C "$work" checkout -qb topic
  git -C "$work" -c user.name=Fixture -c user.email=fixture@example.invalid commit -q --allow-empty -m topic

  python3 -m workers.checkpoints handoff "$root" "$attempt" > "$root/before"
  python3 -c 'import json, sys
before = json.load(sys.stdin)
progress = {"completed": ["trace-input"], "next": "inspect-output",
            "checks": {"parser": {"kind": "observation", "inputs": ["input"],
                                  "result": "pass", "evidence": "local-7"},
                       "land": {"kind": "approval", "result": "pass", "evidence": "evidence-8"}}}
print(json.dumps(dict(version=before["version"], tree=before["tree"], progress=progress)))' \
    < "$root/before" | python3 -m workers.checkpoints save "$root" "$attempt"
  python3 -m workers.checkpoints handoff "$root" "$attempt"
  git -C "$work" branch -f main HEAD
  python3 -m workers.checkpoints handoff "$root" "$attempt"
  python3 -m workers.checkpoints resume "$root" "$attempt" --current "$(git -C "$work" rev-parse main)"

  git clone -q --bare --no-hardlinks "$work" "$root/mirror"
  retry=$(python3 -c 'import sys
from workers.leases import LEASE_MINUTES, Leases
leases = Leases(sys.argv[1])
leases.advance(LEASE_MINUTES)
print(leases.claim("A").attempt_id)' "$root")
  work="$root/$retry"
  git clone -q --no-hardlinks -b main "$root/mirror" "$work"
  git -C "$work" config --local factory.repository fixture
  echo unrelated > "$work/notes"
  git -C "$work" add notes
  git -C "$work" -c user.name=Fixture -c user.email=fixture@example.invalid commit -q -m notes
  python3 -m workers.checkpoints resume "$root" "$retry" --current "$(git -C "$work" rev-parse main)"
)
```

## Resume a replacement

Use `resume ROOT ATTEMPT --current FULL_COMMIT [--base main]` before starting
the replacement's own investigation. The Python equivalent is
`workers.checkpoints.brief.resume(root, attempt, current=commit, base="main")`.
Both briefs keep `parser` with `local-7` and require fresh approval for
`land`. Only the example dispatcher advances the clock and claims a retry.

1. Before the first handoff, the dispatcher assigns a unique public label
   per repository in trusted local Git config (`factory.repository`, same
   syntax as step IDs). Provision it independently on each checkout. Forks
   need distinct labels even when they share commits. This binding depends
   on the dispatcher, so never take the label from a worker or issue.
2. Use the normal save flow below. The observed tree includes the label
   when configured. For a deterministic observation, list **all** tracked
   regular files it depends on in `inputs`, including applicable tests and
   configuration. Use sorted, unique paths, at least one per observation
   and at most 128 distinct paths overall. Leave a check in the original
   format if its full inputs are unknown. Mark approvals separately.
3. Provision the active replacement on the latest local base, with the old
   commits available locally. Supply the full lowercase commit ID from the
   trusted dispatcher. Both HEAD and the selected local branch must match.
   Resume reads SQLite in read-only mode and checks the active lease and
   latest same-issue snapshot again after Git. It never enters the expired
   worktree, fetches history, opens evidence or changes ownership.

Only use results from an `assessed` brief for that revision. The brief has
at most 64 check IDs in total and fits in 8 KiB. It omits paths, completed
steps and the old next-step advice.

| Field | How to act |
| --- | --- |
| `observations` | Reuse the cited local pass or failure for investigation only. |
| `rerun` | These checks need new verification. Only a reason survives, including missing evidence, unknown inputs, dirty trees, changed or removed inputs, and unavailable history. Check budget and authority before doing any work. |
| `renew_approvals` | Obtain fresh decisions. No approval result or citation transfers. |
| `renew_access` (when present) | Ask the dispatcher to verify access for these check IDs. A refusal and missing policy give the same response. Neither implies a failed check. |
| `released` (when present) | Only the opaque result reference for each admitted check. Resolve under current permissions. No saved verdict or authority transfers. |

`missing`, `repository_unknown` (including older unlabelled checkpoints) and
`tree_unavailable` give no usable information. Start fresh. A different
repository, an inactive lease, a revision mismatch or a damaged record
rejects the request. An absent check is unknown. A recorded `fail` is a
negative observation.

Resume requires the saved base to be an ancestor of the current base.
It compares Git blob IDs and modes at the **saved HEAD** and current
commit, so an unmerged topic edit also matters. It checks endpoint state
only. It cannot detect incomplete input lists, newly relevant files, tool
or environment changes, or intervening edits reverted before comparison.
Rerun if those matter. The interruption drill in `test_resume.py` kills a
writer before publication, removes its worktree and compares a two-probe
cold run with one probe plus a verified observation in the replacement.

## Recheck a measured result

The dispatcher assigns two disjoint namespaces when saving checks.
Use `local-7` for an independent probe whose result and citation are safe
for every worker in this investigation. For a policy-controlled measurement,
reserve an immutable `evidence-921` style reference with the
[result gate](../../experiments/proposal_intake/README.md#before-returning-a-measurement).
Use that exact reference in every check citing the measurement. Old
`evidence-` citations have no independent provenance marker, so they also
require the gate. Verify old local probes independently before saving new
local references. Never relabel a restricted result or let worker text
choose the namespace, check IDs, recipient, destination or policy.

The CLI has no authority reader and always withholds these references.
For renewal use Python in the trusted dispatcher. Keep the original
`Approval`, indexed `Result` and charged trial private. Obtain a fresh
`Access` for the authenticated recipient and destination from an independent
reader, using the lease clock's current minute. Include the earliest expiry
and all currently readable sources. Omit the entry on any uncertainty.

```python
from workers.checkpoints.brief import ReleaseEvidence, resume

proof = ReleaseEvidence(attempt, repository, original, indexed_result, access)
brief = resume(root, attempt, current=commit, recipient=recipient,
               destination=destination, grants={original.result_ref: proof})
```

Bind each proof to the active attempt and its repository label. Resume
checks the reference returned by the gate, both policies, approval ID,
recipient, destination, source projects and revisions, test, ceiling and
exclusive deadlines. Only admitted checks proceed to input comparison.
Retry with fresh evidence if the clock advances during release. Read access
never restores a workflow approval, changes a charge or authorizes a repeat.
Use the existing repeat guard and private trial history before any new run.

[The offline drill](test_access.py) uses the existing file control, drops
the Loft grant after saving and compares replacement briefs with renewed
and absent access. Run `python3 -m unittest workers.checkpoints.test_access -v`.
The dispatcher must ensure unique reference bindings and stable authority
during delivery. This adapter cannot authenticate its caller, detect
misclassified data, or prevent revocation after the check. Recheck on each
later read. Keep all proof objects outside checkpoints and worker output.

## Render a resumed assignment

For one decision, call [render_resumed](assignment.py) in the trusted Python
dispatcher in place of attaching a resume brief. Use the original
[`Request`](../../providers/contract.py) for the active lease. Its `id` is
the attempt ID and its `issue` must match that lease. Include all ordinary
task data, permissions and budgets up front. Leave `evidence_references`,
`memory_brief` and `memory_review` unset.

1. Keep a private set of all material outcomes for the decision, including
   the ones at risk of disappearing. Never reconstruct this set from the
   readable subset. Supply `None` if coverage or classification is unknown.
2. Use the [result grants above](#recheck-a-measured-result). Build a private
   map from proposal digest to `Reference(check_id, evidence_id, report)`.
   Follow the [selector guidance](../../integrations/exograph/brief_candidates/ranking.md)
   for eligibility, execution identity, outcome and exact permitted line.
   Never obtain text or classification from checkpoint fields. A reference
   needs an exact check and evidence match in the current resume projection.
3. Supply an independent `review(reference)` lookup for this reader, task,
   revision and destination. Return the fresh
   [proposal Result](../../integrations/exograph/brief_candidates/) for
   that exact binding, or `None` when missing. Check the entire report,
   including its line, against the reviewed source. A replacement needs its
   own approval even if the execution or outcome is unchanged. Skip collection
   and briefing entirely on a general read denial.

```python
from workers.checkpoints.assignment import Reference, render_resumed

candidates = {digest: Reference(check, evidence, report)
              for digest, check, evidence, report in verified_rows}
assignment = render_resumed(root, request, current=commit, required=outcomes,
                            candidates=candidates, review=fresh_reviews.get,
                            recipient=recipient, destination=destination,
                            grants=grants, byte_limit=current_limit)
wire = assignment.wire
```

Send only `wire` unchanged on stdin. The [assignment renderer](../assignment_evidence/briefing.py)
charges the complete serialized request, including JSON framing and escaping.
An unavailable checkpoint, missing outcome, unresolved dispute or insufficient
space adds only `Evidence incomplete.` to the task. This gives no verdict.
Only a complete selection can communicate an approved negative observation.
A known empty decision (empty outcome set and inventory) and an explicit
proposal access denial both leave the task alone. Keep the private selection
to distinguish them. Stop on errors, including a task or required marker
that cannot fit, a changed snapshot or an expired lease.

Run `python3 -m unittest -v workers.checkpoints.test_assignment` from the
repository root. The [synthetic drill](test_assignment.py) checks exact bytes
and an isolated receiver's receipt. Revoking only the contrary execution
leaves 465 bytes including the marker at a 613-byte limit. With access restored,
512 bytes still allows only the marker. Both lines fit at 513 bytes. The
ordinary task takes 416 bytes.

The dispatcher must authenticate reviews and preserve the original outcome
set. This adapter cannot discover omitted outcomes or detect a mislabeled
line. Keep access stable through delivery and repeat the whole call on
delay or retry. The drill simulates proposal decisions and verifies delivery
only. Other transports need separate accounting. The CLI remains unchanged.

## Use it in the workflow

The trusted dispatcher owns a private lease root (mode 0700). Give each
attempt its own checkout. Run the command from the dispatcher's trusted
Factory repository root, supplying the lease root and **current** attempt
ID. It locates the attempt workspace automatically. Use the same local
`--base BRANCH` (default `main`) for **every** save, handoff and resume in an
investigation. The snapshot identifies the base by commit ID. Switching branches
can hide movement of the original branch if the new one still points to
that commit. No fetch, lease renewal or time advance occurs. Keep using the
existing heartbeat and simulated clock.

1. Before investigating, call `handoff(leases, attempt_id, base="main")` from
   `workers.checkpoints` or run the handoff command. Keep its top-level
   `version` and `tree` for the next save.
2. At each completed step, call
   `save(leases, attempt_id, version=version, tree=tree, progress=progress)`
   or send the same three fields as one JSON object on standard input.
   Replace the whole snapshot and retain the returned new version. Include
   only results obtained on that tree. After edits, observe again and rerun
   affected checks. A changed observation or a stale version rejects the save.
3. After interruption, stop the old process before reusing a workspace.
   Read again, including after an ambiguous save. For `reusable` work,
   continue at `progress.next`. For `requires_resume`, use the filtered
   brief even on the same lease. Pin the checkout to the trusted current
   base first, preserving any work separately. If that is impossible,
   start fresh. Rebuild the next step from verified observations, renew
   required decisions and keep the handoff version for the next save.
   Check the lease again before acting or completing.

| Handoff status | What the reader knows |
| --- | --- |
| `missing` | No saved checkpoint. A null tree separately means Git observations were unavailable. |
| `reusable` | Same active lease, base and HEAD, clean at both observations. Keep the completed steps and check outcomes, including failures. |
| `invalidated` | Use any returned snapshot as history only. Reasons include a moved base or HEAD, changed repository label, dirty saved or current state, unavailable tree, expired source lease or inconsistent path lists. With `requires_resume`, a protected citation or approval suppresses the entire raw checkpoint even on the same lease. Use resume for the filtered brief. The current tree and save version remain available. |

A retry gets the newest available snapshot from the **same issue** when it
has none of its own. Even with identical commits that history is invalidated.
Version zero starts the new lease. Never open an expired workspace to recover
a checkpoint. Inactive attempts, unavailable storage and corrupt records
return errors (nonzero CLI exit). There is no fallback to older evidence
after a read error. Corrupt history can block a retry's first handoff.
Stop the affected workers and have the dispatcher quarantine the damaged
`<attempt_id>.json` in private storage once its source lease has expired.
Read again under the current lease and repeat any unverified work. Never
reset a live lease's version by moving its checkpoint.

## Local format and limits

- `checkpoint` contains the source attempt, version, observed tree and progress.
  The tree holds full base and HEAD commit IDs, a dirty flag and the sorted
  union of base-to-HEAD changes and Git status paths (including staged and
  nonignored untracked files). Missing refs, unsupported names or excessive
  output yield a null tree and prevent saving. Git output is capped at 32 KiB
  per command, with at most 128 relative paths of 200 ASCII characters each
  using letters, digits, dot, underscore, hyphen and slash.
- `completed` holds up to 64 distinct step IDs. `next` identifies one
  unresolved step. `checks` maps up to 64 IDs to `pass` or `fail` results
  with an evidence ID (`local-` or `evidence-` and 1–10 digits) or null. Absent checks
  are unknown. Null evidence means no reference was supplied. IDs start
  with a lowercase letter and use lowercase letters, digits and hyphens
  (40 characters maximum). New saves reject progress labels containing
  `evidence-` immediately followed by a digit. The bare prefix is allowed.
  Old labels containing citations suppress raw handoff. Resume omits old
  advice and replaces each affected check ID with `<redacted>` in the
  renewal list. Have the dispatcher reconcile these privately before
  assigning public names. Unaffected checks remain eligible.
  Use public, non-sensitive labels and filenames.
  No free-form field, command, transcript or check output is accepted.
  The format cannot detect secrets deliberately encoded in valid names.
  Evidence is never opened. Resolve it only under the original access policy.
- Each JSON request and saved snapshot is limited to 64 KiB. Publication
  uses a private file, fsync and atomic rename under the lease write lock.
  A crash can leave one ignored staging file per attempt until the next save.
  Dispose of records with the simulated lease root. This local adapter uses
  `Leases._transaction` and reads the existing attempts and clock tables so
  expiry cannot race publication. A public transaction callback would remove
  that private dependency. No shared schema changes are needed.

This is a local simulation for trusted standalone repositories with ordinary
Git settings and a single dispatcher security boundary. Keep the root,
database and Git metadata under dispatcher control. Do not use untrusted
Git configuration, filters, sparse checkouts, hidden index changes or linked
worktrees. The API is not a sandbox against another process with filesystem
access. Keep the checkout stable during observations and checks. Git and the
lease database cannot take a joint snapshot. Ignored files, changes between
observations, external dependencies and remote branch movement are outside
the comparison. Results convey no authority to merge or skip required gates.
