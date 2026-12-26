# Bind reviews and checks to exact Git revisions

`review/revision_binding/` checks review artifacts and deterministic check results
against the exact Git `base` commit, `head` commit, merged `candidate_tree`, and
declared generated inputs. It marks what changed since each review, separates
deterministic checks that remain valid from reviews that must be repeated, and
keeps missing data distinct from a negative result.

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
   read-only `git merge-tree --write-tree`), and any generated input digests:

   ```sh
   python3 -m review.revision_binding capture \
     --repo . --base main --head feature \
     --boundary org/repo \
     --inputs-root ./build/generated \
     --input review_packet=review_packet.txt:review \
     --input schema_lock=schema_lock.json:all
   ```

   Attach the exact 40-character (SHA-1) or 64-character (SHA-256) object IDs and
   SHA-256 generated input digests to each review and check artifact. For a
   [composition check](../composition/README.md), use `bind_compose_report()` to
   wrap its JSON output as a `revision`-scoped deterministic artifact.

2. **Verify artifacts before reporting to [route.py](../route.py) or an operator.**

   ```sh
   python3 -m review.revision_binding verify \
     --repo . --base main --head feature \
     --artifacts artifacts.json \
     --boundary org/repo \
     --inputs-root ./build/generated \
     --input review_packet=review_packet.txt:review \
     --input schema_lock=schema_lock.json:all \
     --brief
   ```

   Exit codes distinguish verified outcomes from missing data:
   - `0`: `overall_status == "current"` (current bound review and current deterministic checks; ready for operator decision under local policy).
   - `1`: `overall_status` is `refresh_required`, `negative`, or `conflict` (evidence is stale/dismissed, a current check/review is negative, or the merge conflicts).
   - `2`: `overall_status == "missing_data"` or CLI usage error (incomplete binding, missing generated input digest, inconclusive check, shallow/partial repo, or unrelated histories).

3. **Project only verified-current evidence into [route.py](../route.py).**
   `route.py` treats `revision` as an opaque string, so reusing a logical label
   across a repair, rebase, or force push allows an old-head approval to reach
   `operator decision`. `evaluate_for_route()` maps only verified-current evidence
   onto a composite revision token (`base:head:candidate_tree[:inputs=<sha256>]`)
   and omits stale, dismissed, boundary-rejected, and missing-data artifacts so
   `route.py` recommends `review`, `check`, or `fix` instead.

## What stays valid vs what must repeat

| Artifact type | Binding rule | Repeated tree (new `head`, same `candidate_tree`) | Changed `base` or `candidate_tree` | Changed generated input | Dismissed |
| --- | --- | --- | --- | --- | --- |
| Independent review | Exact `base`, `head`, `candidate_tree`, applicable `generated_inputs`, active state | **Must repeat** (`stale`, `repeated_tree_with_new_head`). No old-head approval counts as current. | **Must repeat** (`stale`) | **Must repeat** (`stale`) | **Must repeat** (`dismissed`) |
| Deterministic check (`candidate_tree` scope, `deterministic: true`) | Exact `candidate_tree` + applicable `generated_inputs` | **Remains valid** (`current_valid`, `reused_across_revision_change: true`) | **Must refresh** (`stale`) | **Must refresh** if applicable input changed; otherwise remains valid | N/A |
| Deterministic check (`revision` scope, e.g. DCO or `compose.py`) | Exact `base`, `head`, `candidate_tree` + applicable `generated_inputs` | **Must refresh** (`stale`) | **Must refresh** (`stale`) | **Must refresh** if applicable input changed | N/A |
| Deterministic check (`head_tree` scope) | `head_tree == candidate_tree` + applicable `generated_inputs` | **Remains valid** only when `head_tree == candidate_tree` | **Must refresh** whenever `candidate_tree` diverges | **Must refresh** if applicable input changed | N/A |
| Non-deterministic check (`deterministic: false`) | Exact `base`, `head`, `candidate_tree` + applicable `generated_inputs` | **Must refresh** (`stale`) | **Must refresh** (`stale`) | **Must refresh** (`stale`) | N/A |

## Missing data vs negative result

- **`negative`** (`current_negative`): a current, exact-bound review explicitly
  returned `changes_requested` (or unresolved blocking findings), or a current
  deterministic check explicitly returned `failed`.
- **`missing_data`**: no usable review or check exists, an artifact omits or
  abbreviates required OIDs, a bound generated input digest is missing from the
  current evaluation, a check returned `inconclusive`/`pending`/`missing`/`unknown`,
  two current runs of the same deterministic check disagreed (`passed` vs `failed`),
  or the Git repository is shallow, partial/promisor, unreadable, or has unrelated
  histories.
- **`refresh_required`**: complete artifacts exist, none are negative or missing
  data, and at least one review is `stale`/`dismissed` or a deterministic check
  must be re-run.
- **`conflict`**: `base` and `head` cannot merge cleanly (`candidate_tree` is null
  and `conflicted_paths` lists the conflicting files).

## Access boundaries and read-only guarantees

- **Boundary isolation:** When `access_boundary` is set on the target, every
  review and check artifact must declare the exact matching `access_boundary`.
  Mismatched artifacts are classified `boundary_rejected`; missing boundaries are
  classified `missing_data`.
- **Independent reviewer check:** When `authors` are provided, a review whose
  normalized `reviewer` identity matches an author is classified
  `boundary_rejected` (`non_independent_reviewer`).
- **Contained input hashing:** `hash_generated_inputs()` resolves paths strictly
  inside `inputs_root` and rejects absolute paths, `..`, `.git` components,
  symlinks, non-regular files, and files over 16 MiB.
- **Read-only Git inspection:** `git merge-tree --write-tree` runs with a
  temporary `GIT_OBJECT_DIRECTORY` backed by `info/alternates` pointing to the
  source object store, minimal environment variables, disabled hooks/fsmonitor,
  and disabled Git network protocols. The source repository is never modified,
  and dirty/untracked files are ignored.

## Proposed local schema extension

No shared schema files are modified. To carry exact revision bindings in future
`review/route.py` or `contracts/events` records, add:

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
- **Trusted local repository:** Git inspection isolates hooks and user/system
  config, but it assumes the local repository's object store and `.git/config`
  are trusted. Shallow and partial/promisor clones are rejected as `missing_data`.
- **Pruned history:** After a force push followed by garbage collection, the old
  head commit is no longer in the local object store. The tool still marks the
  old-head review `stale`, but sets `changed_paths_since_review` to `null` with
  `diff_unavailable_reason: "reviewed_tree_not_in_repo"`.
- **Submodules and Git LFS:** Candidate tree comparison tracks superproject
  gitlink OIDs and LFS pointer blobs, not nested submodule working trees or
  external LFS object contents.
- **Composition checks:** `bind_compose_report()` pins `base` and `head` from a
  `review/composition/compose.py` report as a `revision`-scoped check. When the
  composition includes sibling branches, rerun if any sibling tip or merge order
  changes as documented in [composition](../composition/README.md).
- **No enforcement:** This tool reports verification state only. Enforcing
  approvals, required checks, or branch protection remains the operator's
  responsibility outside this module.
