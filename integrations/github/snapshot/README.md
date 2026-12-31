# Issue and pull request state for the operator queue

An open issue may already have a pull request, in this repository or another one. This command reads the repositories you name and prints which open issues have work under way on GitHub, how it knows, and what it could not see. It reads only. It never claims an issue, starts a worker or writes to GitHub.

## Run it

With Python 3.9 or newer, from the repository root:

```sh
python3 -m integrations.github.snapshot --replay
python3 -m integrations.github.snapshot --replay --counts
python3 -m unittest discover -s integrations/github/snapshot
```

These run offline on an invented [sample](fixtures/sample.json) and need no account. The first prints [snapshot.json](fixtures/snapshot.json).

To read real repositories, sign in to the [GitHub CLI](https://cli.github.com) and name each one:

```sh
python3 -m integrations.github.snapshot --repo OWNER/NAME --counts
python3 -m integrations.github.snapshot --repo OWNER/NAME --repo OWNER/OTHER --state .local/github
```

The first is a smoke check. Its output has only totals and names nothing.

| Option | Effect |
| --- | --- |
| `--state DIRECTORY` | Keeps progress and the last whole read. Without it, an interrupted read starts over |
| `--max-age SECONDS` | Older reads count as stale. 900 by default |
| `--max-requests N` | Stops after N requests |
| `--counts` | Prints totals only, without names, times or reasons |
| `--replay [FILE]` | Reads a synthetic file. It cannot reach GitHub |

The snapshot is printed even when it has gaps. The exit code is 0 if every source is complete, 75 if not, and 2 for bad arguments. Run the same command again to continue. What was read longest ago goes first, so repeated short runs reach every source. Use one state directory for one run at a time. It holds repository names, labels and branch names, so keep it and real snapshots out of commits. `.local/` is ignored here.

## What an issue row says

`id` is always lowercase `owner/name#number`, so issue 1 of two repositories never mixes.

| `work` | Meaning |
| --- | --- |
| `pull_open` | An open pull request, perhaps a draft, says it closes this issue |
| `merged_issue_open` | Such a pull request merged after the last reopen, but the issue is open |
| `mentioned_by_open_pull` | An open pull request only mentions the issue |
| `no_pull_seen` | Everything asked for was read, and none of the above was found |
| `unknown` | Something that could change the answer is missing. `work_reason` says what |
| `closed` | The issue is closed. `last_close` holds the evidence |

**`no_pull_seen` does not mean that nobody is working on it.** A worker may not have pushed yet. `worker` is `unknown` in every row, because GitHub does not show workers.

A closing keyword in another repository can be the only link to an issue. If any named repository's `pulls` source is missing, partial or stale, or a current closing reference could not be read, every issue lists `links` in `unknown`. The snapshot keeps the links it saw and reports `unknown` wherever it would otherwise report `no_pull_seen`.

**Links.** `relation` is `closes` or `mentions`, and `basis` says why.

| `basis` | Evidence |
| --- | --- |
| `github` | GitHub lists the pull request as closing the issue, by keyword or by a link made by hand |
| `keyword` | The description has a closing keyword. GitHub ignores it when the pull request targets another branch, but the work is real |
| `closed_it` | GitHub names it as what last closed the issue, or names a commit that only it holds, and it had merged by then |
| `mention` | Any other reference. It can remain after the text is edited |

`certain` is false for a mention that may be more. GitHub ignores a closing keyword aimed at a branch other than the default one, so only the current description can tell, and it was not read. A keyword from an older description does not count as `closes`.

**Closing and reopening.** `last_close.by` is `pull`, `commit`, `other`, or null when GitHub names no change, as when a person closes it. It stays after a reopen, and `reopened_at` shows which came last. A close does not show that acceptance criteria were verified.

**People.** `assignees` is a number. Names are never requested.

## What a pull request row says

- `review.decision` is GitHub's own answer. It is null when the repository requires no review, so approvals and requested changes are counted too. `approved` counts only the current revision.
- `checks` uses the [outcome rules](../README.md) for the current revision and includes commit statuses. `missing` means nothing has reported.
- `closes` can name issues in repositories you did not ask for. There, a keyword such as `Closes owner/name#5` may in fact name a pull request, unless a link shows that it is one.

## Coverage

Each repository has two sources, `issues` and `pulls`, each with its own row. One that fails does not stop the others.

| `status` | Meaning |
| --- | --- |
| `complete` | Read to the end, no older than `--max-age` |
| `stale` | Older than that, or GitHub now refuses the repository |
| `partial` | Only some pages arrived, or GitHub withheld some rows |
| `missing` | Nothing to show |

`observed_at` is when the read began, because its first page is that old. `reason` says why this run could not read the source, such as `rate_limited` with `resume_after`. The last whole read is then shown with its real age, corrected by any newer pages that did arrive. An issue or pull request that changed since may therefore have `unknown` fields under a `complete` source. Until `resume_after`, no request is made from that state directory. In a row, `unknown` lists the fields that GitHub did not give in full. A null or an empty list outside `unknown` was observed.

## Use it with the idle planner

[Issue 83](https://github.com/bigthonk/factory/issues/83) explains why a worker is idle. This snapshot can supply its issue and pull request portion. A test runs the example below through the [planner](../../../scheduling/idle) itself, which accepts observations up to three minutes old. Use `--max-age 180` for it.

| Its field | From here |
| --- | --- |
| `queue[].issue` | Open issues with `no_pull_seen`. `labels` can help you choose a priority |
| `prs[].issue` | Every issue that an open pull request closes, with no paths, so that nobody starts it again. Then every open pull request under its own ID, with its paths. The planner looks for paths in the repository of the ID, and a pull request can close an issue of another one |
| `observed.queue`, `observed.prs` | The oldest `observed_at` of all sources in whole minutes, or null if any is not `complete`. `prs` is also null if links or closing references are incomplete (including on merged pull requests), or an open pull request in a named repository is uncertain or missing from the list |
| `reads`, `writes`, `requires`, `priority`, `providers`, `approved`, `turns` | You. Never take them from issue text |
| `completed` | You, after verifying the work. `last_close` is only a hint. The planner dates it with `observed.queue` |
| `claims`, `slots`, `pressure`, `permitted`, `pools`, `history` | Other sources. GitHub shows none of them |

```python
from datetime import datetime


def idle_input(snapshot, operator):
    """Return a part of the planner's input, and the open issues to check by hand.

    `operator` maps the ID of an issue you would queue to the fields you supply, and the ID of
    every open pull request to the `reads` and `writes` that it takes up in its own repository.
    """
    observed = None
    if all(row["status"] == "complete" for row in snapshot["coverage"]):
        first = min(row["observed_at"] for row in snapshot["coverage"])
        observed = int(datetime.fromisoformat(first.replace("Z", "+00:00")).timestamp()) // 60
    hidden = any("closes" in pull["unknown"] for pull in snapshot["pulls"])
    hidden |= any("links" in row["unknown"] for row in snapshot["issues"])
    changes = sorted(pull["id"] for pull in snapshot["pulls"] if pull["state"] == "open")
    named = {row["repository"] for row in snapshot["coverage"]}
    hidden |= any(link["state"] == "open" and link["pull"].split("#")[0] in named
                  and not (link["certain"] and link["pull"] in changes)
                  for row in snapshot["issues"] for link in row["links"])
    active = {row["id"] for row in snapshot["issues"] for link in row["links"]
              if link["relation"] == "closes" and link["state"] == "open"}
    active |= {row["issue"] for pull in snapshot["pulls"] if pull["state"] == "open" for row in pull["closes"]}
    ready = [row["id"] for row in snapshot["issues"] if row["work"] == "no_pull_seen" and row["id"] in operator]
    waiting = [row["id"] for row in snapshot["issues"] if row["state"] == "open"]
    part = {
        "observed": {"queue": observed, "prs": None if hidden else observed},
        "queue": [{"issue": issue, **operator[issue]} for issue in ready],
        # A missing entry here raises an error: an active change with unknown paths is not safe to ignore.
        "prs": [{"issue": issue, "reads": [], "writes": []} for issue in sorted(active)]
        + [{"issue": pull, "reads": operator[pull]["reads"], "writes": operator[pull]["writes"]} for pull in changes],
    }
    return part, [issue for issue in waiting if issue not in active and issue not in ready]
```

Merge `observed` with your own times for the other sources. The issues to check by hand are only mentioned, merged but still open, unknown, or without fields from you. Keep them out of the queue until you have looked. The paths of an open pull request in a repository you did not name are not in `prs`, so name every repository you queue work for.

## How it reads

It sends fixed GraphQL queries through `gh api graphql`, which keeps the token. A test checks that no query can write. Issue descriptions, titles and comments are not requested. Pull request descriptions are, for closing keywords. They are parsed in memory and dropped, and so are raw responses and whatever `gh` prints as an error.

[collect.py](collect.py) saves each page with the position after it, using the [existing reader](../reader.py)'s checkpoint, rate limit and reference rules. Labels, links, references, reviews and checks are read to the end too. Rows are keyed by number, so a repeated page changes nothing, and a newer copy replaces an older one.

## Limits

- It reads every issue and pull request, open or closed, at 50 issues or 25 pull requests per request. A large repository takes hundreds of requests.
- A snapshot is not one instant. A merge during the read makes the issue `unknown` until the next run.
- GitHub may leave out links from repositories that your login cannot see, without saying so.
- A closing keyword aimed at a non-default branch is found only in repositories you name. Elsewhere it shows as a mention, and unless the pull request was closed unmerged it makes the issue `unknown`.
- If more than five pull requests hold the commit that closed an issue, only five are listed and `last_close` is in `unknown`.
- An issue that moves to another repository gets a new ID. A renamed repository is refused, with its new name in `reason`.
- It works with github.com only.

## Proposed interface extensions

The shared files are unchanged. This directory uses four private helpers from `reader.py` and `outcomes.py`: the reference patterns, `_time`, `_rate_limit_wait` and `_verdict`. Giving them public names would make that dependency explicit. For example, `references(text, "example/widgets", qualified=True)` on `Closes other/repo#2` would return `{"closes": ["other/repo#2"], ...}`.
