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

The first command writes `dashboard/delivery/.local/index.html`, which git ignores, and prints its path. Open it in a browser. The second prints nothing, because the page matches the [published one](fixtures/dashboard.html) byte for byte. Expect 82 tests in `dashboard/delivery` (58 for this page and 24 for the drill-down below) and 4 in `examples/replay`, both `OK`. The page has no scripts and loads nothing.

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

---

# Delivery drill-down: landed work vs verified acceptance

A high merge count alone does not establish which product outcomes survived verification. The drill-down extends `dashboard/delivery/` without changing the throughput-and-cost report above: it reads the existing JSON outputs of [metrics/verified](../../metrics/verified/README.md) and (optionally) [metrics/scorecard](../../metrics/scorecard/README.md), reconciles all totals against both source reports, and writes linked offline static HTML pages by cohort.

All bundled drill-down fixtures (`fixtures/drilldown_verified.json`, `fixtures/drilldown_scorecard.json`, `fixtures/drilldown_events.jsonl`) are **synthetic**.

## Run it from the existing workflow

From the repository root, run the bundled synthetic example:

```sh
python3 -m dashboard.delivery.drilldown
python3 -m unittest discover -s dashboard/delivery
python3 -m unittest discover -s examples/replay
```

The first command writes linked static HTML pages to `dashboard/delivery/.local/drilldown/` (git-ignored) and prints the path to `index.html`. Open it in a browser. The pages have no scripts and load no external files.

To use outputs from your own workflow runs without changing any upstream schema (shown here with concrete synthetic fixture paths that run directly in POSIX `sh`):

```sh
mkdir -p dashboard/delivery/.local
python3 -m metrics.verified.report \
  --outcomes metrics/verified/fixtures/outcomes.jsonl \
  --log metrics/verified/fixtures/log.jsonl \
  --format json > dashboard/delivery/.local/verified.json
python3 metrics/scorecard/scorecard.py \
  dashboard/delivery/fixtures/drilldown_events.jsonl \
  --as-of 26460 --format json > dashboard/delivery/.local/scorecard.json
python3 -m dashboard.delivery.drilldown \
  --verified dashboard/delivery/.local/verified.json \
  --scorecard dashboard/delivery/.local/scorecard.json \
  --out dashboard/delivery/.local/drilldown
```

Useful options:

- `--cohort ID`: select a specific cohort view (for example `all`, `example/widgets`, or `2026-01-12/example/gadgets`). Unknown cohorts exit with status 2 and write no files.
- `--no-scorecard`: omit the scorecard report to inspect sparse verified-only output. A custom `--verified` input alone also uses this mode. Scorecard columns stay explicitly marked as missing rather than zero.
- `--note TEXT`: override the source banner at the top of the page. The all-synthetic banner is used only when every supplied input is a bundled fixture (with a verified-only synthetic banner for `--no-scorecard`); mixing a custom report with a bundled fixture displays a mixed-source warning.

## What the drill-down separates

For the selected cohort (`All cohorts`, a single repository, or a `(week, repository)` weekly cohort), the page separates five outcomes and links displayed counts (headline counts, summary cards, observation rows, first-check and intervention summaries, weekly cohort overview cells, and verified/drill-down/scorecard issue counts in reconciliation) to specific PR or issue buckets and to **deduplicated issue rows** (each unique issue appears once):

| Category | Meaning |
| --- | --- |
| **Merged work** | Landed pull requests on the default branch (`merged_pulls` with `landing == "landed"`), kept separate from deduplicated landed issues, confirmed off-default merges (`landing == "not_on_default"`), and uncertain landing states (`landing == "unknown"`). Multiple PRs for one issue link to the same issue row. |
| **Verified accepted** | Deduplicated issues with standing acceptance evidence whose named PRs reached the default branch, counted once in the week of first acceptance. Partitioned into **clean**, **still in observation**, **regressed in 7 days (complete windows)** and **unclear observation**. |
| **Still in observation** | Accepted issues whose 7-day window is not complete, explicitly preserving both watch coverage and regression status: **still running** (`ends_at > as_of`), **unwatched past window end** (`ends_at <= as_of` while `observed_through` does not reach `ends_at`), and **pending — already regressed** (further distinguished as running vs unwatched past end). None of these is ever counted as clean. |
| **Reopened & 7-day regressions** | Deduplicated issues reopened inside the 7-day window (matching `issues_by_regression.reopened`), shown alongside reverts, follow-up fixes and regressions recorded after 7 days. Whenever any window is pending or unclear, recorded counts are explicitly qualified as incomplete observation rather than a clean zero. |
| **Unverified work** | Issues whose work landed without standing acceptance evidence (`state == "unverified"`), shown alongside unclear landings and not-landed/off-default issues. |

## Missing data vs negative results

- An **unfinished** or **unwatched** observation window is never labeled clean or zero regressions, and a verified JSON claiming a `clean`, `regressed`, or `unclear` window without watch coverage through `ends_at` (or with `window_days != 7`, future timestamps, or invalid accepted-PR references) is rejected with exit status 2.
- Window `loose_ends` are surfaced on pending, regressed, and unclear issues alike so unexplained GitHub evidence is never hidden while a window is still pending.
- Merged pull requests with `landing == "unknown"` are shown in their own unknown-landing category and are never counted as confirmed off-default (`not_on_default`).
- Scorecard `verified_off_default` (an accepted event without confirmed default-branch landing) is kept separate from verified confirmed off-default merges (`not_on_default` / `merged_elsewhere`) and from scorecard `changes.landed_elsewhere`.
- Missing `first_check`, missing `interventions`, or an absent scorecard report is shown as **Unknown / missing**, never as `failed` or `0`.
- On weekly cohorts, `metrics/verified` JSON does not assign a UTC week to unverified, unclear or not-landed issues. Rather than showing `0`, the weekly view marks weekly unverified issues as **Unknown (undated)** whenever the repository has undated unverified work or the week has unverified/unlinked landed PRs, and links to the repository's undated issue rows or to the unattributed PRs when there are no such rows.
- Cross-report reconciliation checks actual joined issue coverage first and separates covered-issue disagreements from missing scorecard coverage, distinguishing `Reconciled` (100% scorecard coverage in scope with exact issue-set match), `Recorded sets match` (recorded reopen sets match across differing observation horizons), `Incomplete observation` (pending or unclear windows remain so zero or equal recorded reopens are not a final match), `Partial coverage` (covered issues agree while uncovered verified issues remain), `Verified reconciled` (verified-only dimension), `Explained difference` (covered issue sets diverge or scorecard-only issues exist), `Incomparable measure` (e.g., 18 verified landed PRs vs 13 scorecard changes on default), `Cohort scope limit`, and `Missing source` (including absent or disjoint scorecard coverage with zero joined issues).

## Keyboard navigation and access boundaries

- **Keyboard**: Zero JavaScript. The first Tab stop skips to `#main`. Cohort navigation uses `aria-current="page"`. Every displayed issue/PR count (including constituent counts in reconciliation, observation, quality, summary cards, headline, and weekly overview tables) links to its own focusable bucket or PR sub-section heading (`tabindex="-1"`), every bucket links to deduplicated `<details><summary id="issue-...">` rows, and Enter or Space toggles issue details. High-contrast `:focus-visible` and `:target` styling work in both light and dark modes.
- **Access boundaries**: Read-only and completely offline (`default-src 'none'; style-src 'unsafe-inline'; base-uri 'none'; form-action 'none'`). Refuses private URLs (`://`) in repository, issue or evidence identifiers; refuses `--out` if any directory component of `--out` (existing or nested) is a symlink; refuses to overwrite any pre-existing page (including `dashboard/delivery/.local/index.html` from the throughput dashboard, symlinks, or user-edited pages) unless it matches an unmodified generated file digest in `.drilldown-manifest.json`; removes only unmodified stale generated pages (`index.html` / `view-*.html`) when rebuilding a smaller site while preserving unrelated or edited files; and exits with status 2 without writing partial files on malformed or contradictory JSON. Use a dedicated output directory you control. The local manifest is trusted for rebuilds and is not an authentication mechanism. The dashboard grants no merge or acceptance authority. Do not publish pages built from private repository data.

## Limitations

- `metrics/verified` JSON does not carry issue numbers on `merged_pulls` for unverified, rework-revert, uncertain-link or unlinked PRs; the drill-down only links a PR to an issue when `verified` explicitly names it in `issue.pulls` or `issue.regressions`.
- Weekly totals follow the verified report and count default-branch landings by week. Each weekly page also shows repository-wide off-default and unknown-landing PRs, plus undated unclear issues, as context. These rows may appear on several pages. Use the repository view to count them once.
- `metrics/scorecard` uses relative integer minutes rather than UTC timestamps, so scorecard totals reconcile on the `All cohorts` and repository views rather than on weekly cohort pages.
- `metrics/scorecard` JSON omits per-change rows, so `validate_scorecard` verifies the component sum of `summary.changes` (`on_default + landed_elsewhere + not_landed == total`) and reconstructs all issue-level summary blocks (`outcomes`, `first_check`, `retries`, `interventions`, `queue_time`, `active_time`, `review_delay`, `cost`) from `issues`.
- Issue matching across `verified` and `scorecard` requires scorecard issue names in `repository#number` format. Unmatched scorecard issues (such as generic `A..G` names) are preserved and reconciled under `Scorecard-only issues` rather than guessed or dropped.
- The drill-down validates internal reconciliation, temporal cutoffs, 7-day window consistency, non-accepted row invariants, and accepted-PR references of its JSON inputs, and trusts the upstream evidence rules of `metrics/verified` and `metrics/scorecard`.
