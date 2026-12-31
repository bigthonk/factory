# Check a finding before the next handoff

Run from the Factory root on POSIX with Python 3.9+ and Git 2.29+ on the
system path. The demo uses a temporary home, a synthetic merge, a real
`git revert`, a revert of the revert and a new approved setting.

```sh
(set -e
export HOME="$(mktemp -d)" PYTHONNOUSERSITE=1
trap 'rmdir "$HOME"' EXIT
python3 -m unittest discover -s examples/replay
python3 -m unittest discover -s integrations/exograph/outcomes
python3 -m unittest discover -s integrations/exograph/artifact_observer
python3 -m unittest discover -s metrics/retention_window
python3 -m unittest discover -s examples/retained_finding
python3 -m examples.retained_finding.demo
)
```

The demo prints four reports, each ending one commit later. The original
trial remains retained throughout.

| Tip slot | Synthetic tree value | Observer against original | Current state | Review request |
| --- | --- | --- | --- | --- |
| 1 | large | match | retained | null |
| 2 | small | mismatch | reversal | `{"claim": 1, "slot": 2}` |
| 3 | large | match | restoration | null |
| 4 | medium | mismatch | replacement | null |

## Collect a private range

Before reuse, the trusted launcher selects one finding and an inclusive
first-parent range from its accepted merge or squash through the desired
tip. Authenticate the repository mapping, landing records, independent
checkers, approvals and inputs. Check current access and revocation for
this reader, project, repository, vault, issues, evidence, commits and
comparisons before collecting and again before releasing results. Keep
the plan, snapshots and report private outside the checkout. Never let a
worker, issue or artifact choose the repository, range or predicates.

* Prepare a JSON object for `--input`, keyed by full lowercase commit ID.
  Each value is that issue's [frozen outcomes input](../../integrations/exograph/outcomes/README.md#collect-an-authorized-snapshot)
  through step 4, with the selected trial's `check` absent or null. Use
  the exact key in both landing and acceptance. Preserve real attribution.
  A later commit without a comparable accepted trial stays in the range
  but has no entry in either input or rules. Never copy an earlier trial
  to fill a gap.
* Prepare the separately trusted JSON `--plan` as in [inputs](demo.py).
  `writer` is the original evidence writer. `revisions` lists 1–32 distinct
  full IDs, oldest first, including every first-parent commit. For example,
  take up to 32 entries from a trusted local first-parent log at the chosen
  tip, stop at the original and reverse the list. Reject a range that can't
  reach the original within the limit. `rules` maps the same keys as the
  input, including the required original, to complete [observer rules](../../integrations/exograph/artifact_observer/README.md#authorize-one-observation).
  Each binds its own issue, attempt, change, revision, checker and time.
  Writer, versioned evidence, artifact, expected label, path, field and
  typed comparison must stay fixed.
* Optional `replacement` holds a `decision` in the existing
  [retention replacements format](../../metrics/retention_window/README.md#collect-a-private-window)
  and a `target` of the comparison's scalar type. Use a distinct opaque
  decision value label other than `different` or `mismatch`. Including an
  authorized decision also permits an exact equality check against the
  target on mismatches at and after that slot. Only a confirmed match
  gets that label. The retention tool carries an explanation only across
  repeated verified values, ignoring gaps. Approve both comparisons
  explicitly. Even one-bit queries can disclose data.

Set `REPO` to the approved checkout and `PRIVATE` to the private directory.
Supply the expected scope independently.

```sh
python3 -m examples.retained_finding --project p0 --repository sample/pools \
  --vault demo --repo "$REPO" --plan "$PRIVATE/plan.json" --input "$PRIVATE/input.json"
```

## Use the report

Only a verified match at landing opens a window. A mismatch there is
`reverted_at_landing` and cannot count as a later reversal. An unavailable
original is unknown. Even when no window opens, the range check verifies
each later child's first parent against the previous ID. A contradictory
edge rejects the range. The check stops at the first missing or unreadable
child, leaving that slot and the unprovable suffix unknown.
An unavailable field or trial leaves just that checkpoint unknown.

Before the next assignment, use `current` and the [window and gaps](../../metrics/retention_window/README.md#read-the-history).
For a current unexplained reversal, route only `review_request` within the
same authorized inventory to an independent reviewer. Claim 1 selects
the original trial in this run and the one-based slot selects the commit
in `revisions`. Resolve the evidence through the original rule. A repaired
or deliberately superseded finding has no outstanding reversal request.
An unknown tip also has no request. Withhold conclusions and collect the
missing evidence before relying on it. A null request never grants approval.
The command sends nothing and cannot change any decision.

The plan and input are regular UTF-8 JSON files limited to 256 KiB and
4 MiB respectively. Invalid inputs or scope give a fixed error and exit 2.
Use physical paths and a stable standalone local object store under the
[observer limits](../../integrations/exograph/artifact_observer/README.md#boundaries).
An isolated Git directory checks first-parent links with the same 64 KiB
commit bound and five-second timeout per command. Only one claim and one
optional correction are supported. The caller establishes default-branch
membership and tip freshness. This cannot prove intent, detect changes
inside gaps or authenticate an approval. No live services are involved.
