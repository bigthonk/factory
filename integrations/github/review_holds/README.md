# Surface review holds across a live PR queue

`integrations/github/review_holds/` scans authorized pull request bodies, review summaries, inline review comments, and current revision metadata to produce one queue of explicit review holds.

It is **offline by default** and works **without** the adjudication packet generator from PR #148. It never mutates GitHub reviews, comments, checks, or branches, and never infers merge clearance from clean checks, mergeability, or the absence of a comment.

## Why this extends `integrations/github/`

The existing [GitHub outcomes adapter](../README.md) (`reader.py` and `outcomes.py`) intentionally discards PR descriptions and does not read PR reviews or comments. When a PR branch is `MERGEABLE` with green checks (`checks.verdict == "passed"`), `outcomes.py` shows `state: "open"` and cannot surface final-round blockers or missing verdicts described in PR prose (such as the public structures of PRs #118, #109, and #148).

This module reuses `integrations.github.reader.references` to associate authorized PRs with closed issues and optionally consumes `outcomes.py` output (`--outcomes`) or a `reader.py` checkpoint (`--checkpoint`) to cross-check current head revisions and check verdicts without changing any shared files or schemas.

## Run offline checks and replay

From the repository root with Python 3.9 or newer (standard library only, no accounts or network):

```sh
python3 -m unittest discover -s examples/replay
python3 -m unittest discover -s integrations/github/review_holds -v
python3 -m integrations.github.review_holds replay
```

On Python 3.12.3, the four starter tests, 54 module tests and all 10 synthetic replay cases passed. The live reader was exercised with simulated GET responses. Live API behavior and a Python 3.9 runtime remain unverified.

The replay compares scanner output on the synthetic public fixture ([fixtures/queue_replay.json](fixtures/queue_replay.json)) against hand-labeled expectations ([fixtures/hand_labels.json](fixtures/hand_labels.json)) covering:

- **PR #118 structure**: explicit `Not ready to merge` banner, 5-round summary table with fixed rounds 1–4 and open round 5 (`1` blocker, `4` should-fix, `1` nit) at cited current head `abee1fe` (ignoring `main at f87a872` from `## Verification`), plus findings table `B1`, `S1`–`S4`, `N1`.
- **PR #109 structure**: prose-only `## Claude review` where the 5th attempt ended before returning a verdict at the review limit with no cited head (`missing_verdict: true`, `cited_head: null`, `head_match: "uncited"`, severity counts `null` rather than `0`).
- **PR #148 structure**: explicit final-round hold at `f286a98` with `1` blocker, `6` should-fix, `1` nit (`B1`, `S1`–`S6`, `N1`) and a non-review `## Summary` mentioning "open unresolved findings" without false-positive cross-talk.
- **Fixed historical tables**: both a historical round table ending in a `CLEAN` round (#201) and a findings table where every row is marked `Fixed`/`Resolved` (#202) produce no explicit hold while still keeping `clearance: "not_inferred"`.
- **Replaced head**: an explicit hold citing an older SHA (`1122334`) after the branch moved to a newer head (`9988776`) is grouped separately under `outdated_holds` (#203) and is **not** marked cleared.
- **Reviews and inline comments**: a current `CHANGES_REQUESTED` review stays in `current_holds` while an older inline comment on a previous commit stays separated in `pr.outdated_holds` (#204).
- **Clean checks with zero comments** (#205): classified `no_explicit_hold`, never cleared (`clearance: "not_inferred"`, `checks_do_not_clear: true`).
- **Missing data vs. negative result** (#206): `reviews: null` / `review_comments: null` places the PR in `incomplete` (`has_explicit_hold: null`) instead of claiming no hold exists.
- **Untrusted / non-prose shielding** (#207): fenced code blocks, HTML comments, and comments with `authorized: false` are ignored without leaking prose.

## Using this from the existing workflow

### 1. Scan an authorized local export (recommended default)

Assemble one authorized JSON export for a single repository and access boundary, then scan it offline:

```sh
python3 -m integrations.github.review_holds scan \
  integrations/github/review_holds/fixtures/queue_replay.json \
  --access-boundary public-synthetic \
  --format text
```

This example writes the queue and exits 1 because synthetic PR #206 omits review sources and #207 withholds a comment. Both `scan` and `gh` exit 0 for a complete observation, 1 for incomplete observations (including partial PRs), 2 for invalid inputs or output errors, and 3 for a failed top-level live query. The `replay` command exits 0 when the output matches the labels, including expected gaps. No exit code grants merge permission.

Pipe JSON on stdin (`scan -`) or write atomically to a regular file with `--out <path>` (symlinks, FIFOs/special files, and input overwrites are refused).

Use the fixture as the export format. Supply `authorized: true`, `access_boundary`, `repository` and `pulls`. Each PR needs a positive `number`, `state`, `head_sha`, `body` and arrays of `comments`, `reviews` and `review_comments` for a complete observation. Supply each item's body, review state for reviews and, when known, its numeric ID, GitHub URL and commit ID. Use `body_authorized: false` to withhold just the PR description. Omitted authorization flags inherit export permission. An explicit denial always takes precedence over an allowed association.

To cross-check head revisions and check verdicts against an existing `integrations/github/outcomes.py` report or `integrations/github/reader.py` checkpoint:

```sh
python3 -m integrations.github.review_holds scan export.json \
  --access-boundary public-synthetic \
  --outcomes outcomes.json \
  --format json
```

The raw output of `outcomes.reconstruct(snapshot)` lacks provenance. Wrap it in a JSON object with `authorized: true`, the export's `repository` and `access_boundary`, and the result under `outcomes`. Direct reports with those repository and boundary fields alongside `pulls` also work. Alternatively, use `--checkpoint checkpoint.json` with an existing reader checkpoint. The reader records the repository but has no boundary field, so only use a checkpoint from the same authorized context. A missing snapshot makes the observation incomplete.

If the export's `head_sha` disagrees with `outcomes.pulls[n].checks.revision`, the PR is flagged with `revision_metadata_conflict: true` and its holds stay in `current_holds` with `head_match: "unknown_current_head"`. A checkpoint cannot override a head movement detected during a live read.

### 2. Optional read-only live query via `gh`

When an operator explicitly chooses to query GitHub live with an authenticated `gh` CLI:

```sh
python3 -m integrations.github.review_holds gh \
  --repo owner/name \
  --access-boundary operator-live-queue \
  --format text
```

The `gh` subcommand invokes **only** `gh api --method GET` endpoints (`/pulls`, `/pulls/<n>`, `/issues/<n>/comments`, `/pulls/<n>/reviews`, `/pulls/<n>/comments`) with `shell=False` and no write operations. If a sub-resource fails (for example HTTP 403 on inline review comments), it is recorded as `null` (missing data) rather than `[]`, and raw `gh` stderr is suppressed to avoid leaking credentials or host details.

By default the live reader includes evidence readable by the selected GitHub account, including contributor PR bodies and app comments. To restrict evidence to selected associations, pass `--allowed-associations OWNER,MEMBER,COLLABORATOR`. Any excluded source makes the observation incomplete. All readable prose remains untrusted.

A later authorized approval supersedes a structured change request only when the same reviewer and commit can be verified. The live adapter replaces account IDs with per-PR integers. Local exports can supply a stable per-PR `reviewer_key`, `commit_id` and timezone-aware `submitted_at` on each review. Missing or ambiguous ordering retains the request. Independent prose holds remain visible regardless of approval.

If available, a PR-level `review_decision` or `reviewDecision` of `CHANGES_REQUESTED` supplies an uncited hold when no current review already accounts for it. GitHub REST responses may omit this aggregate decision. For inline comments, the original commit identifies the revision where the comment was submitted, even if GitHub updates its line position on a newer commit.

### 3. Hand off to review routing / independent adjudication

- Inspect `current_holds` first: these PRs have explicit holds matching the current head, lacking a cited head (`uncited`), or missing/conflicting head metadata (`unknown_current_head`).
- Inspect `outdated_holds` separately: the branch head moved after the hold was recorded, which means the prose hold cites an older revision — **not** that the underlying findings were resolved.
- Each PR occupies one top-level queue. `summary.outdated_hold_prs` counts outdated-only PRs. `summary.prs_with_outdated_evidence` also includes mixed PRs such as #204, whose older evidence is under `current_holds[].outdated_holds`.
- Inspect `incomplete` before assuming a PR has no holds: one or more authorized sources were absent.
- Treat `no_explicit_hold` only as "no explicit hold signal appeared in the scanned authorized prose." Apply the repository's independent review policy (for example [review/route.py](../../../review/route.py)) before any operator merge decision.

## Access boundaries, redaction, and missing data

- **Fail-closed access boundaries**: `authorized: true` and a valid `access_boundary` string are mandatory on every export. When `--access-boundary` is passed, mismatching export or per-PR boundaries fail closed (exit 2) before PR details are parsed or printed.
- **Source authorization**: individual PRs or comments with `authorized: false` are excluded before prose parsing and never quoted. When `--allowed-associations` is active, excluded or unknown associations are recorded in `missing_sources`. Withheld bodies and comments prevent a complete negative result.
- **Quoted material redacted by default**: default output sets `quoted_material_redacted: true` and emits only structured metadata (PR number, SHAs, hold codes, counts, finding IDs, and GitHub URL/locator evidence links with `quoted_excerpt: null, redacted: true`). Pass `--include-quotes` explicitly to opt into short, whitespace-collapsed, secret-scrubbed excerpts.
- **Missing data vs. negative result**:
  - Unclosed Markdown fences and HTML comments are recorded as incomplete. Their contents remain excluded from prose evidence. Round tables with a final `Fixed` status represent historical totals unless the status also explicitly indicates outstanding findings.
  - `pulls: []` is a known empty queue (`complete`); `pulls: null` is an incomplete queue (`status: "incomplete"`, exit 1).
  - In local exports, empty arrays and `body: ""` are observed empty sources. Null or omitted sources record `missing_sources` and prevent a `no_explicit_hold` classification. The live reader converts an explicit REST `body: null` to an empty string. An absent field stays unknown.
  - On a `missing_verdict` hold (like PR #109) or a body-less `CHANGES_REQUESTED` review, unresolved severity counts are `null` (`?` in text output), never `0`.

## Limitations

- **Prose is untrusted evidence only.** The scanner uses deterministic Markdown and phrasing rules. Non-standard wording, examples in ordinary prose and historical discussions can cause misses or false positives. Review tables and inline severity labels belong under headings such as `## Review` or `## Grok review`. A standalone `CHANGES REQUESTED` verdict is prose evidence. It carries no GitHub approval authority.
- **Revision matching.** The scanner compares abbreviated SHA prefixes locally and cannot prove uniqueness. It combines an uncited banner with a supporting table citing the current head, keeping an uncited banner separate from a table citing an older head. Multiple citations inside one sentence can be ambiguous. Check individual evidence links and conflict flags before acting.
- **Redaction covers quoted prose.** The report retains structured metadata including repository, access boundary, base branch and check verdict. Keep reports within the same access boundary. Opt-in quote scrubbing recognizes only selected patterns and cannot guarantee removal of sensitive content.
- **No authentication of local exports.** The caller/exporter is responsible for authenticating local JSON files, enforcing repository/boundary scope, and supplying consistent revision snapshots.
- **No command execution or URL fetching.** Finding descriptions and reproduction steps are never executed, and external links inside prose are never followed; only validated `https://github.com/...` PR/comment URLs appear in `evidence_links`.
- **Multi-source count ambiguity.** When multiple independent comments on the same head omit structured finding IDs (`B1`, `S1`, ...), counts across sources are summed and marked via `current_holds` per-source entries so reviewers can inspect potential overlap.
- **Live `gh` pagination and rate limits.** GitHub REST offset pagination can shift if PRs open or close mid-read (duplicates are deduplicated, and a PR whose head moves between list and detail reads drops `head_sha` to `null`), and live reads capped by `--max-prs` mark `queue_truncated: true` (`status: "incomplete"`).

## Proposed interface extension

No shared files or schemas are modified. If `integrations/github/reader.py` is later extended to retain review-hold signals in its local checkpoint without storing raw prose, a minimal optional per-PR summary field could look like:

```json
{
  "pull": 118,
  "head": "abee1fec82703ed3291e06c45ba3edeb677eab83",
  "review_hold": {
    "queue_bucket": "current_holds",
    "cited_head": "abee1fe",
    "head_match": "current",
    "unresolved_counts": {"blocker": 1, "should_fix": 4, "nit": 1},
    "missing_verdict": false,
    "clearance": "not_inferred"
  }
}
```

Expected consumer behavior: `outcomes.py` keeps `state: "open"` unchanged, while queue consumers treat any `current_holds`, `outdated_holds`, or `incomplete` record as requiring independent review or adjudication rather than inferring readiness from `checks.verdict == "passed"`.
