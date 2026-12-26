# Before the first independent review

Run from a trusted Factory checkout with Python 3.9+ on Linux. The example
uses only the standard library. It exercises disposable programs and never
opens the changed paths.

```sh
python3 -I workers/pre_review/check.py --demo
python3 -m unittest discover -s workers/pre_review -v
python3 -m unittest discover -s examples/replay
```

The demo exits zero when the following synthetic observations all match.
Each report lists the checks selected, the reasons for selection, whether
each process started and its outcome.

| Case | Started | Passed | Failed | Observation |
| --- | ---: | ---: | ---: | --- |
| Before | 5 | 3 | 2 | A normal save succeeds. Interruption during a write loses the old contents. Interruption after staging leaves a temporary file. |
| Unknown class | 0 | 0 | 0 | A stylesheet has no matching rule. Coverage is unknown. |
| After | 5 | 5 | 0 | Stage before replacement and clean up the owned file in `finally`. The previous contents and another writer's file survive the respective probes. |

Both defects could be fixed together before sending the first revision.
If a reviewer would otherwise have found both, that could save two findings
and one repair and re-review cycle. No live time, cost or round savings were
measured. Independent review is always required.

## Worker handoff

1. After ordinary tests, take the changed paths for the revision under
   review. Translate the issue's explicit criteria to the IDs below. Use
   only authorized public synthetic inputs. Keep unmapped items visible.
2. Run the checklist before handing off to the reviewer. Try the same
   [request](request.json) with each fixture from the repository root.

   ```sh
   python3 -I workers/pre_review/check.py --broken < workers/pre_review/request.json
   python3 -I workers/pre_review/check.py < workers/pre_review/request.json
   ```

   The first command should exit 1. The second should exit 0. On a real
   assignment, use the selected failure modes to write or run the equivalent
   authorized project tests. These sample results only describe the fixtures.
3. Fix observed defects, investigate gaps and rerun on the current revision.
   Attach the report and actual project test evidence to the handoff within
   the same access boundary. Continue to [independent review](../../review/README.md).
   This command emits no review events, approval or merge decision.

## Local selection rules

Supply one UTF-8 JSON object on stdin (at most 64 KiB), with exactly
`access`, `paths` and `criteria` as shown. Both lists accept nonblank strings.
Use repository-relative slash-separated paths with printable components
and no leading or trailing whitespace in any component. A directory component or
final file stem matches a marker exactly and case-sensitively.

| Class markers | Checks added |
| --- | --- |
| `journal`, `append`, `checkpoints`, `investigations` | Interrupted write, missing record, temporary ownership |
| `results`, `outcomes`, `report`, `route` | Missing record, uncertain result |
| `export`, `audit_export`, `adjudication_packet`, `leases` | Interrupted write, temporary ownership |
| `pre_review` | All checks |

Explicit criteria add checks even without a path match.

| Criterion ID | Probe |
| --- | --- |
| `preserve_prior_write` | Interrupt a partial write and read back the original record. |
| `require_existing_record` | Remove the pending record before completion. Refuse to report a save or recreate it. |
| `distinguish_unknown` | Compare a missing observation and an incomplete response with confirmed positive and negative results. |
| `clean_only_owned` | Interrupt after staging. Check for leftovers and preserve a neighboring file. |

The runner takes the union once in local configuration order, adding an
ordinary save whenever anything matches. Reasons and unmapped entries use
zero-based input indexes. Raw strings and child output stay out of reports.

- Exit 0 means all selected checks passed and every input matched.
- Exit 1 means at least one probe observed a failure. Inspect individual
  rows and `unmapped` for additional gaps.
- Exit 2 means no confirmed failure and insufficient evidence. This includes
  invalid or refused input, empty lists (`missing_data`), no match
  (`unknown_class`) or partial coverage (`incomplete`). A timeout, setup or
  cleanup error (`unavailable`), crash or unexpected exit (`no_result`) cannot
  count as a pass or an observed failure.

## Trust and limits

The caller must enforce access before preparing the request. Only
`public-synthetic` is accepted. The label cannot authenticate a caller.
Use a trusted interpreter, temporary parent and reviewed copy of this
directory outside any untrusted change. The allowlist and mappings live in
[check.py](check.py). Change them only under local review. No command,
script path, shell fragment or environment setting can be supplied in JSON.

Each check runs a fresh copy of one fixed program in an empty temporary
home with isolated Python, no site initialization, closed input, discarded
output and only `HOME` and `TMPDIR` supplied. Programs use exit 10 for a pass
and 11 for an observed failure. The runner kills and reaps a timed-out
program before disposing of its home. At most five single-process probes
run per request, each with a two-second wait limit. This excludes reading
stdin, process launch and filesystem cleanup. The fixtures spawn no
descendants and make no network calls. This is process hygiene, with no OS
sandbox for untrusted code. Injected `KeyboardInterrupt` exercises unwinding.
Power loss, forced termination, concurrent writes and live services remain
untested.
