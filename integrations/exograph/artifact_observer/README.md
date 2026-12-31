# Observe an accepted Git artifact

Use this during step 5 of the [outcomes workflow](../outcomes/README.md#collect-an-authorized-snapshot).
An independent checker can test one approved top-level JSON field for one
attributed edit. The observer reads local Git objects without a checkout.
It writes a new private input for the existing outcomes command.

## Offline verification

Run from the repository root on a POSIX system with Python 3.9+ and Git
2.29+ on the system default path. The tests use temporary homes and
synthetic repositories, including packed objects and SHA-256.

```sh
(set -e
export HOME="$(mktemp -d)" PYTHONNOUSERSITE=1
trap 'rmdir "$HOME"' EXIT
python3 -m unittest discover -s examples/replay
python3 -m unittest discover -s integrations/exograph/outcomes
python3 -m unittest discover -s integrations/exograph/artifact_observer
)
```

The end-to-end test keeps the checkout on the worker's large pool setting.
It passes three observations through the outcomes CLI. An accepted commit
keeping that setting yields retained, review changing it yields reverted,
and a missing field leaves both unknown.

## Authorize one observation

The caller must authenticate the frozen inventory, the landing and acceptance,
the independent checker, and the mapping from repository label to local root.
Check current access and revocation for this project, repository, vault,
issue, evidence, commit and field before collection and again before use.
Keep all inputs and outputs in a private directory outside the checkout.
Only a trusted caller may select the root and rule. Never take either from
a worker, the repository contents or issue text. A rule permits a one-bit
comparison and repeated queries can disclose a value.

Prepare the [outcomes snapshot](../outcomes/sample.json) through step 4
with a single attributed action on the chosen attempt. Leave its `check`
absent or null. Record the full lowercase accepted merge or squash commit
ID in both `landing.revision` and `acceptance.revision`. Bind the same ID
in a separate, trusted rule. For example, replace the revision placeholder
below with that ID and use the actual observation minute and opaque checker
label. The checker must independently attest to the specified comparison.

```json
{
  "project": "p0", "repository": "sample/pools", "vault": "demo", "issue": "1",
  "attempt": "a", "change": "pull-11", "evidence": "limit-r2",
  "artifact": "pool-choice", "expected": "large", "revision": "<accepted-commit-id>",
  "by": "checker", "independent": true, "minute": 8,
  "path": "config/pool.json", "field": "pool", "op": "equals", "value": "large"
}
```

With `REPO` set to the approved standalone checkout and `PRIVATE` to the
private directory, run from the Factory root.

```sh
python3 -m integrations.exograph.artifact_observer --repo "$REPO" \
  --rule "$PRIVATE/rule.json" --input "$PRIVATE/frozen.json" \
  --output "$PRIVATE/checked.json" &&
python3 -m integrations.exograph.outcomes --project p0 --input "$PRIVATE/checked.json"
```

The observer checks eligibility with the existing outcomes assessment
before opening Git objects. This includes the exact artifact, attempt,
evidence, action, direct landing, acceptance, independence and time bounds.
It refuses stale checks. Standard output contains only a status. The new
file (exclusive creation, mode 0600 subject to umask) preserves the private
inventory and adds the check. No path, comparison target, Git diagnostic or
raw field is copied from the rule or blob into the observation.

| Status | Private `check.observed` | Outcomes |
| --- | --- | --- |
| `match` | The action's normalized `expected` label | retained |
| `mismatch` | `different` (or `mismatch` if the label was `different`) | reverted |
| `unknown` | Omitted | both null |

A match means the approved predicate held. A negative requires a valid
same-type field for which it failed. Missing files or fields, invalid JSON,
unsupported types, links, unavailable or corrupt objects, oversized artifacts
and Git failures (including a missing executable) yield unknown. Exit 2
with a generic diagnostic indicates
a rejected invocation, invalid scope or input, or a file error. Discard any
incomplete output. Never treat a failed check as proof of removal.

## Boundaries

- The rule (8 KiB) and snapshot (1 MiB) are regular UTF-8 JSON files.
  Duplicate keys and nonfinite numbers are rejected. Paths contain one to
  eight literal components. Each component and the field name must match
  `[A-Za-z0-9_][A-Za-z0-9_.-]{0,63}`. Dots in a field name are literal.
- `equals` accepts booleans, signed 64-bit integers and strings of at most
  256 UTF-8 bytes. `at_least` accepts only signed 64-bit integers. No type
  coercion, nested queries, expressions, filters or commands are supported.
- Use a stable, trusted local object store with an ordinary `.git/objects`
  directory. Use physical paths for all CLI arguments, including parent
  directories. Linked worktrees, alternate stores and symlinks are
  unsupported. Temporary bare Git metadata isolates reads from repository
  configuration, replacement refs and remotes. Only full SHA-1 or SHA-256
  IDs, canonical tree mode `40000` and regular file modes qualify.
  Object type, size and digest
  are checked. Commits and blobs are limited to 64 KiB each, trees to
  1 MiB each, and each Git invocation to five seconds. These limits assume
  a trustworthy Git installation and storage, without concurrent mutation.
- The caller owns authorization and attribution. This comparison cannot
  establish causality, semantic equivalence, later reverts or correctness
  of the predicate. No live systems or access providers are involved.
