# Which worker friction keeps coming back?

This report reads worker and review exports you already have, groups the failures they name by workflow stage and capability, and ranks them for a person to triage. It helps tell a recurring product limitation from a setup problem, an outage or one broken task. It never opens a ticket, connects to a service or reads a transcript.

All data here is **synthetic**. The tool needs Python 3.9 or newer and only the standard library.

## Run it

From the repository root:

```sh
python3 -m metrics.product_feedback --project demo \
  --export metrics/product_feedback/fixtures/export.json \
  --labels metrics/product_feedback/fixtures/labels.jsonl \
  --reviews metrics/product_feedback/fixtures/reviews.jsonl
python3 -m unittest discover -s metrics/product_feedback
python3 -m unittest discover -s examples/replay
```

The first command prints the [sample report](fixtures/report.md), byte for byte. Expect 76 and 4 tests, both `OK`. Invalid input exits with status 2 and prints no report. Errors never repeat a value. They give a row or line number where they can. If the review events break a router rule, run the router on them locally for the details.

## What the sample shows

Eleven closed issues and one open issue, all invented:

| Case | Result |
| --- | --- |
| Lost handoff write on three issues, two clients | Ranked first. Two issues cite outside evidence for a product cause, the third stays unknown. Two clear issues are listed as counterexamples. |
| Slow build on two issues | Cause open. One assessment cites only the retry, the other comes from the issue's own worker. |
| Lookup outage on three issues | Ranked below open causes, because the service was down. |
| Expired token on two issues | Setup, confirmed by the fix. |
| Five attempts at one broken task | One abandoned issue, however many retries. Ranked last. |
| No failures recorded, against no record at all | Counted separately. Only the first is a negative result. |

## Use it with your workflow

1. Build the worker bundle with the [audit exporter](../../integrations/exograph/audit_export/README.md), which replaces names with digests, and add `--digest` below. A plain bundle in the [handoff audit format](../handoff_audit/README.md#bundle-and-window) also works, without the flag. Named failures come from the `failures` rows of the [memory log](../memory/README.md#sidecar-format). Outages and refusals come from its `lookup` rows, so the names `lookup-outage`, `lookup-denied` and `lookup-degraded` are reserved. An empty or stale result is an answer and not a failure. Write `failures` with an empty list when an attempt met none, since no row means nobody recorded it.
2. Optionally add the [review router](../../review/README.md) events for the same issues. Findings that are in scope, above a nit and not dismissed count as failures once you label them. If you changed the router's limit, pass the same `--review-limit`.
3. Write a label file as described below, using the original names. Keep it, the exports and the output outside the repository.
4. Run the report, and read **What is missing** before the ranking.

```sh
python3 -m metrics.product_feedback --project p1 --digest \
  --export "$sample/cohort.json" --labels "$sample/labels.jsonl" --reviews "$sample/reviews.jsonl"
```

5. Look up the cited rows in your own files, starting with the first group. Decide yourself whether to open an issue, and write it from what you verified.

`--as-of` sets the last capture minute to include. `--top` sets how many groups Markdown shows. Lists of failures, issues and row numbers are cut after five with a note. `--format json` prints everything.

To try the exporter path on synthetic logs:

```sh
scratch=$(mktemp -d)
python3 -m integrations.exograph.audit_export --fixture --project p0 --start 0 --end 61 --export "$scratch/base.json"
echo '{"id":"n1","minute":61,"kind":"failure","failure":"nested-values","stage":"work","capability":"other"}' > "$scratch/labels.jsonl"
python3 -m metrics.product_feedback --project p0 --digest --export "$scratch/base.json" --labels "$scratch/labels.jsonl"
```

## Labels

This is a local proposal. No shared file or export changes. Each line is a JSON object with `id`, `minute` on the shared clock, `kind` and exactly the fields below. An optional `captured` gives the minute it was recorded, if later. Names follow the [scorecard](../scorecard/README.md) rules.

| Kind | Fields | Meaning |
| --- | --- | --- |
| `failure` | `failure`, `stage`, `capability` | Where this kind of failure belongs. Lookup failures are grouped already. |
| `finding` | `issue`, `finding`, `failure` | A review finding is an instance of this failure. |
| `used` | `issue`, `attempt`, `stage`, `capability` | The attempt used this capability, whether or not it failed. Needed for a denominator. |
| `cause` | `issue`, `failure`, `cause`, `basis`, `evidence`, `by` | An assessment of why it happened on this issue. |
| `client` | `issue`, `attempt`, `client` | Which client ran the attempt. |
| `abandoned` | `issue` | Someone gave the issue up. A later attempt or completed delivery overrides it. |

- **Stages** are `claim`, `prepare`, `lookup`, `work`, `check`, `review`, `handoff` and `land`.
- **Capabilities** are `search`, `read`, `links`, `write`, `access`, `client`, `workspace`, `build`, `review`, `repository` and `other`.
- **Causes** are `product`, `setup` (credentials, installation, an unavailable service) and `orchestration` (the factory's own prompts, scheduling or handling). A bad prompt is `orchestration`. Unknown is the default and has no label.
- **Basis** is `reproduced` (seen again in a controlled run), `compared` (one thing changed and the result changed) or `fixed` (it stopped after a fix).

```json
{"id":"l13","minute":87,"kind":"cause","issue":"rename-tool","failure":"append-lost","cause":"product","basis":"reproduced","evidence":["repro-1"],"by":"triager"}
```

## How to read it

**An issue counts once per failure**, whatever its retries, clients or repeated rows. Only accepted and abandoned issues are ranked. A delivery that was later reopened still counts as accepted, unless someone then abandoned it.

**Each closed issue falls in one column.**

| Column | The issue |
| --- | --- |
| Affected | Recorded the failure |
| Clear | Used the capability, did not record the failure, and meets the conditions below. Listed as a counterexample. |
| Incomplete | Used the capability, but falls short of clear |
| Use unknown | Has no record of using the capability |

An explicit failure on a known issue still counts as affected when its attempt is missing from the job log. The report cites the row and counts the gap. That issue cannot be clear or have a confirmed cause. A row with no matching issue contributes only to the gap count.

Clear is deliberately strict. Every attempt needs a start, a stop, an assignment, a failure list and, unless it ran without memory, a lookup. Every review in the job log needs one at the same minute in the review export. A failed check, a requested revision or a reopen rules it out, because none of them says which failure was behind it. So does an unlabelled finding, a failed attempt with no named failure, a review author with no assignment, or a row or label about something the exports lack.

An issue may be clear of one failure and still have met another that is named, such as an outage. A retry, an intervention or a repeated question does not rule clear out by itself, since none of them says that anything failed. Audit outcomes are optional, so a missing one does not rule clear out either. Supply them where you have them, because they may show a failed attempt or a requested revision.

"3 of 5 known results" is affected out of affected plus clear. Failures are recorded more reliably than successes, so treat it as an upper-leaning figure and never as a failure rate.

**A cause stays unknown** unless someone other than the issue's worker cites evidence from outside the inputs. Retries, failed checks, findings, changes and anything else the inputs name are symptoms and never enough. Assessments that fall short of this are set aside. If those that qualify disagree, or an attempt has no recorded worker, the cause stays unknown. The reason is printed.

**Groups are ranked by their strongest single failure**, so unrelated failures never add up to a pattern:

1. Recurring failure other than a lookup outage, with product evidence cited on at least two issues.
2. Recurring failure other than a lookup outage, where at least two issues are unexplained or product.
3. Recurring for other or mixed causes, or a recurring lookup outage regardless of its assessments. Other failures during an outage keep their own place, with the overlap shown.
4. Not recurring. No single failure was seen on two issues, even if the group covers several.

Within a tier, more supporting issues rank first, then more affected issues. Fixed names break ties. The order says what to look at first. It is not a measure of severity, impact or value.

**Rework** covers everything on the affected issues, whatever the reason. It is not the cost of the failure. An issue in two groups appears in both, so never add the groups up. Failed checks and reviews are counts of what was recorded, so zero is a lower bound. If the two exports disagree on failed checks or reviews, the larger count is used, because they may describe the same events.

**References** such as `issue-3` number the issues by first event in the export. Rows are positions in your local files, starting at 1. In JSON Lines files, blank lines are not counted. In the label file, `labels` identifies findings, `cause_labels` supports the reported cause and `set_aside_labels` lists rejected or disputed assessments. Markdown shortens each list separately.

## Limits

- The tool cannot check that cited evidence exists, that a label is right or that an assessor is independent. Give each person and worker one name everywhere. Use plain names for assessors and evidence. The report ignores case when checking whether they come from outside the inputs.
- With `--digest`, the exporter preserves case in each digest. To bound the work of checking all spellings, only names shorter than 64 characters with at most 10 letters can establish independence or outside evidence. An unmatched longer name or digest cannot support a cause (`name_unverified`). Use a plain authorized bundle to check longer names.
- Each issue is assessed separately. If one reproduction is cited on two issues it supports both, so cite what was observed on each.
- The loss and staleness classes of the [handoff audit](../handoff_audit/README.md) are not repeated here. Run it on the same bundle.
- A failure that nobody named is invisible, apart from the counts under **What is missing**. A worker's empty failure list is taken at its word.
- The job log is assumed to hold the full history, as the handoff audit requires. Review events have no capture time, so `--as-of` uses their minute.
- Attempts are not a random sample. Clients, models and tasks differ, so a pattern across two clients does not show that either one, or the product, is at fault.
- The output holds counts, fixed words, local references and row numbers. No name, claim or path is copied. Small counts can still identify work to someone who knows the project, so check them before sharing.
- File access is the only access control. Run it only on exports you may read, one project at a time.
- No authorized real export was used. Real coverage, label effort and usefulness are unknown.
