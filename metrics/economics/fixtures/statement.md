# Cost statement

2026-03-01T00:00:00Z to 2026-03-31T00:00:00Z, 30 days. Definitions are in the run guide.

## Charges

| Category | Known | Allocated | Bills | Not received |
| --- | --- | --- | --- | --- |
| subscription | 150 USD | 90 USD | 3 | 0 |
| credits | 3 USD | 3 USD | 1 | 0 |
| overage | 15 USD | 15 USD | 1 | 0 |
| api | 12.92 USD | 12.92 USD | 1 | 0 |
| compute | 45 USD | 45 USD | 1 | 0 |
| ci | 10.5 USD | 10.5 USD | 1 | 1 |

Total known: 236.42 USD. May be incomplete: missing bill, unmeasured time.

## Bills

Each amount is this statement's part of the bill.

| Bill | Category | Provider | Billed | Basis | Amount | Divided by | Shares | In reports | Difference |
| --- | --- | --- | --- | --- | --- | --- | --- | --- | --- |
| claude-plan | subscription | claude | 90 USD | 30 days of 30 days | 90 USD | 180 attempt minutes | A-1 60, B-1 30 | - | - |
| codex-plan-1 | subscription | codex | 60 USD | 20 days of 30 days | 40 USD | not divided: unmeasured time | - | - | - |
| codex-plan-2 | subscription | codex | 60 USD | 10 days of 30 days | 20 USD | not divided: unmeasured time | - | - | - |
| gemini-credits | credits | gemini | 10 USD | 300 of 1000 credits | 3 USD | 300 credits | D-1 3 | - | - |
| claude-extra | overage | claude | 15 USD | billed | 15 USD | 10 list value | A-2 9, B-2 6 | - | - |
| grok-api | api | grok | 12.5 USD | billed | 12.5 USD | 12 list value | E-1 7.5, E-2 5 | 12 USD | 0.5 |
| machines | compute | - | 45 USD | billed | 45 USD | 540 attempt minutes, 30 estimated | A-1 10, A-2 5, B-1 5, B-2 5, C-1 7.5, D-1 2.5, D-2 2.5, E-1 5, E-2 2.5 | - | - |
| ci-1 | ci | - | 10.5 USD | billed | 10.5 USD | 7 attempts | A-1 1.5, A-2 1.5, B-1 1.5, B-2 1.5, C-1 1.5, D-1 1.5, D-2 1.5 | - | - |
| report charges | api | gemini | 0.42 USD | billed | 0.42 USD | charged directly | D-2 0.42 | - | - |

## Attempts

List value is not a charge. Do not add the two.

| Attempt | Charged | List value | Reports | Without list value |
| --- | --- | --- | --- | --- |
| A-1 | subscription 60 USD; compute 10 USD; ci 1.5 USD | 0.896 USD | 1 | 0 |
| A-2 | overage 9 USD; compute 5 USD; ci 1.5 USD | 6 USD | 1 | 0 |
| B-1 | subscription 30 USD; compute 5 USD; ci 1.5 USD | 128 USD | 1 | 0 |
| B-2 | overage 6 USD; compute 5 USD; ci 1.5 USD | 4 USD | 1 | 0 |
| C-1 | compute 7.5 USD; ci 1.5 USD | 0.73 USD | 4 | 3 |
| D-1 | credits 3 USD; compute 2.5 USD; ci 1.5 USD | none known | 1 | 1 |
| D-2 | api 0.42 USD; compute 2.5 USD; ci 1.5 USD | none known | 2 | 2 |
| E-1 | api 7.5 USD; compute 5 USD | 7.2 USD | 1 | 0 |
| E-2 | api 5 USD; compute 2.5 USD | 4.8 USD | 1 | 0 |

## Charges beside API list value

The ratio appears only when both sides cover the same usage.

| Provider | Funding | Charged | List value | At stale rates | Reports | Without list value | Ratio | Why there is no ratio |
| --- | --- | --- | --- | --- | --- | --- | --- | --- |
| claude | allowance | 90 USD | 128.896 USD | - | 2 | 0 | 1.43 | - |
| claude | credits | 15 USD | 10 USD | - | 2 | 0 | 0.667 | - |
| codex | allowance | 60 USD | 0.73 USD | - | 4 | 3 | - | counter reset, unknown split, unknown tier, unmeasured time |
| gemini | credits | 3 USD | none known | 0.8 USD | 1 | 1 | - | nothing to compare, stale rate |
| gemini | api | 0.42 USD | none known | 0.58 USD | 2 | 2 | - | missing bill, nothing to compare, stale rate |
| grok | api | 12.5 USD | 12 USD | - | 2 | 0 | - | bill difference |

## Measured and estimated time

| Feed | Measured | Unmeasured |
| --- | --- | --- |
| claude | 30 days | 0 days |
| codex | 10 days | 20 days |
| gemini | 30 days | 0 days |
| grok | 30 days | 0 days |
| sessions | 30 days | 0 days |

| Session time | Sessions | Attempt minutes | Clock minutes |
| --- | --- | --- | --- |
| measured | 8 | 510 | 420 |
| estimated | 1 | 30 | 15 |

Sessions with no known end: 0.

## Flags

| Flag | Where |
| --- | --- |
| bill difference | bill grok-api |
| counter reset | report codex restarted |
| estimated session | attempt D-2 |
| missing bill | bill ci-2 |
| missing bill | report gemini unbilled-request |
| stale rate | report gemini billed-request |
| stale rate | report gemini session-d1 |
| stale rate | report gemini unbilled-request |
| unknown split | report codex no-cache-count |
| unknown tier | report codex long-session |
| unmeasured time | feed codex |

## Estimate for 30 days

This multiplies past usage by stated assumptions. It does not show that any plan will allow that much usage. It is not a quota forecast or guarantee.

Assumptions:

- claude subscription costs 90 USD.
- codex subscription costs 60 USD.
- gemini credits repeats 3 USD per 30 days and scales with volume.
- claude overage repeats 15 USD per 30 days and scales with volume.
- gemini api repeats 0.42 USD per 30 days and scales with volume.
- grok api repeats 12.5 USD per 30 days and scales with volume.
- all compute repeats 45 USD per 30 days and ignores volume.
- all ci repeats 10.5 USD per 20 days and scales with volume.
- claude allowance usage repeats a list value of 128.896 USD per measured 30 days and scales with volume.
- claude credits usage repeats a list value of 10 USD per measured 30 days and scales with volume.
- codex allowance usage repeats a list value of 0.73 USD per measured 10 days and scales with volume.
- grok api usage repeats a list value of 12 USD per measured 30 days and scales with volume.
- gemini api cost is known only in part, so its estimate is a lower bound.
- 6 reports have no current list value and are left out.
- Known charges may be incomplete: missing bill, unmeasured time.

| Case | Volume | subscription | credits | overage | api | compute | ci | Total charged |
| --- | --- | --- | --- | --- | --- | --- | --- | --- |
| low | 0.5 | 150 USD | 1.5 USD | 7.5 USD | 6.46 USD | 45 USD | 7.875 USD | at least 218.335 USD |
| same | 1 | 150 USD | 3 USD | 15 USD | 12.92 USD | 45 USD | 15.75 USD | at least 241.67 USD |
| high | 1.5 | 150 USD | 4.5 USD | 22.5 USD | 19.38 USD | 45 USD | 23.625 USD | at least 265.005 USD |

List value of the same usage, which is not a charge:

| Case | claude allowance | claude credits | codex allowance | grok api |
| --- | --- | --- | --- | --- |
| low | 64.448 USD | 5 USD | 1.095 USD | 6 USD |
| same | 128.896 USD | 10 USD | 2.19 USD | 12 USD |
| high | 193.344 USD | 15 USD | 3.285 USD | 18 USD |
