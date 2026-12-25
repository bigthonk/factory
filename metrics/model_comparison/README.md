# Compare models on similar issues

Run from the repository root with Python 3.9+ and the standard library.
All [observations](outcomes.jsonl) are synthetic. The report runs offline.

```sh
python3 -m metrics.model_comparison.compare
python3 -m unittest discover -s metrics/model_comparison
python3 -m unittest discover -s examples/replay
```

Expect three cohort tables and one pooled table in Markdown, then 9 and 4
tests respectively, both `OK`. Pass a local JSON Lines file as the optional
argument to the first command. Invalid snapshots exit 2 with no report.

## What to look for

These are the generation rows for Python fixes. Each cell gives the verified
fraction, the first-pass fraction and billed US cents per verified issue.

| Size and risk | grove / lark-1 | bay / finch-2 |
| --- | --- | --- |
| Small, low | 6/7 · 5/6 · 62.50 | 2/2 · 2/2 · 50.00 |
| Large, high | 1/2 · 0/1 · 240.00 | 4/7 · 1/4 · 210.00 |
| Pooled | 7/9 · 5/7 · 87.86 | 6/9 · 3/6 · 156.67 |

Lark has higher observed success rates and lower cost overall. All three
comparisons reverse within **each** cohort. Seven of Lark's nine issues were
small, compared with two of Finch's. This is Simpson's paradox.

Finch helped rescue Lark's one verified large fix (`work-8`). That issue
appears in the generation, review and rescue rows. The 240 cents cover
generation alone. The rescue and review rows account for their own costs.

The small, low-risk table includes this row.

```text
| generation | grove | lark-1 | 7 | 8 | 6/7 85.7% [48.7%, 97.4%] (0 missing) | 5/6 83.3% [43.6%, 97.0%] (0 missing) | 325 (0 missing) | 14 (0 missing) | 375 (0 missing) | 62.50 |
```

Compare rows only within the same task type, language, size, risk and role.
The 95% Wilson intervals describe sampling uncertainty for each rate assuming
independent issues. For example, 2/2 still spans 34.2% to 100%. They cannot
correct for missing data, shared work or assignment bias. Costs have no
interval and can change sharply with a single additional verified issue.
Rows are in label order. The report never selects a winner or routes work.

## Local snapshot format and denominators

One object per issue, with a unique `issue` label, preassigned `task_type`,
`language`, `size`, `risk`, two outcomes and a nonempty `attempts` list.
This local proposal trusts the supplied outcomes and leaves shared events
unchanged. All fields are required. Use `null` for unknown measurements and
outcomes. Labels start with an ASCII letter or digit and may also contain
`.`, `+`, `#`, `_` and `-`. If a model version uses other characters, give
that exact version a unique local label and use it consistently.

- `verified` is true when acceptance criteria were verified on landed work,
  false for a known unsuccessful outcome. The verified rate uses known outcomes.
- `first_check_passed` records the issue's first combined check across retries.
  As in [verified](../verified/README.md), first pass uses verified issues with
  a known check. Missing checks are counted among verified issues only.
- Each attempt has a globally unique `attempt`, a `role` (generation, review or
  rescue), a `provider` and an exact `model_version`. A row describes issues
  that participant worked on, including those later rescued. It counts each
  issue once and sums only that participant's attempts. A successful issue can
  appear in several rows. This measures association, not individual credit.
- `rework_tokens` counts input and output spent correcting prior work.
  `human_minutes` counts time allocated to that attempt. `billed_cents` excludes
  estimates. All three are nonnegative integers below 2⁵³ or null. Totals show
  known amounts with missing attempt counts. Zero is observed.
- Cents per verified issue includes all billed attempts in the row, including
  failures and retries, divided by verified issues. For small Lark fixes,
  (7 × 50 + 25 for a retry) / 6 = 62.50. `n/a` means no observations, no
  denominator, or a cost ratio withheld for missing bills or verification.
