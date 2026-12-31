# Bind reviews and checks to exact Git revisions

`review/revision_binding/` checks review artifacts and deterministic check results
against the exact Git `base` commit, `head` commit, merged `candidate_tree`, and
independently supplied generated input digests. It marks what changed since each
review, separates deterministic checks that remain valid from reviews that must
be repeated, and keeps missing data distinct from a negative result.

It is **read-only and advisory only**. It never approves a pull request, merges a
change, mutates Git refs or objects, calls GitHub, or modifies branch protection.

## Run offline

From the repository root, with Python 3.9+, Git 2.38+, and no accounts or network:

```sh
python3 -m unittest discover -s examples/replay
python3 -m unittest discover -s review/revision_binding
python3 -m review.revision_binding demo --brief
```

The `demo` subcommand builds a disposable Git repository in a temporary home and
exercises six scenarios: an exact current binding, a dismissed review, a changed
generated input, a repeated tree (amended commit message), a force push compared
against unbound [route.py](../route.py), and a rebase onto a moved base.

## Use from the existing workflow

1. **Capture exact coordinates before starting a review or check.** Run `capture`
   on the local repository to pin `base`, `head`, `candidate_tree` (computed via
   read-only `git merge-tree --write-tree`), and any generated input digests. Pass
   unambiguous refs (such as `refs/heads/main`, `refs/heads/feature`, or full
   commit OIDs); colliding short names (for example a branch and tag sharing a
   name) are rejected as `missing_data`:

   ```sh
   python3 -m review.revision_binding capture \
     --repo . --base refs/heads/main --head refs/heads/feature \
     --boundary org/repo \
     --inputs-root ./build/generated \
     --input review_packet=review_packet.txt:review \
     --input schema_lock=schema_lock.json:all
   ```

   Attach the exact 40-character (SHA-1) or 64-character (SHA-256) object IDs and
   SHA-256 generated input digests to each review and check artifact. For a
   [composition check](../composition/README.md), use `bind_compose_report()`
   with an explicit `deterministic=True|False` declaration and pass live local
   branch tips via `capture_composition_input()` during verification so sibling
   branch deletion, movement, or merge-order changes invalidate the composition
   result.

2. **Verify historical artifacts against independent live observations.**
   The artifacts file holds only historical records (`reviews`,
   `deterministic_evidence`, `dismissals`). Current `--boundary`, current
   `--input` observations, and trusted `--author` identities must be supplied
   independently on the command line (top-level `authors` inside `artifacts.json`
   is rejected) so an artifact file cannot validate itself or suppress negative
   reviews:

   ```sh
   python3 -m review.revision_binding verify \
     --repo . --base refs/heads/main --head refs/heads/feature \
     --artifacts artifacts.json \
     --boundary org/repo \
     --author worker-a \
     --inputs-root ./build/generated \
     --input review_packet=review_packet.txt:review \
     --input schema_lock=schema_lock.json:all \
     --brief
   ```

   Schema structure of `artifacts.json` (placeholder OIDs and SHA-256 digests
   shown for illustration only; replace with outputs from `capture`):

   ```json
   {
     "reviews": [
       {
         "id": "rev-1",
         "reviewer": "reviewer-a",
         "verdict": "approved",
         "access_boundary": "org/repo",
         "base": "<40-or-64-hex-base-commit-oid>",
         "head": "<40-or-64-hex-head-commit-oid>",
         "candidate_tree": "<40-or-64-hex-candidate-tree-oid>",
         "generated_inputs": {
           "review_packet": "<64-hex-sha256>",
           "schema_lock": "<64-hex-sha256>"
         }
       }
     ],
     "deterministic_evidence": [
       {
         "id": "chk-unit-1",
         "name": "unit-tests",
         "deterministic": true,
         "binding_scope": "candidate_tree",
         "outcome": "passed",
         "access_boundary": "org/repo",
         "base": "<40-or-64-hex-base-commit-oid>",
         "head": "<40-or-64-hex-head-commit-oid>",
         "candidate_tree": "<40-or-64-hex-candidate-tree-oid>",
         "generated_inputs": {
           "schema_lock": "<64-hex-sha256>"
         }
       }
     ],
     "dismissals": []
   }
   ```

   End-to-end runnable offline snippet (materializes a synthetic repo, captures
   exact coordinates, writes matching `artifacts.json`, and verifies to exit `0`):

   ```sh
   python3 - <<'PY'
   import json, os, subprocess, sys, tempfile
   from pathlib import Path

   with tempfile.TemporaryDirectory() as td:
       root = Path(td).resolve()
       repo, gen = root / "repo", root / "gen"
       repo.mkdir(); gen.mkdir()
       (gen / "packet.txt").write_text("v1\n", encoding="utf-8")
       env = {"PATH": os.defpath, "HOME": str(root), "TMPDIR": str(root),
              "GIT_CONFIG_NOSYSTEM": "1", "GIT_CONFIG_GLOBAL": os.devnull}
       for cmd in (
           ["git", "init", "-b", "main", "--template="],
           ["git", "config", "user.name", "Synthetic"],
           ["git", "config", "user.email", "synthetic@example.invalid"],
       ):
           subprocess.check_call(cmd, cwd=repo, env=env)
       (repo / "a.txt").write_text("base\n", encoding="utf-8")
       subprocess.check_call(["git", "add", "."], cwd=repo, env=env)
       subprocess.check_call(["git", "commit", "-m", "Base"], cwd=repo, env=env)
       subprocess.check_call(["git", "checkout", "-b", "feature"], cwd=repo, env=env)
       (repo / "a.txt").write_text("patch\n", encoding="utf-8")
       subprocess.check_call(["git", "add", "."], cwd=repo, env=env)
       subprocess.check_call(["git", "commit", "-m", "Patch"], cwd=repo, env=env)

       cap = subprocess.check_output(
           [sys.executable, "-m", "review.revision_binding", "capture",
            "--repo", str(repo), "--base", "refs/heads/main", "--head", "refs/heads/feature",
            "--boundary", "synthetic/example", "--inputs-root", str(gen),
            "--input", "packet=packet.txt:all"],
           text=True,
       )
       t = json.loads(cap)
       digests = {k: v["sha256"] for k, v in t["generated_inputs"].items()}
       art = root / "artifacts.json"
       art.write_text(json.dumps({
           "reviews": [{"id": "r1", "reviewer": "reviewer-a", "verdict": "approved",
                        "access_boundary": "synthetic/example", "base": t["base"],
                        "head": t["head"], "candidate_tree": t["candidate_tree"],
                        "generated_inputs": digests}],
           "deterministic_evidence": [{"id": "c1", "name": "unit-tests", "deterministic": True,
                        "binding_scope": "candidate_tree", "outcome": "passed",
                        "access_boundary": "synthetic/example", "base": t["base"],
                        "head": t["head"], "candidate_tree": t["candidate_tree"],
                        "generated_inputs": digests}],
           "dismissals": [],
       }), encoding="utf-8")
       subprocess.check_call(
           [sys.executable, "-m", "review.revision_binding", "verify",
            "--repo", str(repo), "--base", "refs/heads/main", "--head", "refs/heads/feature",
            "--artifacts", str(art), "--boundary", "synthetic/example",
            "--author", "worker-a", "--inputs-root", str(gen),
            "--input", "packet=packet.txt:all", "--brief"],
       )
   PY
   ```

   Exit codes distinguish verified outcomes from missing data:
   - `0`: `overall_status == "current"` (current bound review and current deterministic checks; ready for operator decision under local policy).
   - `1`: `overall_status` is `refresh_required`, `negative`, or `conflict` (evidence is stale/dismissed, a current check/review is negative, or the merge conflicts).
   - `2`: `overall_status == "missing_data"` or CLI usage error (incomplete binding, missing access boundary, missing generated input digest, ambiguous ref, inconclusive check, shallow/partial repo, custom merge driver, or unrelated histories).

3. **Project verified current evidence onto existing [route.py](../route.py) history.**
   `route.py` treats `revision` as an opaque string, so reusing a logical label
   across a repair, rebase, or force push allows an old-head approval to reach
   `operator decision`. `evaluate_for_route(..., prior_events=...)` preserves the
   issue's existing `route.py` event stream (retaining unresolved findings,
   review rounds, and adjudication limits), uses stable provenance event IDs for
   idempotent replay, assigns occurrence suffixes when returning to an earlier
   revision coordinate (`A -> B -> A`), marks dismissed reviews in the returned
   history and revokes their `fixed` clearances. Pass that history back on replay
   so cached approvals stay dismissed. The bridge exposes a
   single authoritative `route_recommendation` alongside diagnostic
   `raw_route_output` and `raw_route_output_overridden`.

## What stays valid vs what must repeat

| Artifact type | Binding rule | Repeated tree (new `head`, same `candidate_tree`) | Changed `base` only (same `candidate_tree`) | Changed `candidate_tree` | Changed generated input | Dismissed |
| --- | --- | --- | --- | --- | --- | --- |
| Independent review | Exact `base`, `head`, `candidate_tree`, applicable `generated_inputs`, active state, zero in-scope blocking findings | **Must repeat** (`stale`, `repeated_tree_with_new_head`). No old-head approval counts as current. | **Must repeat** (`stale`) | **Must repeat** (`stale`) | **Must repeat** (`stale`) | **Must repeat** (`dismissed`) |
| Deterministic check (`candidate_tree` scope, `deterministic: true`) | Exact `candidate_tree` + applicable `generated_inputs` | **Remains valid** (`current_valid`, `reused_across_revision_change: true`) | **Remains valid** (`current_valid`, `reused_across_revision_change: true`) | **Must refresh** (`stale`) | **Must refresh** if applicable input changed; otherwise remains valid | N/A |
| Deterministic check (`revision` scope, e.g. DCO or `compose.py`) | Exact `base`, `head`, `candidate_tree` + applicable `generated_inputs` | **Must refresh** (`stale`) | **Must refresh** (`stale`) | **Must refresh** (`stale`) | **Must refresh** if applicable input changed | N/A |
| Deterministic check (`head_tree` scope, `deterministic: true`) | `head_tree == candidate_tree` + applicable `generated_inputs` | **Remains valid** only when `head_tree == candidate_tree` | **Remains valid** only when `head_tree == candidate_tree` | **Must refresh** (`stale`) | **Must refresh** if applicable input changed | N/A |
| Non-deterministic check (`deterministic: false`) | Exact `base`, `head`, `candidate_tree` + applicable `generated_inputs` | **Must refresh** (`stale`) | **Must refresh** (`stale`) | **Must refresh** (`stale`) | **Must refresh** (`stale`) | N/A |

Exact-current non-deterministic passing checks are recorded separately under
`current_non_deterministic_evidence` (`reusable: false`) and never appear under
`reusable_deterministic_evidence` or satisfy `deterministic_status == "current"`
alone. Same-name checks with incompatible `(deterministic, binding_scope)`
definitions cannot supersede one another, and a passing check never masks a
same-name `missing_data` check.

## Missing data vs negative result

Aggregate precedence is consistent across reviews, checks, and generated inputs:
`conflict` / `negative` > `missing_data` > `refresh_required` > `current` (all
independent stale/changed/missing reasons are preserved in the report).

- **`negative`** (`current_negative`): a current, exact-bound review returned
  `changes_requested`, reported in-scope `blocker`/`should-fix` findings (even
  with `verdict: "approved"`), or declared `unresolved_findings > 0`; or a
  current check returned `failed`.
- **`missing_data`**: no usable review or deterministic check exists, an
  artifact omits or abbreviates required OIDs, an incomplete review artifact
  cannot be ruled out alongside an approval, a bound generated input digest is
  missing from independent current observations, either the target or artifact
  omits `access_boundary`, a check returned `inconclusive`/`pending`/`missing`/`unknown`,
  same-name checks disagree or have incompatible definitions or incomplete peers,
  or the Git repository is shallow, partial/promisor, configured with custom
  merge drivers, has ambiguous refs, or has unrelated histories.
- **`refresh_required`**: complete artifacts exist, none are negative or missing
  data, and either no current non-dismissed exact-bound positive review exists
  (only stale, dismissed, or non-approving reviews) or a deterministic check
  must be re-run. Historical stale or dismissed reviews remain visible in
  `refresh_required.stale_or_dismissed_reviews` but do not block
  `overall_status == "current"` once a current exact-bound positive review is
  present (from the same reviewer or another independent reviewer; same-reviewer
  replacement is recorded via `superseded_by`).
- **`conflict`**: `base` and `head` cannot merge cleanly (`candidate_tree` is null
  and `conflicted_paths` lists the conflicting files).

## Access boundaries and read-only guarantees

- **Boundary isolation:** Both an independently supplied target
  `access_boundary` (`--boundary` on the CLI) and a matching artifact
  `access_boundary` are required on reviews, checks, and external dismissal
  records. Mismatched boundaries are classified `boundary_rejected` (a foreign
  dismissal never suppresses a local negative review); missing target or
  artifact/dismissal boundaries are classified `missing_data`.
- **Independent reviewer check:** Independent author observations (`--author` on
  the CLI, or non-empty `authors` in Python; `authors` inside `artifacts.json`
  is rejected) are required before any positive review can count as
  `current_positive`. Omitting `--author` reports
  `reviewer_independence_verified: false` and classifies positive reviews as
  `missing_data` (`missing_author_observations`, CLI exit `2`). Malformed author
  entries raise an error rather than silently disabling independence checks. An
  author's positive or commenting review is classified `boundary_rejected`
  (`non_independent_reviewer`), while a current negative review with blocking
  findings is never suppressed into a passing status. Co-author findings remain
  visible, but their `fixed` entries cannot clear a finding.
- **Contained input hashing:** `hash_generated_inputs()` traverses every
  component of `inputs_root` and each relative path via `dir_fd` with
  `O_NOFOLLOW`, rejects `.git` components anywhere in `inputs_root` or relative
  paths, opens leaf files with `O_NOFOLLOW | O_NONBLOCK` (preventing
  FIFO/named-pipe hangs), validates `S_ISREG` on the opened descriptor, and
  rejects `..`, absolute paths, and files over 16 MiB.
- **Read-only Git inspection:** Object and ref commands execute from a temporary
  directory using `--git-dir` and a temporary `GIT_OBJECT_DIRECTORY` backed by
  `info/alternates`, with disabled user/system config, hooks, fsmonitor, and Git
  network protocols. Repositories configuring custom `merge.*.driver` commands
  are rejected as `missing_data` (`unsupported_merge_driver`). The source
  repository is not modified, and dirty/untracked files are ignored.

## Proposed local schema extension

No shared schema files are modified. To carry exact revision bindings in future
`review/route.py` or `contracts/events` records, attach these local fields:

```json
{
  "access_boundary": "org/repo",
  "base": "<full-commit-oid>",
  "head": "<full-commit-oid>",
  "candidate_tree": "<full-tree-oid>",
  "generated_inputs": {
    "review_packet": "<sha256-hex>",
    "schema_lock": "<sha256-hex>"
  },
  "dismissed": false
}
```

## Limitations

- **Declared inputs only:** Deterministic check reuse relies on the caller
  accurately declaring `deterministic: true`, `binding_scope`, and every external
  generated or toolchain input in `generated_inputs`. Undeclared hidden inputs
  (environment drift, mutable external dependencies, network state) cannot be
  detected.
- **No identity authentication:** Reviewer and author names are compared
  case-insensitively without cryptographic signatures or hosting-provider
  authentication.
- **Trusted local repository:** Git inspection isolates hooks, fsmonitor, and
  user/system config and rejects custom `merge.*.driver` definitions, shallow
  clones, and partial/promisor clones, but it assumes the local Git object store
  and remaining `.git/config` are trusted.
- **Pruned history:** After a force push followed by garbage collection, the old
  head commit is no longer in the local object store. The tool still marks the
  old-head review `stale`, but sets `changed_paths_since_review` to `null` with
  `diff_unavailable_reason: "reviewed_tree_not_in_repo"`.
- **Submodules and Git LFS:** Candidate tree comparison tracks superproject
  gitlink OIDs and LFS pointer blobs, not nested submodule working trees or
  external LFS object contents.
- **Point-in-time ref observations.** `capture_target()` and
  `capture_composition_input()` reread refs sequentially. A changed tip on
  reread causes `moving_refs` in target capture or an error in composition
  capture. These reads are not atomic. A **torn read** can escape detection
  if both passes read the base at `(B0, H0)` and the head at `(B1, H1)`.
  The resulting `(B0, H1)` may never have existed together. The tree describes
  the captured OIDs, and refs can move again after verification. Pin full
  commit OIDs from a consistent observation at enforcement time.
- **No enforcement:** This tool reports verification state only. Enforcing
  approvals, required checks, or branch protection remains the operator's
  responsibility outside this module.
