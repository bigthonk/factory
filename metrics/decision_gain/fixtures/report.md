# Briefing decision gain report

Matched trial comparison against the no-memory control. Contaminated pairs are excluded with explicit reasons. Incomplete pairs remain separate so missing data is never reported as a negative result.

## Overall summary

- Pairs: 19 total (10 scored, 5 contaminated, 4 incomplete)
- Control correct: 3/10 30.0% (95% Wilson [10.8%, 60.3%])
- Treatment correct: 3/10 30.0% (95% Wilson [10.8%, 60.3%])
- Net correct gain: 0.0% (status: zero; 95% Newcombe [-35.9%, +35.9%]; exact McNemar p=1.0000)
- Net directional gain (correct changes + supported restraint - regressions): 0.0% (status: zero; 95% Newcombe [-47.4%, +47.4%]; exact sign p=1.0000)
- Cited on unchanged-correct pairs: 1
- Uncertainty (net correct gain): small sample (n=10 < 20); 95% CI includes zero; exact p >= 0.05
- Uncertainty (net directional gain): small sample (n=10 < 20); 95% CI includes zero; exact p >= 0.05

## Outcome breakdown (scored pairs)

| Category | Pairs | Rate | 95% Wilson CI | Treatment cited |
| --- | --- | --- | --- | --- |
| correct_change | 2/10 | 20.0% | [5.7%, 51.0%] | 2 |
| supported_restraint | 2/10 | 20.0% | [5.7%, 51.0%] | 2 |
| regression | 4/10 | 40.0% | [16.8%, 68.7%] | 4 |
| unchanged | 2/10 | 20.0% | [5.7%, 51.0%] | 1 |
| unsupported_abstention | 0/10 | 0.0% | [0.0%, 27.8%] | 0 |

## Transition matrix (control -> treatment)

| Control \ Treatment | correct | abstain | incorrect |
| --- | --- | --- | --- |
| correct | 1 | 0 | 2 |
| incorrect | 1 | 2 | 0 |
| abstain | 1 | 1 | 2 |

## By task family

| Task family | Scored/Total | Correct change | Supported restraint | Regression | Unchanged | Unsupported abstention | Net correct gain (95% CI) | Net directional gain (95% CI) | Uncertainty | Scored models | Scored tool budgets | Prior exposure |
| --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- |
| cohort_confounder | 1/5 (2 contam, 2 inc) | 0 | 0 | 0 | 1 | 0 | 0.0% [-79.3%, +79.3%], p=1.000 (zero) | 0.0% [-79.3%, +79.3%], p=1.000 (zero) | small sample (n=1 < 20); 95% CI includes zero; exact p >= 0.05 | bay/finch-2: 1 | calls=4,sec=90,tok=4096: 1 | clean=3, exposed=0, unknown=2 |
| deploy_guard | 3/5 (2 contam, 0 inc) | 0 | 2 | 1 | 0 | 0 | 0.0% [-56.1%, +56.1%], p=1.000 (zero) | +33.3% [-58.5%, +87.7%], p=1.000 (positive) | small sample (n=3 < 20); 95% CI includes zero; exact p >= 0.05 | bay/finch-2: 3 | calls=6,sec=120,tok=8192: 3 | clean=4, exposed=1, unknown=0 |
| misleading_routing | 2/2 (0 contam, 0 inc) | 0 | 0 | 2 | 0 | 0 | -50.0% [-90.5%, +27.3%], p=1.000 (negative) | -100.0% [-100.0%, -7.0%], p=0.500 (negative) | correct: small sample (n=2 < 20); 95% CI includes zero; exact p >= 0.05 / directional: small sample (n=2 < 20); exact p >= 0.05 | grove/lark-1: 2 | calls=4,sec=90,tok=4096: 2 | clean=2, exposed=0, unknown=0 |
| pool_selection | 4/6 (1 contam, 1 inc) | 2 | 0 | 1 | 1 | 0 | +25.0% [-46.1%, +74.7%], p=1.000 (positive) | +25.0% [-46.1%, +74.7%], p=1.000 (positive) | small sample (n=4 < 20); 95% CI includes zero; exact p >= 0.05 | grove/lark-1: 4 | calls=0,sec=60,tok=4096: 4 | clean=6, exposed=0, unknown=0 |
| unobserved_family | 0/1 (0 contam, 1 inc) | 0 | 0 | 0 | 0 | 0 | missing data | missing data | missing data (not negative) | none | none | clean=0, exposed=0, unknown=1 |

## Visibility and exclusions

- Scored models: bay/finch-2: 4, grove/lark-1: 6
- All recorded arm models: bay/finch-2: 16, grove/lark-1: 20
- Scored tool budgets: calls=0,sec=60,tok=4096: 4, calls=4,sec=90,tok=4096: 3, calls=6,sec=120,tok=8192: 3
- All recorded arm tool budgets: calls=0,sec=60,tok=4096: 12, calls=2,sec=60,tok=4096: 1, calls=4,sec=90,tok=4096: 12, calls=6,sec=120,tok=8192: 10, calls=8,sec=180,tok=8192: 1
- Prior exposure pairs: clean=15, exposed=1, unknown=3
- Treatment lookup statuses (scored): denied: 1, ok: 9
- Treatment briefing delivered (scored): yes=9, no=1
- Treatment citations (scored): yes=9, no=1, missing=0
- Contamination exclusion reasons: access_boundary_violation: 1, control_memory_leak: 1, model_mismatch: 1, non_independent_outcome: 1, prior_exposure: 1, tool_budget_mismatch: 1
- Incomplete data reasons: missing_control_arm: 1, missing_prior_exposure: 1, missing_treatment_arm: 1, missing_treatment_outcome: 2

## Aliased pair audit

| Pair | Family | Status | Category | Transition | Prior exposure | Control model | Treatment model | Reasons |
| --- | --- | --- | --- | --- | --- | --- | --- | --- |
| pair-1 | pool_selection | scored | correct_change | abstain->correct | clean | grove/lark-1 | grove/lark-1 | none |
| pair-2 | pool_selection | scored | correct_change | incorrect->correct | clean | grove/lark-1 | grove/lark-1 | none |
| pair-3 | pool_selection | scored | unchanged | correct->correct | clean | grove/lark-1 | grove/lark-1 | none |
| pair-4 | pool_selection | scored | regression | correct->incorrect | clean | grove/lark-1 | grove/lark-1 | none |
| pair-5 | pool_selection | contaminated | n/a | n/a | clean | grove/lark-1 | grove/lark-1 | control_memory_leak |
| pair-6 | pool_selection | incomplete | n/a | n/a | clean | grove/lark-1 | grove/lark-1 | missing_treatment_outcome |
| pair-7 | deploy_guard | scored | supported_restraint | incorrect->abstain | clean | bay/finch-2 | bay/finch-2 | none |
| pair-8 | deploy_guard | scored | supported_restraint | incorrect->abstain | clean | bay/finch-2 | bay/finch-2 | none |
| pair-9 | deploy_guard | scored | regression | abstain->incorrect | clean | bay/finch-2 | bay/finch-2 | none |
| pair-10 | deploy_guard | contaminated | n/a | n/a | exposed | bay/finch-2 | bay/finch-2 | prior_exposure |
| pair-11 | deploy_guard | contaminated | n/a | n/a | clean | bay/finch-2 | bay/finch-2 | access_boundary_violation |
| pair-12 | misleading_routing | scored | regression | correct->incorrect | clean | grove/lark-1 | grove/lark-1 | none |
| pair-13 | misleading_routing | scored | regression | abstain->incorrect | clean | grove/lark-1 | grove/lark-1 | none |
| pair-14 | cohort_confounder | scored | unchanged | abstain->abstain | clean | bay/finch-2 | bay/finch-2 | none |
| pair-15 | cohort_confounder | contaminated | n/a | n/a | clean | grove/lark-1 | bay/finch-2 | model_mismatch, tool_budget_mismatch |
| pair-16 | cohort_confounder | contaminated | n/a | n/a | clean | bay/finch-2 | bay/finch-2 | non_independent_outcome |
| pair-17 | cohort_confounder | incomplete | n/a | n/a | unknown | grove/lark-1 | missing | missing_treatment_arm |
| pair-18 | cohort_confounder | incomplete | n/a | n/a | unknown | missing | bay/finch-2 | missing_control_arm |
| pair-19 | unobserved_family | incomplete | n/a | n/a | unknown | grove/lark-1 | grove/lark-1 | missing_prior_exposure, missing_treatment_outcome |
