# Adjudication Packet Generator and Decision Validator

When a change reaches its review round limit (for example, round five), [`review/route.py`](../route.py) recommends `adjudicate`, or an interrupted fifth review leaves no verdict in the stream at all. This directory provides a local, offline tool that:

1. Builds an exact, deterministic **adjudication packet** (JSON or Markdown) from a `review/route.py` event stream and local authorized round context.
2. Validates a **structured decision artifact** (checking reviewer/owner independence, current head revision, base freshness, access boundary, and full finding/missing-verdict coverage) and translates it into existing `review/route.py` events.

It **never** approves a change, modifies branches or input files, invokes commands from review text, or auto-merges.

## Run offline

From the repository root, with Python 3.9+ and no accounts or network:

```sh
# Replay and verify all four bundled synthetic verification scenarios
python3 -m review.adjudication_packet replay

# Generate a Markdown packet for the journal-discrepancy scenario
python3 -m review.adjudication_packet generate \
  --events review/adjudication_packet/fixtures/journal_discrepancy/events.jsonl \
  --context review/adjudication_packet/fixtures/journal_discrepancy/context.json \
  --format markdown

# Validate a structured decision and feed the reconciled stream into the existing router
# only when validation succeeds (pass --limit <N> whenever context.json uses a non-default limit)
mkdir -p review/adjudication_packet/.local
python3 -m review.adjudication_packet validate \
  --events review/adjudication_packet/fixtures/missing_fifth_verdict/events.jsonl \
  --context review/adjudication_packet/fixtures/missing_fifth_verdict/context.json \
  --decision review/adjudication_packet/fixtures/missing_fifth_verdict/decision_valid.json \
  --emit-stream review/adjudication_packet/.local/combined-events.jsonl \
  && python3 review/route.py review/adjudication_packet/.local/combined-events.jsonl --brief
```

Run the test suites from the repository root:

```sh
python3 -m unittest discover -s examples/replay
python3 -m unittest discover -s review
python3 -m unittest discover -s review/adjudication_packet
```

## Workflow integration

1. **Collect inputs locally:** Take the issue's `review/route.py` JSONL event stream and assemble a local `context.json` recording the issue's acceptance criteria, reviewed revision, `reviewed_base` and `current_base`, `access_boundary`, `authorized_rounds` (including any round whose verdict is missing), optional `finding_criteria`, and optional `prior_responses`.
2. **Generate the packet:** Run `generate` (JSON for tools, Markdown for humans). Missing-verdict rounds are placed in their authorized round order before computing router state so post-limit reviews cannot clear findings and missing-verdict reviewers cannot clear blockers through historical adjudications; if inserting an unanchored missing round would retroactively authorize a previously rejected adjudication or close an open finding, generation fails closed with an error. Historical adjudications and historical review closures are also checked against the complete author/reviewer sets across all revisions (`historical_independence_errors`). Every reproduction command (including historical adjudication and prior-response evidence) is preserved strictly as inert text (`"inert": true, "executable": false`) and never executed. Markdown includes authorized rounds, missing-verdict prior dispositions, non-blocking context (nits, out-of-scope suggestions, closed findings, rejected attempts), and prior-response evidence, while escaping single-line text and dynamically fencing multiline text so untrusted content cannot alter packet structure.
3. **Hand to one independent adjudicator:** Share the packet within the source repository's access boundary. The adjudicator must not appear in `owner_independence.ineligible_adjudicators` (all authors across revisions plus all reviewers across authorized rounds, including missing-verdict rounds). `disposition_needed.allowed_verdicts` (including reopening closed blocking findings listed in `reopenable_finding_ids`) and `blocking_prerequisites` match the exact rules enforced by `validate`. Whenever fresh adjudication is required (including after a base change), every open unresolved finding and every open missing-verdict hold must be covered.
4. **Validate and translate:** Run `validate` on the returned structured decision artifact.
   - Exit `0`: accepted. Standard output is scoped strictly to the selected issue and omits unrelated issues from multi-issue streams. Optionally emit translated events (`--emit-events`, allowed only when `append_only_safe` is true) or an issue-scoped chronologically reconciled stream (`--emit-stream`, always safe and never exporting unrelated issues' events) and run `review/route.py` (passing `--limit <N>` to match `context.json` whenever `limit` is not `5`). The router moves to:
     - `fix` when any finding/hold is upheld **or** when head checks are `failed` (even if all findings were cleared),
     - `check` when all findings are cleared and head checks are `missing`,
     - `operator decision` only when all findings are cleared, head checks `passed`, and `base_status` is `unchanged`.
   - Translated missing-verdict placeholders (`missing-<issue>-round-<N>-<seq>`) can be fed back into `generate` with the original `context.json` without losing missing-verdict provenance (including after issue-scoped `--emit-stream` exports). Placeholder matching verifies the exact event and finding schema (rejecting unexpected fields), deterministic collision-free event ID and finding tracking ID, reviewer, revision, empty `fixed`, and exact missing-verdict claim. (Note: events are not cryptographically signed; an exact field-for-field forge with matching IDs and claim would match.)
   - Exit `1` means the decision stays pending. No events are emitted and existing outputs stay untouched. Chain downstream `review/route.py` calls with `&&` so stale exports are never replayed. The validator checks access labels before reading the event stream or constructing a packet. On a boundary failure it preserves the context's `access_boundary` label, redacts both route summaries and returns no issue, digest or recommendation. Inspect `errors` for independence, revision/base freshness, access boundary or coverage failures.
   - Exit `2`: malformed input, duplicate JSON keys, unauthorized review event, unsafe output destination (including hard-linked inputs or colliding outputs), or usage error.
5. **Operator policy decides landing:** Even when `review/route.py` reports `operator decision`, landing still requires the operator's own trusted approval policy outside this tool.

## Missing data vs. negative results

The packet and validator never collapse missing observations into clean or negative results:

| Condition | Missing data representation | Negative / clean representation | Effect on validation |
| --- | --- | --- | --- |
| Review history | An empty `authorized_rounds` list gives `verdict_completeness: "missing_data"` | A clean result requires at least one completed verdict | Below the limit, no adjudication or individual dispositions are required, even if the reviewed revision is stale |
| Fifth review round | `status: "missing_verdict"`, `verdict_completeness: "missing_data"`, listed in `missing_verdicts` and `missing_data` | `status: "completed"` with `findings: []` and `verdict_completeness: "complete_no_unresolved"` | Incomplete if `missing_verdict_decisions` omits the round; valid decisions translate into a deterministic placeholder + adjudication so `route.py` enforces the limit honestly |
| Head checks | `checks_on_head: "missing"` in `missing_data` | `checks_on_head: "failed"` or `"passed"` | Clearing findings yields `check` when checks are missing, `fix` when checks failed, and `operator decision` only when checks passed |
| Finding evidence | `evidence_status: "missing"` or `"historical_only"` for lower-rated evidence or evidence predating a verified fix | `evidence_status: "recorded"` with an inert command supporting the current severity and scope | Reopening a fixed finding without fresh support leaves an evidence gap in `missing_data`. Historical commands remain available separately. |
| Base revision | `base_status: "missing"` in `missing_data` | `base_status: "unchanged"` or `"changed"` | Missing base fails closed (`missing_base_revision`); changed base blocks `clear_findings` until rebased |
| Acceptance criteria | `acceptance_criteria_status: "missing"` vs `"empty"` | `acceptance_criteria_status: "present"` | Missing or empty acceptance criteria fail closed during validation |
| Access boundary | `access_boundary_status: "missing"` in `missing_data` | `access_boundary_status: "present"` | Missing packet boundary fails closed (`missing_packet_access_boundary`) |
| Reviewer identity | `independence_complete: false` with `missing_identities` | `independence_complete: true` | Missing reviewer identity fails closed (`incomplete_independence_data`) |

## Local input formats

No shared `review/route.py` schema is changed. Context and decision artifacts are local to `review/adjudication_packet/`.

- **`context.json`**: `issue`, `reviewed_revision`, `authorized_rounds` (sequential from `1`, each `"completed"` with matching stream `event_id`, or `"missing_verdict"` with `event_id: null` and `reason`), optional `limit` (default `5`), `reviewed_base`, `current_base`, `access_boundary`, `acceptance_criteria` (`[{"id", "text"}]`), `finding_criteria`, and `prior_responses`. Any `review` event in the stream for `issue` not matching an authorized round or its deterministic missing-verdict placeholder fails closed.
- **Structured decision artifact**: `artifact_version` (`1`), `issue`, `adjudicator`, `revision`, `base_revision`, `access_boundary` (must match packet), `verdict` (`"clear_findings"`, `"uphold_fixes_required"`, or `"reject_change"`), `summary`, `decisions` (covering every unresolved code finding ID with `uphold`, `dismiss`, or `fixed` + `reason`, plus `evidence` when `fixed`), `missing_verdict_decisions` (covering every open missing-verdict round with `uphold` or `dismiss` + `reason`), and optional `packet_digest`.

## Access boundaries and limitations

- **Access boundaries:** Preserve the packet's `access_boundary` label across handoffs and do not publish restricted packets, transcripts, or internal evidence into public repositories. Decision validation requires an explicit packet boundary, preserves that boundary label on rejected results, redacts evidence-bearing summaries on boundary failure, and scopes validation output and `--emit-stream` strictly to the selected issue so unrelated issues in a shared stream are never disclosed.
- **Local outputs** must be new paths or regular files in existing directories. The tool rejects symlink destinations (including dangling links), special files such as FIFOs, aliases of inputs including hard links, and duplicate destinations. It stages all outputs before replacing files individually with `os.replace`. Rollback after a later error is best effort. Use a directory under your control and avoid concurrent changes.
- **Reproduction commands** remain inert text. The tool never executes them, calls `git`, edits branches or changes input files.
- **Identity is not authenticated:** Matching `review/route.py`, author/reviewer/adjudicator names are compared case-insensitively after trimming whitespace. One party using two distinct names appears as two parties; callers must supply trustworthy identities.
- **Authorized rounds and base revisions are caller-supplied:** The tool checks internal chronological consistency against the event stream, but does not inspect Git ancestry or hosting APIs. Re-generate the packet whenever the head or base branch moves.
- **Finding IDs are literal:** As in `review/route.py`, findings are tracked by ID rather than prose similarity.
