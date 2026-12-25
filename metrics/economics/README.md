# Cost statement

This tool sets what was paid for coding agents beside what the same tokens would have cost at API list prices. It reads [usage reports](../usage/README.md) and a dated ledger of bills. Every bill, price and session here is invented. Nothing contacts a provider or reads a real account.

From the repository root, with Python 3.9 or newer and no other packages, run

```sh
python3 metrics/economics/reconcile.py                  # prints fixtures/statement.md
python3 metrics/economics/reconcile.py --format json    # prints fixtures/statement.json
python3 -m unittest discover -s metrics/economics       # 67 tests, OK
python3 -m unittest discover -s examples/replay         # 4 tests, OK
```

The first two commands print exactly the published [Markdown](fixtures/statement.md) and [JSON](fixtures/statement.json). `--usage`, `--ledger`, `--activity`, `--prices` and `--scenario` accept other files.

## Charges

A statement covers one stated period. Each charge is in one category, and only charges are added up.

| Category | What counts in the statement |
| --- | --- |
| `subscription` | The bill, spread evenly over its own period. A 30-day bill with 20 days in the statement counts for 20/30. |
| `credits` | Credits used, at the price paid per credit. Buying credits is not a charge until they are used. |
| `overage` | Bills for use beyond a plan |
| `api` | Metered invoices, and reported charges that no invoice includes |
| `compute`, `ci` | Bills for machines and checks |

An API invoice replaces the reported charges inside its period, so nothing is paid twice. `report_charges` and `difference` compare the two. A charge with no funding label still counts as credits or API use, because it shows what paid. A list value is never added to a charge, and currencies are never mixed.

## Shared costs

Each bill is divided among attempts once, by the `denominator` written in the ledger.

| Denominator | Each attempt's share |
| --- | --- |
| `attempts` | Equal |
| `attempt_minutes` | Its session time. Attempts running side by side each count their own time. |
| `list_value` | The list value of its usage |

A provider's bill goes to attempts whose usage it paid for. With `attempt_minutes` it stays whole if any usage in its period, from any provider, falls outside its attempt's sessions. Compute and CI go to attempts with a session in the bill's period, so the `sessions` feed must be complete for all of it. The bill stays whole if usage there falls outside its attempt's sessions, or if a session without an end could have reached it. With `list_value`, every provider must be measured too. Credits always follow the credits used. Shares add up to the amount exactly. Fractions are rounded to six places, or to as many as the bill has, and the parts of a subscription in adjacent statements add up to its bill. So do a purchase's credits when each statement gives `credits_used_before`. A bill stays whole, with a reason, when its period was not fully measured, usage could belong to another bill (even one that has not arrived), or a denominator is unknown. Minutes are shown to two places and ratios to at least three digits. The JSON has exact seconds beside each denominator and scenario rate.

## List value

Rates come from a dated price that covers every snapshot of a report. Ordinary input, cache reads, cache writes, one-hour cache writes and output are priced separately. When a request's input, cached tokens included, is above a context tier, all of its tokens use that tier's rates. A counter that covers many requests does not show their sizes. Above the first tier it has no list value unless `single_requests` says it was one request.

The ratio is list value divided by charge. It appears only when nothing below weakens it. A plan's idle time is part of its cost, but an API or overage bill with no usage removes the ratio. It describes past usage. It is not a saving, because nobody showed that the same work would have been bought at list price.

| Flag | Meaning |
| --- | --- |
| `unknown_split` | A token count needed for pricing is missing |
| `unknown_tier` | The context tier cannot be known, because the size of each request is not |
| `stale_rate` | The price was last checked more than `rate_max_age_days` before the usage. Its value is shown apart. |
| `no_rate`, `rate_change` | No price applies, or the price changed during the report |
| `counter_reset` | A cumulative count fell, so usage between snapshots may be lost |
| `partial` | The final count never arrived |
| `missing_bill` | A bill has not arrived, or no bill or charge covers some usage or days |
| `ambiguous_bill` | Usage could belong to more than one bill |
| `bill_difference` | An invoice and the charges in its reports disagree or use different currencies |
| `no_usage` | An API or overage bill has an amount but no usage report belongs to it |
| `unknown_balance` | Credits were used from a purchase whose `credits_used_before` is not known, so its limit and rounding cannot be checked |
| `unknown_funding` | The report does not say what paid for it, or that changed during the report |
| `unmeasured_time` | Usage or sessions were not recorded for the whole statement |
| `estimated_session`, `unknown_session` | A session's end was not recorded |

A reset is found only when a count falls. A counter that restarts and passes its old value looks normal.

## Measured and estimated time

`measured` lists when each feed was recorded completely. Everything else is unmeasured, and no usage is assumed there.

Only sessions that touch the `sessions` feed's measured time are counted. A session with both ends is measured. If its end is missing, it is taken to end before the attempt's next session and estimated at the last usage seen by then, which is the earliest possible end. Attempt minutes add up attempts that overlap, and clock minutes count shared time once. Estimated rows show only what measured sessions do not already cover.

The scenario repeats daily rates over the stated days. It takes subscriptions, volumes and which categories scale from [scenario.json](fixtures/scenario.json), and prints each rate with the time behind it. That time is every period with a bill, plus measured time that no missing bill covers. A total is marked "at least" when some usage in it has no known cost. Estimates are rounded to six places, or to three digits when they are smaller. **It is an estimate. It is not a quota forecast or guarantee**, because past usage does not show what a plan will allow.

## Files

`usage.jsonl` has the rows defined in [metrics/usage](../usage/README.md). In the other files each row needs every field shown in the [fixtures](fixtures). Unlisted fields are ignored and any error stops the run.

- **ledger.json** An `amount` of null is a bill that has not arrived. For credits, `credits` is the number bought, and a null `credits_used_before` is not known. Record a zero if nothing was charged, because a compute or CI day without a bill is flagged. Enter each invoice line once, net of refunds. Overage, API, compute and CI bills must fit inside the statement, so choose dates that contain them.
- **activity.json** A session `end` of null was not recorded. A usage report must fall inside the statement and its provider's measured time.
- **prices.json** The usage price format plus `checked_at` and `context_tiers`. An empty list means one rate for every size.

Use local pseudonyms for every label.

## Fixture worked by hand

| Line | Working | USD |
| --- | --- | --- |
| Subscriptions | 90 + 60×20/30 + 60×10/30 | 150 |
| Credits | 10 × 300/1000 | 3 |
| Overage | 15, shared 9 and 6 by list values 6 and 4 | 15 |
| API | 12.50 invoiced + 0.42 reported | 12.92 |
| Compute | 45 over 540 attempt minutes, 30 of them estimated | 45 |
| CI | 10.50 over 7 attempts, and one bill missing | 10.5 |
| Known total | | 236.42 |

- Claude's large request is priced above the tier. In millionths, 50000×8 + 200000×0.8 + 4000×10 + 6000×16 + 5000×40 = 896000, or 0.896. The other report is worth 128, so the plan's ratio is 128.896/90 = 1.43.
- `A-1` ran for 120 minutes and `B-1` for 60 inside them. The plan splits 60 and 30 over 180 attempt minutes, though only 120 clock minutes passed.
- Codex was measured for 10 of 30 days, so its plan is not divided and has no ratio.
- The 30-day estimate at the same volume is 150 + 3 + 15 + 12.92 + 45 + 10.50×30/20 = 241.67. It is a lower bound because one Gemini request has no known cost.

## Limits

- Taxes, cache storage, tool fees and discounts are missing from list values. They appear in charges only if the bill includes them.
- Reports do not say which of two plans or accounts they used. Overlapping plans from one provider are each divided over all of that provider's included usage.
- A report counts at the times it was observed. Use before its first snapshot could be older.
- A cumulative report that crosses the statement's edge is rejected, because its tokens cannot be cut.

## Proposed interface extensions

These are local drafts. No shared file has changed.

- For [metrics/usage](../usage/README.md), a price could carry `checked_at` and `context_tiers`, and a report could say whether it was a single request.
- For the [scorecard](../scorecard/README.md), each attempt's `charged` amounts could become `actual` cost events. Its list value should stay out of both cost bases.
