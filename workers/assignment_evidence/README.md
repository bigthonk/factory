# Did the worker use the handoff?

From the repository root, run the offline comparison with Python 3.9+ and the
standard library. The subshell discards the temporary test home.

```sh
(set -e
HOME=$(mktemp -d)
export HOME
trap 'rmdir "$HOME"' EXIT
python3 -m unittest discover -s examples/replay
python3 -m unittest discover -s workers/assignment_evidence
python3 -m workers.assignment_evidence
)
```

The fictional [calibration](measurements.csv) fits 64 units in the compact
pool at line 4 and fails at 65. A new batch needs nine items of eight units
each. Each comparison runs the same assignment twice in fresh interpreters,
first without evidence. Only the attempt ID and optional evidence differ
within a pair. The default baseline abstains.

| Trial | Lookup | Delivered | Exact citation | Pool | Verified change |
| --- | --- | --- | --- | --- | --- |
| Control | disabled | no | no | abstain | no |
| Reviewed | ok | yes | yes | large | yes |
| Dropped after lookup | ok | no | no | abstain | no |
| Review for another project, revoked or expired | ok | no | no | abstain | no |
| Unsupported fallback | disabled | no | no | large | no |
| Reviewed with the same fallback | ok | yes | yes | large | no |

The last two trials give **both** arms a fallback of large. Even a correct,
cited choice cannot show a change if the baseline already chose it. The tests
also run eight items at the boundary and change the limit for the same batch.

## Local opt-in interface

[prepare](./__init__.py) takes the original [Request](../../providers/contract.py)
and a trusted [Query](../../integrations/exograph/preflight/) for this task.
The dispatcher supplies the project and revision separately because the
request has no such fields. Reserve `memory_brief` and `memory_review` for this
step. Always start from the original request.

```python
from workers.assignment_evidence import prepare

result = prepare(request, query, vault=vault, document=document, catalog=catalog,
                 review=review, now=now, enabled=True)
assignment = result.request
```

Set **`enabled=False`** to bypass lookup and return the original assignment.
Skip upstream collection too. No hook is installed. When enabled, the caller
supplies a fresh authorized [document](../../integrations/exograph/worker_read/),
a public claim vocabulary and an independent, current `Review` at launch.
It must authenticate the source, check access and revocation, and use a trusted
clock in whole Unix seconds. Recheck on retry or delay. A missing document or
review is `None`. Never derive approval from the note itself.

The renderer limits the note to 65,536 characters, uses Snapshot and the
default preflight limits, and accepts one clean current anchor. It matches the
project, vault, exact revision, snapshot checksum, record, path, line and claim.
Expiry is exclusive. Superseded, stale, conflicting, extra or mismatched
evidence leaves the request untouched. Lookup can succeed before review fails.
The two additional quoted data fields together cost at most 2,048 ASCII
bytes in the rendered prompt. Budget the original task separately. Neither
the instructions nor permissions change. Treat all observations as untrusted.

## Fit several observations into one assignment

For a decision with multiple material outcomes, use [render](briefing.py)
on the original `Request` in place of the single-anchor `prepare` step.
Include all task instructions and boilerplate first. Reserve the untrusted
`evidence_references` field and leave both single-anchor fields unset.

1. Check read access first. Skip collection and rendering when disabled or
   denied. Rebuild [proposals](../../integrations/exograph/brief_candidates/)
   and independent reviews at launch, including after any retry or delay.
2. Follow the [selector's eligibility checks](../../integrations/exograph/brief_candidates/ranking.md)
   for this reader, task, scope and snapshot. Supply every eligible digest
   for one decision with its verified execution, material outcome and exact
   permitted reference line including LF. Never reclassify excluded disputes.
   The launcher must verify citations and completeness. Use `None` for a
   missing inventory or incomplete classification.
3. Pass the total stdin byte limit. Send the returned bytes unchanged.

```python
from workers.assignment_evidence.briefing import render
from workers.assignment_evidence.demo import launch_wire

assignment = render(request, results, eligible=eligible, byte_limit=limit)
answer = launch_wire(assignment.wire)  # offline pool fixture only
```

The renderer measures the full JSON request with an empty reference field,
then charges the selector for each line after JSON escaping. It checks
the final size and decoded task and references before returning. Only the
original approved lines travel as quoted data. Keep the assignment,
selection, unresolved digests and proposal previews private.

| Private selection status | Child-visible addition |
| --- | --- |
| `selected` | Whole references covering every material outcome |
| `abstain` (including insufficient space or stale approval) | `Evidence incomplete.` |
| `unknown` (including missing inventory) | `Evidence incomplete.` |
| `no_hits` (known empty eligible set) or `withheld` (denied) | None |

If even the task or a required marker exceeds the limit, `render` raises
`ValueError`. Stop that launch. Never clip the task or retry with a subset.
This opt-in path performs no retrieval, changes no permissions and assumes
the launcher's reports are trustworthy. A different transport, provider
prompt or extra envelope needs its own byte accounting.

The [offline tests](test_briefing.py) above replay one pass, four relays of
that run and one failure. The task takes 526 bytes, or 555 with an empty
field. Two references grow from 68 UTF-8 bytes to 90 bytes after escaping.
At 644 bytes the receiver confirms a 575-byte assignment with only the
marker added. At 645 and 646 it confirms both complete citations in 645
bytes. The isolated receiver checks delivery by digest and continues to
use only the single-anchor format for pool decisions. This replay measures
delivery alone.

## Keep an approval with its rule and withdrawal

Use [render_packet](packet.py) in place of `render` when particular sources
must travel together. For example, a stop on a draft and a withdrawal of
the approved plan can have the same outcome. Only the latter carries the
authority to stop this batch. Ranking by outcome alone can omit it.

Start from the original request. Number the decisions in the trusted task
from 1 and require inspection before acting on incomplete evidence. Keep
affirmative evidence out of the task itself. For each decision, follow the
access, proposal and allowlist checks above. Establish the required links
**before** filtering or ranking. Use stable, packet-wide `Report.execution`
IDs for the exact source versions, with the same ID for interchangeable
relays. Never derive links from text, rank, or the visible subset.

```python
from workers.assignment_evidence.packet import Decision, Link, render_packet

link = Link(approval="plan", rule="policy", counterevidence=("correction",))
packet = render_packet(request, [
    Decision(plan_results, plan_eligible, link),
    Decision(sample_results, sample_eligible, None),
], byte_limit=limit)
wire = packet.wire
```

- Use `link=None` only for an independent ordinary decision. Within a link,
  `counterevidence=()` requires affirmative knowledge that none applies.
  Use `None` for an incomplete inventory. Keep a known objection linked
  even if its reference becomes unreadable. Missing sources produce private
  `unknown` and an inspection notice. A known empty ordinary allowlist gives
  `no_hits` and no addition.
- A denied proposal scope yields `withheld` and adds nothing. Skip the
  entire lookup on global denial. Only supply other decisions if separately
  authorized. Never split a denied scope or retry with a smaller allowlist.
  Keep `packet.selections`, source IDs and proposal previews private.
- The helper retains the cheapest approved relay per execution. It reserves
  each linked source and covers every remaining outcome. To fit the most
  decisions it charges an inspection line for each, then replaces notices
  with complete groups in increasing order of extra cost, breaking ties in
  task order. Optional references come last in allocation. Output keeps
  task order and the existing rank order within each decision.
- An unaffordable group or failed approval check yields `abstain` and only
  an inspection notice for that decision. Stop on `ValueError`, including
  reused linked approvals or insufficient room for mandatory notices.
  Send the exact wire bytes and read the entire field before acting.

The [packet tests](test_packet.py) run with the command at the top. They
include a relay, an earlier draft stop, a late withdrawal and an independent
approval. The four essential lines take 127 UTF-8 bytes and 145 bytes inside
the JSON string. The task takes 365 bytes and framing adds 29.

| Limit | Final bytes | Decision 1 | Decision 2 |
| ---: | ---: | --- | --- |
| 538 | 449 | Inspect | Start |
| 539 | 539 | Stop | Start |
| 540 | 539 | Stop | Start |

Denial of the first scope leaves 414 bytes at all three limits. The reader
skips decision 1 and starts decision 2. This synthetic reader checks the
decoded bytes only. The helper cannot authenticate links, discover omitted
objections, validate the meaning of approved lines or enforce restraint in
a worker. It grants no permissions and does no retrieval or launch.

## What the comparison proves

[The launcher](demo.py) sends the request on standard input to a fixed
[receiver](receiver.py) with a new working directory and home. It checks the
receiver's digest of the entire input before supplying that exact request to
[runtime status](../../integrations/exograph/runtime_status/). A failed or
ambiguous receipt stops the experiment. The dropped trial deliberately sends
the original assignment after a successful preflight. The receiver computes
demand and returns a pool, the limit it used and a citation. Independently,
the parent reads the table, verifies the record and exact source line at
the reviewed revision, checks the limit and pool, and compares with the
control. Only fixed labels, decisions, flags and counts are printed. Keep
requests, briefs, receipts, raw replies and source mappings private.

[The audit example](audit.py) maps the reviewed and dropped trials separately
into the existing [handoff audit](../../metrics/handoff_audit/). It uses local
aliases, fictional timing and assumed acceptance to illustrate the schema.
The reviewed trial has one attributed action. The dropped trial has one
delivery miss. There is no separate open observation or independent inspection
of a landed change. The audit therefore leaves positive retention verification
unknown even when the experiment verified a changed decision.

This is a deterministic fixture with a trusted receiver and simulated runtime
metadata. A receipt cannot authenticate a hostile worker. No live dispatch,
network, model behavior, production permissions or real acceptance is tested.
