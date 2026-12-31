# Fit independent findings into a brief

Use [rank](ranking.py) in a trusted launcher after [proposal review](README.md)
and task eligibility checks, before clipping or paging. It picks references
for **one decision** from an already readable inventory. It performs no I/O,
changes no grants and returns no preview text. The default workflow is unchanged.

## Offline replay

From the repository root with Python 3.9+ and the standard library, run

```sh
(
  set -eu
  export HOME="$(mktemp -d)" PYTHONNOUSERSITE=1
  trap 'rmdir "$HOME"' EXIT
  python3 -m unittest discover -s examples/replay
  python3 -m unittest discover -s integrations/exograph/brief_candidates
  python3 -m unittest -v integrations.exograph.brief_candidates.test_ranking
)
```

The [seven-report fixture](test_ranking.py) simulates the launcher boundary.
Four writers relay a single run that fit the buffer. One other run went over.
Two more reports claim a fit but lack execution references. Each rendered
reference costs 15 UTF-8 bytes including its newline.

| With 30 bytes | Reports kept | Distinct executions | Counterexample kept |
| --- | ---: | ---: | --- |
| First fit in the supplied order | 2 | 1 | No |
| Ranked, all 5,040 orders | 2 | 2 | Yes |

The selected digests and two unresolved digests stay identical in every
permutation. With 29 bytes the ranker abstains. A separate test uses the
existing synthetic export and real proposal checks, including expiry and denial.

## Launcher use

1. Verify access before collecting anything. Rebuild `results` with
   [`propose`](__init__.py) and current review decisions. Keep the existing
   exclusions, including disputes and competing findings on the same topic.
   Separately approved observations can still point in different directions
   for a downstream decision, for example throughput and buffer measurements.
   Never relabel disputes to make them eligible.
2. For one reader, assignment, project, service, vault, repository, revision
   and snapshot, check current read grants, source visibility, exact scope,
   tags, issue or capability, expiry and dependencies. Supply the **complete**
   eligible subset as a private dictionary keyed by exact approved proposal
   digest. Approval alone cannot establish eligibility. Pass `None` for an
   incomplete inventory. Preserve upstream denials and skip ranking on denial.
3. For each digest, supply a `Report` from trusted local observations.
   `execution` is the stable ID of the underlying observed execution across
   relays. Use a verified source origin only if it identifies that execution
   uniquely. Use `None` for a missing or ambiguous link. Never substitute
   the reporting attempt, author, identical wording or a reference count.
   `outcome` classifies the reported finding for this decision, even when the
   run link is missing. Use distinct labels for every materially different
   result, grouping only interchangeable findings. Both labels use the
   [policy ID syntax](../policy/__init__.py). If classification is incomplete,
   pass `eligible=None`. Supply the exact permitted single reference line
   including LF. Keep raw proposal previews private.

```python
from integrations.exograph.brief_candidates.ranking import Report, rank

# The launcher has already checked these rows against the current assignment.
eligible = {digest: Report(execution, outcome, line)
            for digest, execution, outcome, line in checked_rows}
selection = rank(results, eligible=eligible, byte_budget=remaining_bytes)
brief = "".join(eligible[key].line for key in selection.selected)
```

Only use the selected lines as untrusted data after rechecking access and
freshness. Keep identifiers, diagnostics and decisions in the launcher.
Budget for framing separately. Do not truncate or reformat the returned set.
If eligibility or rendering changes, rerun the checks and ranking.

## How to interpret the result

- `selected` keeps the cheapest complete reference per execution, then
  reserves one such reference for **every** distinct outcome. Remaining
  space goes to additional executions, cheapest first. Digest breaks cost
  ties. No author counts or consensus estimates enter the choice.
  `bytes_used` charges the exact UTF-8 lines. The reason `partial` flags
  missing provenance. `resolved` describes provenance only, even if the
  budget dropped optional executions.
- `unresolved` lists eligible digests without an execution. These never
  supply a vote or displace a measured result. An outcome with no resolved
  representative blocks a one-sided brief. If no execution resolves, the
  result is `unknown`, as it is for missing inventory. Only a known empty
  eligible set gives `no_hits`.
- `abstain` returns no references when the mandatory set exceeds the budget,
  an outcome lacks a resolved representative, one execution has conflicting
  labels or an eligible digest lacks fresh approval. Do not fall back to
  first fit. Invalid budgets or malformed report fields raise `ValueError`.

This local helper cannot authenticate the inputs, discover excluded or
unseen evidence, judge materiality, or verify delivery. It assumes one
outcome per execution for the decision. Split unrelated decisions before
ranking and allocate their budgets in the launcher. The replay exercises
no live service, model or worker.
