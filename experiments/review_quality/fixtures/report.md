# Reviewer comparison

Data: synthetic. This report does not choose a reviewer or approve a change.

## Same cases on every arm

Cases: case-01, case-02, case-03, case-04, case-05, case-06, case-08

| Group | Arm | Cases scored | Blockers missed | Should-fix missed | False positives | Controls with a false positive | Repeats |
| --- | --- | --- | --- | --- | --- | --- | --- |
| all | codex | 7 of 7 | 0 of 6 | 0 of 1 | 1 | 1 of 2 | 5 |
| all | gemini | 7 of 7 | 2 of 6 | 1 of 1 | 2 | 1 of 2 | 2 |
| go | codex | 2 of 2 | 0 of 1 | 0 of 0 | 1 | 1 of 1 | 5 |
| go | gemini | 2 of 2 | 0 of 1 | 0 of 0 | 0 | 0 of 1 | 1 |
| python | codex | 2 of 2 | 0 of 2 | 0 of 0 | 0 | 0 of 1 | 0 |
| python | gemini | 2 of 2 | 1 of 2 | 0 of 0 | 1 | 1 of 1 | 0 |
| typescript | codex | 3 of 3 | 0 of 3 | 0 of 1 | 0 | 0 of 0 | 0 |
| typescript | gemini | 3 of 3 | 1 of 3 | 1 of 1 | 1 | 0 of 0 | 1 |
| high | codex | 3 of 3 | 0 of 4 | 0 of 0 | 0 | 0 of 0 | 1 |
| high | gemini | 3 of 3 | 1 of 4 | 0 of 0 | 0 | 0 of 0 | 1 |
| low | codex | 2 of 2 | 0 of 0 | 0 of 1 | 0 | 0 of 1 | 0 |
| low | gemini | 2 of 2 | 0 of 0 | 1 of 1 | 1 | 1 of 1 | 0 |
| medium | codex | 2 of 2 | 0 of 2 | 0 of 0 | 1 | 1 of 1 | 4 |
| medium | gemini | 2 of 2 | 1 of 2 | 0 of 0 | 1 | 0 of 1 | 1 |

| Group | Arm | Defects caught | Review minutes | Caught per review minute | Adjudication minutes | Caught per minute of both | Median turnaround | Revisions unanswered | Estimated cents | Billed cents |
| --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- |
| all | codex | 7 | 89 | 0.079 | 25 | 0.061 | 10 | 0 | 266 | unknown |
| all | gemini | 4 | 32 | 0.125 | 12 | 0.091 | 4.5 | 1 | 67 | unknown |
| go | codex | 1 | 37 | 0.027 | 14 | 0.020 | 8 | 0 | 112 | unknown |
| go | gemini | 1 | 11 | 0.091 | 2 | 0.077 | 5 | 1 | 23 | unknown |
| python | codex | 2 | 20 | 0.100 | 4 | 0.083 | 13 | 0 | 57 | unknown |
| python | gemini | 1 | 8 | 0.125 | 5 | 0.077 | 5.5 | 0 | 15 | unknown |
| typescript | codex | 4 | 32 | 0.125 | 7 | 0.103 | 10.5 | 0 | 97 | unknown |
| typescript | gemini | 2 | 13 | 0.154 | 5 | 0.111 | 4.5 | 0 | 29 | unknown |
| high | codex | 4 | 41 | 0.098 | 9 | 0.080 | 12.5 | 0 | 124 | unknown |
| high | gemini | 3 | 19 | 0.158 | 6 | 0.120 | 7 | 1 | 38 | unknown |
| low | codex | 1 | 11 | 0.091 | 1 | 0.083 | 7.5 | 0 | 29 | unknown |
| low | gemini | 0 | 4 | 0.000 | 4 | 0.000 | 3 | 0 | 8 | unknown |
| medium | codex | 2 | 37 | 0.054 | 15 | 0.038 | 10 | 0 | 113 | unknown |
| medium | gemini | 1 | 9 | 0.111 | 2 | 0.091 | 4 | 0 | 21 | unknown |

## Every scored case

The arms cover different cases here, so do not compare them.

| Group | Arm | Cases scored | Blockers missed | Should-fix missed | False positives | Controls with a false positive | Repeats |
| --- | --- | --- | --- | --- | --- | --- | --- |
| all | codex | 8 of 10 | 0 of 7 | 0 of 1 | 1 | 1 of 2 | 5 |
| all | gemini | 8 of 10 | 2 of 6 | 1 of 2 | 2 | 1 of 2 | 2 |

| Group | Arm | Defects caught | Review minutes | Caught per review minute | Adjudication minutes | Caught per minute of both | Median turnaround | Revisions unanswered | Estimated cents | Billed cents |
| --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- |
| all | codex | 8 | 96 | 0.083 | 27 | 0.065 | 9.5 | 2 | 286 | unknown |
| all | gemini | 5 | 35 | 0.143 | 13 | 0.104 | 4 | 3 | 67 (9 of 10 known) | unknown |

## Trials

| Case | Arm | Language | Risk | Caught | Missed | Router recommends | Not scored because |
| --- | --- | --- | --- | --- | --- | --- | --- |
| case-01 | codex | python | high | negative-amount, unknown-target | - | fix | - |
| case-01 | gemini | python | high | negative-amount | unknown-target | fix | - |
| case-02 | codex | python | low | - | - | operator decision | - |
| case-02 | gemini | python | low | - | - | fix | - |
| case-03 | codex | typescript | high | member-deletes | - | fix | - |
| case-03 | gemini | typescript | high | member-deletes | - | fix | - |
| case-04 | codex | typescript | medium | item-cap, partial-list | - | fix | - |
| case-04 | gemini | typescript | medium | item-cap | partial-list | fix | - |
| case-05 | codex | go | high | unlocked-write | - | fix | - |
| case-05 | gemini | go | high | unlocked-write | - | fix | - |
| case-06 | codex | go | medium | - | - | operator decision | - |
| case-06 | gemini | go | medium | - | - | operator decision | - |
| case-07 | codex | python | medium | missing-last-day | - | fix | - |
| case-07 | gemini | python | medium | - | - | operator decision | unavailable; non-independent fallback |
| case-08 | codex | typescript | low | one-too-long | - | fix | - |
| case-08 | gemini | typescript | low | - | one-too-long (underrated) | operator decision | - |
| case-09 | codex | go | low | - | - | fix | unavailable; independent fallback; not blind |
| case-09 | gemini | go | low | - | - | operator decision | non-independent reviewer; model mismatch |
| case-10 | codex | python | low | - | - | operator decision | non-independent reviewer |
| case-10 | gemini | python | low | text-order | - | fix | - |

## Flags

| Case | Arm | Event | Flag | Detail |
| --- | --- | --- | --- | --- |
| case-05 | gemini | e048 | stale review | reviewer-gemini reviewed r1, current is r2 |
| case-07 | gemini | e063 | unavailable | reviewer-gemini: quota_exhausted, 0 minutes lost |
| case-07 | gemini | e064 | non-independent fallback | reviewer-claude: same model family (claude), served by claude-example |
| case-07 | gemini | - | no independent review | the router recommends an operator decision, but no review of this revision was independent |
| case-09 | codex | e117 | unavailable | reviewer-codex: timeout, 15 minutes lost |
| case-09 | codex | e118 | independent fallback | reviewer-gemini stood in for reviewer-codex |
| case-09 | codex | e118 | not blind | reviewer-gemini had already seen this case: reviewed it on arm gemini |
| case-09 | gemini | e078 | non-independent reviewer | reviewer-gemini: same model family (claude), served by claude-example |
| case-09 | gemini | e078 | model mismatch | reviewer-gemini: asked for gemini-example, got claude-example |
| case-09 | gemini | - | no independent review | the router recommends an operator decision, but no review of this revision was independent |
| case-10 | codex | e122 | non-independent reviewer | reviewer-codex: same model family (codex), served by codex-example |
| case-10 | codex | - | no independent review | the router recommends an operator decision, but no review of this revision was independent |
