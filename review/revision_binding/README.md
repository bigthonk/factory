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
   with an explicit `deterministic=True|False` declaration and pass live branch
   tips via `capture_composition_input()` during verification so sibling branch
   movement or merge-order changes invalidate the composition result.

2. **Verify historical artifacts against independent live observations.**
   The artifacts file holds only historical records (`reviews`,
   `deterministic_evidence`, `dismissals`, `authors`). Current `--boundary` and
   current `--input` observations must be supplied independently on the command
   line so an artifact file cannot validate itself:

   ```sh
   python3 -m review.revision_binding verify \
     --repo . --base refs/heads/main --head refs/heads/feature \
     --artifacts artifacts.json \
     --boundary org/repo \
     --inputs-root ./build/generated \
     --input review_packet=review_packet.txt:review \
     --input schema_lock=schema_lock.json:all \
     --brief
   ```

   Example synthetic `artifacts.json`:

   ```json
   {
     "authors": ["worker-a"],
     "reviews": [
       {
         "id": "rev-1",
         "reviewer": "reviewer-a",
         "verdict": "approved",
         "access_boundary": "org/repo",
         "base": "1111111111111111111111111111111111111111",
         "head": "2222222222222222222222222222222222222222",
         "candidate_tree": "3333333333333333333333333333333333333333",
         "generated_inputs": {
           "review_packet": "aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa",
           "schema_lock": "bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb"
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
         "base": "1111111111111111111111111111111111111111",
         "head": "2222222222222222222222222222222222222222",
         "candidate_tree": "3333333333333333333333333333333333333333",
         "generated_inputs": {
           "schema_lock": "bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb"
         }
       }
     ],
     "dismissals": []
   }
   ```

   Exit codes distinguish verified outcomes from missing data:
   - `0`: `overall_status == "current"` (current bound review and current deterministic checks; ready for operator decision under local policy).
   - `1`: `overall_status` is `refresh_required`, `negative`, or `conflict` (evidence is stale/dismissed, a current check/review is negative, or the merge conflicts).
   - `2`: `overall_status == "missing_data"` or CLI usage error (incomplete binding, missing generated input digest, ambiguous ref, inconclusive check, shallow/partial repo, custom merge driver, or unrelated histories).

3. **Project verified current evidence onto existing [route.py](../route.py) history.**
   `route.py` treats `revision` as an opaque string, so reusing a logical label
   across a repair, rebase, or force push allows an old-head approval to reach
   `operator decision`. `evaluate_for_route(..., prior_events=...)` preserves the
   issue's existing `route.py` event stream (retaining unresolved findings,
   review rounds, and adjudication limits), appends a `revised` event keyed by
   `base:head:candidate_tree[:inputs=<sha256>]`, and emits only verified-current
   review and check events so `route.py` recommends `review`, `check`, `fix`, or
   `adjudicate` appropriately.

## What stays valid vs what must repeat

| Artifact type | Binding rule | Repeated tree (new `head`, same `candidate_tree`) | Changed `base` only (same `candidate_tree`) | Changed `candidate_tree` | Changed generated input | Dismissed |
| --- | --- | --- | --- | --- | --- | --- |
| Independent review | Exact `base`, `head`, `candidate_tree`, applicable `generated_inputs`, active state | **Must repeat** (`stale`, `repeated_tree_with_new_head`). No old-head approval counts as current. | **Must repeat** (`stale`) | **Must repeat** (`stale`) | **Must repeat** (`stale`) | **Must repeat** (`dismissed`) |
| Deterministic check (`candidate_tree` scope, `deterministic: true`) | Exact `candidate_tree` + applicable `generated_inputs` | **Remains valid** (`current_valid`, `reused_across_revision_change: true`) | **Remains valid** (`current_valid`, `reused_across_revision_change: true`) | **Must refresh** (`stale`) | **Must refresh** if applicable input changed; otherwise remains valid | N/A |
| Deterministic check (`revision` scope, e.g. DCO or `compose.py`) | Exact `base`, `head`, `candidate_tree` + applicable `generated_inputs` | **Must refresh** (`stale`) | **Must refresh** (`stale`) | **Must refresh** (`stale`) | **Must refresh** if applicable input changed | N/A |
| Deterministic check (`head_tree` scope, `deterministic: true`) | `head_tree == candidate_tree` + applicable `generated_inputs` | **Remains valid** only when `head_tree == candidate_tree` | **Remains valid** only when `head_tree == candidate_tree` | **Must refresh** (`stale`) | **Must refresh** if applicable input changed | N/A |
| Non-deterministic check (`deterministic: false`) | Exact `base`, `head`, `candidate_tree` + applicable `generated_inputs` | **Must refresh** (`stale`) | **Must refresh** (`stale`) | **Must refresh** (`stale`) | **Must refresh** (`stale`) | N/A |

Exact-current non-deterministic passing checks are recorded separately under
`current_non_deterministic_evidence` (`reusable: false`) and never appear under
`reusable_deterministic_evidence` or satisfy `deterministic_status == "current"`
alone. Same-name checks with incompatible `(deterministic, binding_scope)`
definitions cannot supersede one another and fail closed as `missing_data`.

## Missing data vs negative result

- **`negative`** (`current_negative`): a current, exact-bound review explicitly
  returned `changes_requested` (or unresolved blocking findings), or a current
  check explicitly returned `failed`.
- **`missing_data`**: no usable review or deterministic check exists, an
  artifact omits or abbreviates required OIDs, an incomplete review artifact
  cannot be ruled out alongside an approval, a bound generated input digest is
  missing from independent current observations, an artifact declares an access
  boundary while no target boundary was supplied, a check returned
  `inconclusive`/`pending`/`missing`/`unknown`, same-name checks disagree or
  change definition, or the Git repository is shallow, partial/promisor,
  configured with custom merge drivers, has ambiguous refs, or has unrelated
  histories.
- **`refresh_required`**: complete artifacts exist, none are negative or missing
  data, and at least one review is `stale`/`dismissed` or a check must be re-run.
- **`conflict`**: `base` and `head` cannot merge cleanly (`candidate_tree` is null
  and `conflicted_paths` lists the conflicting files).

## Access boundaries and read-only guarantees

- **Boundary isolation:** Boundary-bearing artifacts require an independently
  supplied target `access_boundary` (`--boundary` on the CLI). Mismatched
  boundaries are classified `boundary_rejected`; missing artifact or target
  boundaries are classified `missing_data`.
- **Independent reviewer check:** When `authors` are provided, a review whose
  normalized `reviewer` identity matches an author is classified
  `boundary_rejected` (`non_independent_reviewer`).
- **Contained input hashing:** `hash_generated_inputs()` rejects symlinks on
  `inputs_root` and its ancestors, opens `inputs_root` and every relative
  component with `O_NOFOLLOW` descriptor traversal, validates `S_ISREG` on the
  opened descriptor, and rejects absolute paths, `..`, `.git` components, and
  files over 16 MiB.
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
- **No enforcement:** This tool reports verification state only. Enforcing
  approvals, required checks, or branch protection remains the operator's
  responsibility outside this module.
