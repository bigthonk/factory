# Provider usage records

Claude, Codex, Grok and Gemini count tokens differently. This directory turns their reports into one small record and keeps what is unknown visible. Every report, price and quota here is invented. Nothing contacts a provider or reads a real session.

From the repository root, with Python 3.9 or newer and no other packages, run

```sh
python3 metrics/usage/usage.py              # one record per report
python3 metrics/usage/usage.py --summary    # totals by provider, client and funding
python3 metrics/usage/quota.py              # quota snapshots at a simulated time
python3 -m unittest discover -s metrics/usage
```

`usage.py` accepts another JSON Lines file and `--prices`. `quota.py` accepts another file, `--now` and `--max-age-minutes`.

## The record

| Field | Meaning |
| --- | --- |
| `schema` | `usage/0-draft` |
| `provider`, `client` | Who metered the usage and which report format it came from |
| `model` | Exact model label, or null |
| `attempt`, `report` | Local labels for the attempt and for one usage counter |
| `state` | `partial` until the final count arrives, then `complete` |
| `observed_at` | UTC time of the latest snapshot |
| `funding` | `allowance` (included in a subscription), `credits` (overage), `api` (metered) or null |
| `tokens` | The six counts below |
| `list_price_estimate` | `amount`, `currency` and `price_source`, or null |
| `billed` | A reported charge with `amount`, `currency` and `source`, or null |
| `credits` | Reported overage credits with `amount` and `source`, or null |

Null means not established. It never means zero. Amounts are decimal strings.

| Token count | Meaning |
| --- | --- |
| `input` | `uncached_input` plus `cached_input` |
| `uncached_input` | Input not served from a cache, including any written to one |
| `cached_input` | Input served from a cache |
| `cache_write` | The part of `uncached_input` written to a cache |
| `cache_write_1h` | The part of `cache_write` kept for one hour |
| `output` | All output, including reasoning |

## Input rows

A `usage` row carries the fields above plus a `sequence` and the provider's own `usage` object. [reports.jsonl](fixtures/reports.jsonl) has an example of each client.

- `report` names one cumulative counter, such as a message, a turn or a session. Snapshots of that counter share the name and increase `sequence`. The highest one wins, so repeats and reordering change nothing. Two different rows with the same sequence raise an error.
- Use a new `report` for each counter that starts again from zero. If a client reports a running session total, name the session, not the turn. A counter that spans two attempts is rejected because its tokens cannot be divided.
- A `charge` row attaches one `amount` to a report. Its `unit` is `credits` or a currency, and its `source` names the record it came from. It comes from a billing source. Leave it out when a bill cannot be tied to a single report.

Only listed fields are copied. Prompts, transcripts, paths and account fields are dropped, and errors name a field without repeating its value or a file path. Labels cannot contain spaces, slashes or `@`. That does not make a label anonymous, so use local pseudonyms for `attempt`, `report`, `source` and `pool`.

## How each client is read

Every counter is a sum of separate parts, such as ordinary input, cached input and cache writes. `CLIENTS` in [usage.py](usage.py) lists the parts of each counter. A part is never negative and never falls between snapshots of one report. A token field gets a value only when the reported counts allow exactly one. Counts that fit no history raise an error. Any error stops the run, so a bad report cannot quietly go missing from a total.

| Client | Reading |
| --- | --- |
| `claude-messages` | `input_tokens` excludes cache reads and writes, so they are added. A snapshot with only output keeps the earlier input counts. Output in a `partial` snapshot may be a placeholder, so a later count can be lower. ([caching](https://platform.claude.com/docs/en/build-with-claude/prompt-caching), [streaming](https://platform.claude.com/docs/en/build-with-claude/streaming)) |
| `codex-exec` | Input includes separate cache reads and writes, and output includes reasoning. The report does not say how long a write lasts, so an estimate uses the one write rate in the price table. ([usage](https://openai.github.io/openai-agents-python/beta/v1/ref/codex/usage/), [caching](https://developers.openai.com/api/docs/guides/prompt-caching)) |
| `grok-chat` | `prompt_tokens` includes cached input. Reasoning may sit inside or outside `completion_tokens`, so both are tried and output stays null when they disagree. `total_tokens` normally settles it. ([caching](https://docs.x.ai/developers/advanced-api-usage/prompt-caching/usage-and-pricing), [cost](https://docs.x.ai/developers/cost-tracking)) |
| `antigravity-cli` | Cache reads are added to `input_tokens`, thinking is part of output, and `total_tokens` is input plus output without cache reads. This is inferred. The [headless guide](https://antigravity.google/docs/cli/headless/) does not define these relationships, but its published examples fit them, and one reports more cache reads than input. Check this again before live use. |
| `gemini-api` | The prompt includes cached input. Tool-use prompts and thoughts are separate, and `totalTokenCount` covers everything. An omitted part counts as zero only when the total leaves no room for it. ([reference](https://ai.google.dev/api/generate-content)) |

These readings come from public documentation read in December 2026. They have not been checked against live responses. Assistant messages from Claude Code carry a placeholder output count, so send them as `partial`. Its result `usage` [leaves out subagents](https://code.claude.com/docs/en/agent-sdk/cost-tracking).

## Estimates, bills and allowances

`list_price_estimate` answers what the tokens would cost at a dated list price. It is not spend, even for `api` usage. Prices match an exact model and time, and each range excludes its end. The estimate is null when a report is partial, a needed count or rate is missing, or its snapshots cross a price change. A report with one snapshot is priced at that time. Grok and Gemini reports have no field for cache writes, so those tokens are priced as ordinary input. If the price table has a write rate, the estimate is null. It covers tokens only. Cache storage, tools, taxes, discounts and long-context tiers are left out.

`billed` comes from a `charge` row or from Grok's `cost_in_usd_ticks` on a complete `api` report. A `charge` row takes precedence. Claude Code's `total_cost_usd` is a client estimate, so it is dropped. Credits are never converted to money.

In the summary, each total has a `reports_without` count. Token totals leave out partial reports. Compare an estimate with a bill only when both cover the same reports.

## Quota snapshots

A snapshot has `provider`, `pool`, `funding`, `units`, `source`, `observed_at`, `remaining` and `resets_at`. It is separate from usage, and token counts never change it.

| Status | When |
| --- | --- |
| `available` | Fresh, complete and above zero |
| `exhausted` | Fresh, complete and exactly zero |
| `unknown` | A required field other than `provider` is missing, the snapshot is stale or from the future, or its reset time has passed |

`reasons` explains an unknown status, and `usable` is null. Only `resets_at` is optional. A missing provider or a malformed value raises an error. A passed reset time does not prove a refill, so a new observation is needed. The default maximum age is 15 minutes.

## Proposed interface extensions

These are local drafts. No shared file has changed.

- For the event format in [#1](https://github.com/bigthonk/factory/issues/1), a usage event could carry one record, joined to an issue through `attempt`.
- For the scheduler in [#14](https://github.com/bigthonk/factory/issues/14), `quota.assess(row, now, max_age)` returns one snapshot. `now` is a UTC time or carries a time zone. A consumer should plan with `usable` only, keep pools and units apart, and treat conflicting snapshots of one pool as unknown.
