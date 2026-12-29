# Did the accepted change reach this client?

Compare one accepted revision with several tags for one platform and one
installed behavior check. A user can still be running an older build even
when the change is on the default branch. Each row answers three separate
questions. Read `withdrawn` alongside them before relying on a build.
For a feature that needs several changes together, use the
[capability report](#verify-a-capability-across-releases).
For an interrupted worker write, see [append recovery](#verify-append-recovery).
For required jobs on a retained executable, see
[candidate checks](#reconcile-a-release-candidate).
Before replacing an installation, see
[which workflows need another build](#decide-which-workflows-need-another-build).

## Reproduce the example

From the Factory root on POSIX with Python 3.9+ and Git 2.29+ on the system
default path, run

```sh
(
  set -eu
  export HOME="$(mktemp -d)" PYTHONDONTWRITEBYTECODE=1 PYTHONNOUSERSITE=1
  trap 'rmdir "$HOME"' EXIT
  python3 -m unittest discover -s examples/replay
  python3 -m unittest discover -s metrics/release_coverage -v
  python3 -m metrics.release_coverage.demo
  python3 -m metrics.release_coverage.capability_demo
  python3 -m metrics.release_coverage.recovery_demo
  python3 -m metrics.release_coverage.candidate_demo
  python3 -m metrics.release_coverage.upgrade_demo
)
```

The [demo](demo.py) creates a temporary Git repository, binds the
[synthetic acceptance r03](../verified/fixtures/log.jsonl) to a feature
commit and simulates three release exports and one failed probe.

| Tag | Included in tag | Artifact verified | Installed working |
| --- | --- | --- | --- |
| v1 | false, predates the feature | true | unknown, receipt is for v2 |
| v2 | true, feature is an ancestor | true | false, the installed check failed |
| v1.1 | unknown, cherry-pick lacks equivalence evidence | true | unknown, receipt is for v2 |

All three assets are marked available. Tests also cover withdrawn builds,
mismatched platforms, an older installation, missing data, moved tags and
an attested backport. Nothing downloads an asset, installs a package,
executes a probe or publishes a release.

## Use after acceptance

1. Start with a standing acceptance in the [verified workflow](../verified/README.md).
   Independently confirm its evidence, landing and current status. Copy the
   exact `accepted` log row into a trusted query. Bind the full lowercase
   merge or squash commit from the local landing record. Never infer it from
   a pull head, current branch or passing checks. For a multi-pull
   acceptance, repeat per approved revision. This report validates the log
   row and trusts the caller's binding and decision.
2. Select the approved repository root, project, tags, exact platform
   (including architecture) and behavior check. Export only those releases
   from an existing authorized snapshot. Include the release's peeled
   commit ID and the platform build's own source ID. Supply the published
   SHA-256 and, when available, the digest independently observed during
   artifact verification. Leave missing verification out.
3. Optionally supply one receipt from a prior check of the installed
   client. Record the tag and package digest actually installed, even for
   an older version. A v1 receipt with only v2 requested leaves the v2
   client result unknown (`different_tag`). It never adds v1 to the Git
   reads or output. To see a v1 row as well, authorize and include v1 in
   the query and export its release. Bind the check to the acceptance and the behavior
   tested. A version string, server status or successful installation
   alone provides no behavior result. Repeat for each client or observation.

These JSON files are local proposals. Replace angle-bracket placeholders
with full lowercase hexadecimal IDs (40 or 64 digits for Git, 64 for SHA-256).
The query contains the existing log row unchanged.

```json
{
  "project":"sample", "platform":"linux-arm64", "probe":"feature-check",
  "tags":["v2"], "revision":"<accepted-commit>",
  "acceptance":{
    "id":"r03","repository":"example/widgets","kind":"accepted",
    "at":"2026-01-03T04:00:00Z","recorded_at":"2026-01-03T04:00:00Z",
    "issue":1,"pulls":[11],"evidence":"acceptance/widgets-1"
  }
}
```

The releases file is an array with at most one entry per requested tag and
one asset per platform. Use `[]` if the export has no release observations.

```json
[{
  "project":"sample","repository":"example/widgets","tag":"v2","revision":"<tag-commit>",
  "assets":[{"platform":"linux-arm64","revision":"<build-commit>","withdrawn":false,
             "sha256":"<published-digest>","observed_sha256":"<measured-digest>"}]
}]
```

For a claimed backport, add a release field
`"backport":{"source":"<accepted-commit>","target":"<picked-commit>","evidence":"comparison-7"}`.
Omit `evidence` or use null when nobody has established equivalence.
The label refers to an independently approved comparison of that pair.

The receipt's `revision` identifies the accepted change being tested.
Its `sha256` identifies the installed package. Use null for an unknown
`passed` result, or omit the entire `--receipt` option when unobserved.

```json
{
  "project":"sample","repository":"example/widgets","issue":1,
  "acceptance_id":"r03","revision":"<accepted-commit>","probe":"feature-check",
  "tag":"v2","platform":"linux-arm64","sha256":"<installed-digest>","passed":false
}
```

With `REPO` set to the approved standalone checkout and `PRIVATE` to a
private directory outside it, run from the Factory root

```sh
python3 -m metrics.release_coverage --repo "$REPO" \
  --query "$PRIVATE/query.json" --releases "$PRIVATE/releases.json" \
  --receipt "$PRIVATE/receipt.json"
```

## Verify a capability across releases

The [capability demo](capability_demo.py) models an observer and the worker
that acts on its evidence. Both are required. An optional summary has no
probe receipt. The synthetic releases show why a single check can mislead.

| Tag | Observation | Worker action | Shared build | Capability |
| --- | --- | --- | --- | --- |
| v1.1 | Attested backport, passes | Absent, fails | Verified | false |
| v2 | Ancestor, passes | Absent, fails | Verified | false |
| v3 | Ancestor, passes | Ancestor, passes | Digest mismatch | false |
| v4 | Ancestor, passes | Ancestor, passes | Verified | true |

Prepare one trusted query per acceptance and behavior as above. Move
`project`, `platform` and `tags` to the top of one capability file. Give
the tags in your approved release order, earliest first. For example,
replace the placeholder strings for acceptances below with the **objects**
from the verified log and the revision placeholders with their bound IDs.

```json
{
  "capability":"act-on-evidence", "project":"sample", "platform":"linux-arm64",
  "tags":["v1.1","v2","v3","v4"],
  "rows":[
    {"name":"observer","required":true,"probe":"observe",
     "acceptance":"<r03 object>","revision":"<observer-commit>"},
    {"name":"worker","required":true,"probe":"act",
     "acceptance":"<r07 object>","revision":"<worker-commit>"},
    {"name":"summary","required":false,"probe":"summarize",
     "acceptance":"<r09 object>","revision":"<summary-commit>"}
  ]
}
```

Use 1–32 rows from one repository with at least one required row. Use
distinct row names and distinct combinations of acceptance ID, revision
and probe. Reuse an ID only with the identical acceptance object. Capability
and row names follow the label rules below. Only use approved labels safe
to include in output, including the platform.

Use one shared releases file in the format above. For multiple picks on
one tag, replace `backport` with `backports`, an array of the same claim
objects, at most one per queried source revision. Put unchanged client
receipts into a separate array, at most one per row and requested tag.
Omit `--receipts` for no observations. Limit the array to requested tags.
The report never collects receipts or runs a workflow. Use a separate
report per client context and platform. The caller must check that the
receipts describe the intended context, since they carry no client ID.

```sh
python3 -m metrics.release_coverage --repo "$REPO" \
  --capability "$PRIVATE/capability.json" --releases "$PRIVATE/releases.json" \
  --receipts "$PRIVATE/receipts.json"
```

Each release retains [tag, artifact and client findings](#read-the-evidence)
for every row. A row needs all three plus an available build to verify.
A release needs all required rows on that tag and platform with the same
published package digest.
A negative required result or withdrawal gives false. Otherwise a missing
required result gives null. Optional findings never affect the verdict.
`first_verified` is the first true tag in query order, or null. Earlier
unknowns stay unknown. The report cannot establish the earliest historical
version outside this evidence or infer support in later releases.

For each tag, `failed` lists negative required checks and `missing` lists
only outstanding required evidence. A shared artifact or moved tag counts
once, ancestry once per revision and a missing probe once per row.
If the asset is unknown and a probe result is already supplied, resolve
the asset first and rerun to check the binding. A mismatched digest or
platform on a receipt leaves that row needing a matching observation.
`least_missing_tag` picks the first tag with the fewest missing items
among those without failures, or null if all have failures. This counts
distinct evidence items, without estimating the work to collect them.

## Verify append recovery

The [offline replay](recovery_demo.py) models the two 0.2.0 clients from
[#336](https://github.com/bigthonk/factory/pull/336). All tags, digests,
preflight results and release metadata are synthetic. The tags deliberately
contain the same accepted revision to isolate the installed checks.

| Tag | Installed observations | Verified |
| --- | --- | --- |
| limited | `call` help passes, `reconcile-append` explicitly unsupported, no trials | false |
| complete | Both commands and all three trials pass | true |
| substituted | Passing trials belong to a different executable digest | null |

Use the [adapter](recovery.py) with the single-change query above. Set
`probe` to `reconcile-append`. Use the exact case-sensitive preflight
`system-machine` as the platform (for example `Linux-aarch64`, with only
letters, digits and underscores in each part). Replace the earlier
`linux-arm64` example in both the query and the release asset. A different
spelling gives `platform_mismatch`. Use release assets for the executable
bytes. An archive digest cannot identify the executable.

Keep one approved [preflight report](../../integrations/exograph/preflight/README.md)
and the [cross-check](../../integrations/exograph/reconciliation/README.md#cross-check-an-interrupted-local-append)
`run` rows obtained on that same checked copy together. Supply one
observation per installed tag. Omit unobserved tags from the mapping.
With the approved inputs in memory, run

```python
from metrics.release_coverage import recovery

observations = {tag: recovery.Observation(preflight_report, tuple(trial_rows))}
result = recovery.report(repo, query, releases, observations)
spec, receipts = recovery.evidence(query, observations)
```

`report` passes the generated spec and receipts to the unchanged capability
checker. You can also save those two values privately as the JSON inputs
to `--capability` and `--receipts` above. Keep the originals for audit.
The caller verifies the binding to the tag, project, accepted revision and
client context. Never combine trials from separate copies or infer support
from version, status, a successful read or another platform.

To collect a fresh observation **only for an authorized disposable trial**,
use `recovery.observe(assigned_path, approved=build)` in place of the
`Observation(...)` above. Supply an absolute `Path` and an independently
approved preflight `Build(sha256, system, machine)`. This opt-in helper
checks both commands and gives only the private executable copy to
`cross_check.run`. Each case uses a new temporary home and the existing
synthetic team, access checks and deadlines. Re-enter for every assignment.
Replacement requires a fresh digest check. The replay and report never
launch an installed client.

Both help probes and all three cases below are required, in order.
Each trial must have one rebuilt citation and distinct write per physical
row, including the seed.

| Case | Worker | CLI | Decision | Sends after seed | Rows | Distinct line IDs |
| --- | --- | --- | --- | ---: | ---: | ---: |
| lost_reply | already_recorded | matched | already_recorded | 1 | 2 | 2 |
| prior_identical | hold | matched | hold | 1 | 2 | 1 |
| dropped | retry_original | unchanged | retry_original | 0 | 1 | 1 |

The duplicate is unmarked. Holding on ambiguity is required even with a
CLI match. A complete contradictory outcome fails that case. Omit an
aborted trial and all later rows. A fabricated full row with an unavailable
worker is invalid input. Explicit command rejection fails its help row.
The preflight recognizer accepts
only its documented help formats. An inconclusive probe or the short
zero-send `cli=unavailable` hold leaves evidence missing. Collection stops
on that hold or an exception. The current runner raises on unexpected
decisions as well as access failures, so an abort without a complete row
stays unknown. Inspect `failed` and `missing` for the exact requirements.

Use trusted local binaries and private temporary storage under the preflight
assumptions. Check authority before collection and again before use. Keep
reports private. Nothing installs a client, verifies hosted connectivity,
authorizes a retry or tests concurrent writers or real network loss.

## Reconcile a release candidate

Run `python3 -m metrics.release_coverage.candidate_demo` from the root in the
temporary home above. The [synthetic replay](candidate_demo.py) uses the
rapid-merge checkpoint, job inventories and two builds labeled 1.0. It
simulates launch evidence. The [tests](test_candidate.py) also exercise
pinned synthetic probes on Linux with procfs and executable sealed memory.

| Evidence for search | linux-x86_64 | linux-arm64 |
| --- | --- | --- |
| Job 15 passed on bravo, candidate is alpha | wrong_artifact (digest) | wrong_artifact (platform) |
| Job 15 passed on alpha | verified | wrong_artifact (platform) |
| Remove rerun 15, keep green successor 14 | missing_check (cancelled job 13) | missing_check (cancelled job 13) |

### Use at handoff

1. Independently select one retained manifest in the releases format above.
   Use executable SHA-256 digests throughout. Keep the approved manifest
   immutable and bind the build revision to the selected default-branch
   landing (40 lowercase hex digits). Supply `[]` if the manifest is missing.
   Provide the same authorized checkpoint, selection and workflow list as
   for the [cancellation report](../check_pressure/cancelled.py). Bind all
   requirements before seeing outcomes. Include the exact post-landing
   validation. Keep one repository, project and access boundary per call.
2. Prepare a trusted local spec like the one below. Declare 1–32 distinct
   capability/platform pairs. Each references one selection issue and pull
   and one expected [probe output](../../examples/verified_binary/README.md).
   Every required job for that issue must exercise this case on this target.
   Use separate selections for different requirement sets. Use the same
   exact lowercase `os-architecture` for manifest platform and artifact target.
   The existing probe receipt supplies the OS (currently only `linux`).
3. For each physical job, use `candidate.run_id` below when preparing the
   test owner's independent `TestPlan` for the existing pinned runner.
   Bind the trusted workflow ID, run ID, attempt number and job ID. Retain
   the entire frozen attempt from `observe`, including plan and launch.
   Omit unavailable attempts. Never relabel a prior observation. Only one
   attempt per generated ID is allowed. Pass these objects to the
   [report](candidate.py) in memory after the jobs finish.

```python
from examples.verified_binary import TestPlan
from metrics.release_coverage import candidate

spec = dict(project="sample", repository="example/site", tag="v1.0", revision="b"*40,
            claims=[dict(issue=3, pull=32, capability="search",
                         platform="linux-x86_64", output="found")])
claim = spec["claims"][0]
key = candidate.run_id(spec, claim, 7, 102, 2, 15)
plan = TestPlan(key, independently_expected_artifact, claim["output"])

# At review, with the retained inputs from that workflow
rows = candidate.report(spec, releases, checkpoint, selection, workflows,
                        attempts, access="public-synthetic")
```

**Equivalence rule.** A separately produced executable qualifies only with
the same full source revision, exact target and byte-for-byte identity
under SHA-256. Require both the independently measured `observed_sha256`
of the selected executable and the pinned launch digest to equal the
manifest digest. A matching tag, version or source alone gives no credit.
There is no exception for backports, descendants or different bytes.

Read each row's `reasons` and its `checks` in required order. The summary
uses the first applicable status below. A green job still needs an exact
receipt. The receipt must fall between landing and job completion.

| Status | Interpretation |
| --- | --- |
| wrong_artifact | Contradictory build, target, digest, revision or launch claim |
| failed | Withdrawal, required job failure or matching failed probe, identified separately |
| unresolved_provenance | Missing manifest, measurement, validation, landing or usable attempt |
| missing_check | Unknown policy or outstanding job, including cancellation and inventory gaps |
| verified | Available matching asset, validated landing and all required jobs and probes passed |

Job failure describes CI only. Only `probe_failed` establishes a negative
probe on the manifest build. Inspect `required_index` (zero-based),
`evidence` and `gaps` alongside the cancellation report. Job IDs and
attempt numbers describe the latest observation. An earlier failure can
remain outstanding through a cancellation. Duplicate attempts, conflicting
scope and denied access stop the report.

Use authorized public synthetic evidence only. Recheck access and revocation
before use. Keep inputs, temporary storage and results within the original
boundary. The access label grants no rights. The caller authenticates
producers, retained inputs, job bindings, clock accuracy, independence of
measurements and inventory completeness. A deterministic run ID cannot
prove who ran the test or prevent a consistently rewritten attempt. The
join regenerates receipts in temporary storage. It never launches a probe,
rebuilds or publishes a release, checks installed clients or authorizes
acceptance. These bindings are local to this report.

## Decide which workflows need another build

Run `python3 -m metrics.release_coverage.upgrade_demo` from the root in the
temporary home above. The [synthetic replay](upgrade_demo.py) passes three
retained manifests through the unchanged candidate report. All three carry
the tag v0.2.0 and the same source revision. Only the executable digests
tell them apart. `release` fails the batch-recovery probe. `rebuild` passes
both probes on independently measured bytes. `source` also passes both, but
nobody measured its bytes, so its rows stay `unresolved_provenance`.

| Installation | Selected | Running | Platform | read-brief | restore-batch |
| --- | --- | --- | --- | --- | --- |
| same_version | release | release | linux-x86_64 | verified_usable | needs_different_build, `rebuild` verified |
| stale_image | rebuild | release | linux-x86_64 | verified_usable | needs_reconnect |
| missing_target | release | release | linux-arm64 | verified_usable | insufficient_evidence (`attempt_missing`) |
| missing_target | Linux bytes of rebuild | same | darwin-arm64 | insufficient_evidence (`candidate_missing`) | insufficient_evidence (`candidate_missing`) |
| complete | rebuild | rebuild | linux-x86_64 | verified_usable | verified_usable |

`read-brief` requires `lookup`. `restore-batch` requires `lookup` and
`batch-recovery`. Only one workflow on one platform calls for another
build. `source` is never offered. The [tests](test_upgrade.py) also cover
missing receipts, an unreconciled running image, a withdrawn build, a
failed CI job, a macOS claim, rows paired with the wrong manifest and an
alternative that would cost another workflow its verification.

### Use after the candidate report

1. Run the [candidate report](#use-at-handoff) once for each retained
   manifest. Keep its `spec`, `releases` and returned rows together and
   unchanged. Give each an approved `label` that is safe to print. A tag or
   version can repeat across manifests. A label or a platform digest cannot.
2. List only the workflows the operator asked about. Bind each name to its
   exact platforms and required capability labels before reading results.
   Use the manifest's lowercase `os-architecture` spelling. Nothing is
   reported for a workflow or platform outside the request.
3. Supply at most one `selected` and one `running` receipt per platform for
   one client context. `selected` is the SHA-256 of the executable the
   launcher currently selects, for example the build in its retained
   [preflight report](../../integrations/exograph/preflight/README.md).
   `running` is the image the attached reader started from, taken from
   trusted launch provenance as in the [reader
   snapshot](../../integrations/exograph/runtime_status/README.md#is-the-worker-still-attached-to-an-old-image).
   Rehashing a replaced file cannot identify a running image. Those records
   spell the system and architecture separately, so the caller binds each
   to the manifest target. Omit a receipt nobody observed.

```python
from metrics.release_coverage import candidate, upgrade

rows = candidate.report(spec, releases, checkpoint, selection, workflows,
                        attempts, access="public-synthetic")
retained = [dict(label="release", spec=spec, releases=releases, rows=rows)]
request = dict(project="sample", repository="example/site", workflows=[
    dict(name="restore-batch", platforms=["linux-x86_64"],
         requires=["lookup", "batch-recovery"])])
held = [dict(project="sample", repository="example/site", role=role,
             platform="linux-x86_64", sha256=digest)
        for role, digest in (("selected", selected_sha256), ("running", running_sha256))]
answers = upgrade.report(request, retained, held, access="public-synthetic")
```

The [report](upgrade.py) returns one row per requested workflow and
platform, in request order. A receipt matches a manifest only on the exact
platform and published digest. Each required capability then reads that
manifest's row for the same platform and takes one of three states.

| State | Candidate row |
| --- | --- |
| verified | `verified` with at least one required job |
| negative | Any status with reason `probe_failed` or `withdrawn` |
| unknown | Everything else, including a missing receipt, manifest or claim |

A failed required job (`required_failure`) describes CI and stays unknown.
So does evidence for other bytes or another target (`wrong_artifact`). A
withdrawn executable is negative for every capability on its platform,
including one its manifest never claimed. A build is negative if any
required capability is, otherwise unknown if any is, otherwise verified.
The first applicable status wins.

| Status | Condition | Reasons |
| --- | --- | --- |
| needs_different_build | The selected build is negative | selected_build_negative |
| insufficient_evidence | The selected build is unknown | selected_receipt_missing, selected_build_unverified |
| verified_usable | Selected and running builds are both verified | running_selected_build, running_other_verified_build |
| needs_reconnect | The selected build is verified and the running image is negative | running_image_negative |
| insufficient_evidence | The selected build is verified and the running image is unknown | running_receipt_missing, running_image_unverified |

A different running digest shows another image. It says nothing about what
that image supports, so an image no retained manifest explains leaves the
row unknown. A running image on another verified build stays
`verified_usable`. A stale image therefore needs a reconnect only for the
workflows it is known to fail. On such a row `regresses` names each other
requested workflow that the running image verifies and the selected build
would leave negative or unknown. That workflow also has its own row.

`deciding` cites the evidence behind the status. Each citation gives the
role, manifest label, capability, state, candidate status and reasons, and
the required index, job, attempt, result and inventory gaps of every
check. `selected` and `running` give each role's label, combined state
and a citation for every required capability under `capabilities`,
whatever the status turned on. A known failure of the running image
therefore stays visible when the selection is unknown. A missing receipt
(`receipt_missing`) or one no retained manifest explains
(`candidate_missing`) gives every required capability its own unknown
citation with that reason, no label and no checks. A
`needs_different_build` row whose `running` state is verified is still
served by the attached image until it reconnects.

`missing_checks` lists the outstanding reasons and open checks of every
unverified capability for either role, whether or not they decided the
status. It omits `probe_failed` and `withdrawn`, so a negative capability
appears there only for what is still missing beside the negative result.

`alternatives` is filled only for `needs_different_build`. It lists, in
input order, each retained manifest whose rows are verified for every
required capability on this exact platform. Its own `regresses` names
each other requested workflow that is verified on the selected or running
build (`verified_on`) and would be negative or unknown on that
alternative. On such a row an empty `alternatives` list means no retained
build is verified. It is never a suggestion to build from source, borrow
another platform's build or accept unmeasured bytes.

Use authorized public synthetic evidence only and recheck access before
use. Keep one project, repository and client context per call. Mismatched
scope, duplicate receipts or labels, a digest under two labels on one
platform and a receipt for an unrequested platform stop the report with
`ValueError`. So do rows that break these rules of the candidate summary.

- The manifest reasons (revision, measurement, asset and withdrawal) match
  the paired manifest in both directions, in the candidate's order. At
  most one landing reason follows, then the reason of each open check.
- The status follows from those reasons by the candidate's priority.
- Only `probe_passed` verifies a check. A probe result needs an identified
  job without gaps and one of the probe's own reasons with its status. It
  is `build_unknown` exactly when the manifest has no build for that
  platform.
- A job's own evidence cannot reuse a manifest, landing or probe reason.
  That holds for a failed job (`required_failure`) as for an open one.
- Claims of one issue and pull share one landing reason and one job list,
  including each job's own verdict.

Output holds the caller's labels, job numbers, this report's tokens and
candidate reasons and gaps of short lowercase words. Digests, revisions,
tags and the repository are never copied from the inputs. The report
cannot tell whether a label or a workflow, capability or platform name
discloses one, so approve those before use.

The report reads retained results in memory. It never launches, installs,
reconnects or restarts anything and it prescribes no procedure for doing
so. The caller authenticates the receipts, their attachment to the client
and the pairing of rows with their manifest. The row checks reject a
pairing that contradicts the manifest. They cannot detect consistent rows
taken from another run, altered job results or a rewritten manifest. The
current probe receipt supplies only `linux`, so no macOS claim can verify
today. No input carries a version, and a shared tag earns no credit. The
caller keeps capability labels consistent between the request and each
manifest. The demo simulates launch evidence and runs no real client.

## Read the evidence

The CLI prints JSON in query order. Exit 0 means the report ran. Each
stage has a reason, with null for unknown and false for a negative result.

- **Tag.** Compare the local tag's peeled commit to the export when present.
  A moved tag or unavailable history gives unknown. A reachable accepted
  commit establishes inclusion. Otherwise, a claimed backport needs both
  a reachable target and named equivalence evidence. Without a claim,
  `not_ancestor_no_backport_claim` only rules out direct ancestry.
  A cherry-pick omitted from the export will also produce that negative
  answer even when its behavior is present. The report cannot discover
  unstated backports, judge equivalence or detect later reverts.
- **Artifact.** For the requested platform, the exported build must match
  the release commit and the measured digest must match the published one.
  A contradiction gives false. Missing verification, absent assets and
  other platforms give unknown. Withdrawal is a separate availability
  flag, so historical verification can remain true after withdrawal.
- **Client.** Only a matching tag, platform and published digest carry a
  probe result. A mismatch leaves the result unknown. A matching failed
  check remains false even if verification is missing. An observed pass
  describes just that installed package, including when a release was
  withdrawn or other evidence conflicts. No stage grants credit to another.

## Boundaries

The caller authenticates all inputs, binds the project and repository to
the local root, and checks access and revocation before collection and use.
Keep inputs and reports private. Never accept paths, scope or evidence
claims from issue text or untrusted workers. The report neither grants
access nor authenticates signatures, provenance, freshness or probe quality.
The project and repository must match throughout. Releases must be among
the requested tags. The receipt must match the issue, acceptance ID,
revision and probe even if its installed tag or platform differs.
The report rejects mismatched scope, duplicate rows or keys, malformed fields and
unexpected keys before Git inspection with exit 2 and a generic diagnostic.
Only query tag labels and fixed results appear on stdout in single-change
mode. Capability mode also prints the capability, row and platform labels
and required flags from the query.

Use regular UTF-8 files up to 1 MiB each and physical paths. Project,
platform, probe, tag and comparison labels start with an ASCII alphanumeric
and use at most 96 characters from `[A-Za-z0-9._+-]`. Choose 1–32 distinct
simple tags without `..` or a trailing dot or `.lock`. Use a stable, trusted
local object store without symlinks, alternates or concurrent writes.
The reader supports standalone SHA-1 and SHA-256 repositories with loose
or packed file refs. It reads exact tag IDs into isolated temporary Git
metadata with no remotes, replacement refs or checkout configuration.
Shallow stores, symbolic tags, linked worktrees, missing objects and Git
errors or timeouts (five seconds per call) can leave inclusion unknown.
