# Verified throughput and cost

This page answers one question. When we spend more, do we get more verified issues, or only more waiting and rework? It joins three existing reports into one static HTML page, by period and by repository.

- [Accepted issues and regressions](../../metrics/verified/README.md) decides what counts as verified.
- The [stage timeline](../../metrics/timeline/README.md) times the waits.
- The [cost statement](../../metrics/economics/README.md) says what was charged.

All fixture data is **synthetic**. Everything runs offline with Python 3.9 or newer and nothing to install.

## Run it

From the repository root:

```sh
python3 -m dashboard.delivery.build
diff dashboard/delivery/.local/index.html dashboard/delivery/fixtures/dashboard.html
python3 -m unittest discover -s dashboard/delivery
python3 -m unittest discover -s examples/replay
```

The first command writes `dashboard/delivery/.local/index.html`, which git ignores, and prints its path. Open it in a browser. The second prints nothing, because the page matches the [published one](fixtures/dashboard.html) byte for byte. Expect 58 and 4 tests, both `OK`. The page has no scripts and loads nothing.

For your own data, pass `--settings` and `--out`. Invalid input exits with status 2 and writes no page. The page shows names from its input, so do not publish one built from real data.

## Settings

[delivery.json](fixtures/delivery.json) names the input files, with paths relative to itself. The files keep the formats of the three reports, so each of those tools can also read them alone.

| Field | Meaning |
| --- | --- |
| `note` | Where the data comes from. Shown at the top of the page |
| `as_of` | Leave out acceptance records written after this time |
| `minute_zero` | The UTC time of minute 0 in the event log |
| `events_through` | The event log is complete up to this time |
| `outcomes`, `log` | GitHub outcomes and acceptance records |
| `events`, `spans` | Event log and timed spans |
| `prices` | Dated API list prices |
| `periods` | UTC days from `start` up to but not including `end`, each with its own `ledger`, `usage` and `activity`. Set all three to null if there is no cost statement. |

Five rules join the files. None changes a shared format.

- The event log names an issue `repository#number`, such as `example/api#1`.
- Every repository in the event log or the acceptance records has GitHub outcomes read by `as_of`. Otherwise the tool stops, because the totals would leave its work out.
- An event minute is the UTC time since `minute_zero`, rounded down.
- An attempt has the same name in the event log and the cost files, and no two issues share it.
- A change name, such as `web-pull-21`, is used by one repository only.

## Definitions

**Verified issue.** An issue with recorded acceptance evidence whose accepted change reached the default branch. It counts once, in the period of its first acceptance, and stays there if it is reopened.

**Observed time.** The oldest GitHub read limits every period, because nothing later is known for all repositories. A period that ends after it is marked partial, and its rate uses only the observed days. An issue accepted later is listed and not counted.

**Billed spend.** Charges in the period from the cost statement, such as the period's share of a subscription, credits used and invoices. It covers all work, including work that was never verified, and it is not the cost of those particular issues. A repository gets the charges divided among its attempts. Charges that cannot be divided, or whose attempt is not in the event log, are shown under "No known repository". The total includes them. An amount marked "known" has a gap beside it, and the final figure could be higher or lower. If the statement does not cover exactly the observed time, its amounts are left out. A note marks shares that rest on an estimated session end.

**Verified issues per USD.** Verified issues divided by billed spend. It is unknown, with the reason, when any of these is true.

- There is no statement, or it does not cover exactly the observed time.
- The statement may be incomplete, for example because a bill has not arrived.
- Some charges are not in USD, or no USD was charged.
- For a repository, some charges have no known repository.

**Replacement value.** What the same tokens would cost at API list prices. Nobody paid it. It says "known" when a usage report has no value or a provider's usage was not measured for the whole period. It has its own column and never fills a gap in billed spend or changes the total. If the ledger divides a bill by `list_value`, list prices do decide how that bill is split between repositories, and so their rates.

**Waits.** Claim to acceptance runs from the first claim to the first acceptance. "Waiting" is the part held up by a wait, which the timeline calls critical waits. It is unknown when no time was recorded, when the event log is not complete up to the acceptance, and when the event for the verified acceptance cannot be picked out. For that, the event log and the acceptance records must show the same acceptances and reopens, in the same order, in that minute and the ones beside it. Issues timed only in part are counted beside it. Their figure could rise or fall, because a span that nobody recorded can change what held the issue up. Later rework does not change either figure. The median is the middle value, or the mean of the middle two. The p90 is the nearest rank, so with few issues it is the largest. Waits by cause include waits that held nothing up.

**Unresolved reviews.** Review requests with no answer in the event log when the period closed, for any issue. If a read falls inside a minute, events from that minute are left out. A request for a change that was later replaced stays unresolved until the log answers it.

**Quality and human time.** These follow the issues verified in a period, wherever they are now.

| Figure | Meaning |
| --- | --- |
| First check passed | Issues whose first check passed, out of those with a known first check |
| Regressed in 7 days | Issues reopened, reverted or fixed again within 168 hours, out of complete windows. Pending and unclear windows are printed beside it. A window stays pending until someone has watched all of it. |
| Retried before acceptance | Issues that needed another attempt after an earlier one ended |
| Recorded rework after acceptance | Issues with any later reopen, revert or follow-up fix, even after seven days. Issues are unclear when GitHub shows something the records do not explain, such as a linked pull request that landed later. |
| Human time | Recorded intervention minutes. A record of 0 minutes counts. No record is unknown. |

**Unknown and `–`.** Unknown means that it happened or may have happened and the inputs do not show it. `–` means there is nothing to measure, such as a pass rate with no verified issues. Neither is a zero.

## Fixture worked by hand

Three weeks and two repositories, read on 19 February 2026 at 00:00 UTC.

| Issue | Story | Verified | Claim to acceptance | Waiting |
| --- | --- | --- | --- | --- |
| `api#1` | Lands cleanly | 2 Feb | 210 min | 5+120+10 = 135 min |
| `web#1` | Fails its first check, waits for a person and is retried | 3 Feb | 660 min | 30+60+15+360+15 = 480 min |
| `api#2` | Reopened on 10 Feb and delivered again the same day | 5 Feb | 405 min | 10+240+15 = 265 min |
| `api#3` | Starts behind a quota limit | 10 Feb | 330 min | 120+5+120+10 = 255 min |
| `web#2` | Reviewed for a day. CI and merge were not timed. | 13 Feb | 1680 min | 1440 min, timed only in part |
| `web#3` | Review requested on 14 Feb and never answered | - | | |
| `api#4` | Lands in the partial week | 17 Feb | 155 min | 10+60+10 = 80 min |
| `web#4` | Lands with no acceptance record | - | | |

| Week of | Per day | Billed spend in USD | Per USD |
| --- | --- | --- | --- |
| 2 Feb | 3/7 = 0.429 | 90×7/30 + 6 + 8 + 4 = 39 | 3/39 = 0.0769 |
| 9 Feb | 2/7 = 0.286 | 21 + 4 + 8 = 33, and the CI bill is missing | unknown |
| 16 Feb, partial | 1/3 = 0.333 | 90×3/30 + 5 + 2 = 16 | 1/16 = 0.0625 |

- In the first week, waits of 135, 265 and 480 minutes have a median of 265 (4.4 h) and a p90 of 480 (8 h). The reopen of `api#2` falls in its seven-day window, so 1 of 3 regressed. Human time is 0+20+30 = 50 minutes.
- In the second week, `api#3` is clean and `web#2` is pending until 20 February, so 0 of 1 regressed. One usage report has no list price, so the known replacement value is 6+8+4.5 = 18.5 USD.
- In the partial week, a session of `web#3` has no recorded end. Nobody can say who used the machines and CI, so their 7 USD has no known repository. The total still has a rate and the repositories do not.
- `web#3` had waited 38 hours when the second week closed and 110 hours at the last read.

## Limits

- The page trusts its inputs and adds no evidence. The limits of the three reports apply.
- Evidence that arrives late changes past periods. Quote the read time with any figure.
- If the event log and the acceptance records both miss a reopen, and each misses the acceptance on a different side of it, they still seem to agree and a retry can go uncounted. When GitHub shows that reopen, the issue is listed as unclear.
- An issue can be verified in one period and paid for in an earlier one. Compare several periods before drawing a conclusion.
- The tool stops on an issue name without a repository, a repository without outcomes, or a change that lands twice. If only minutes or attempt names disagree, the waits or the repository are unknown and the page lists the record.
