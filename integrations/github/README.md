# GitHub outcomes

This adapter answers one question from recorded GitHub data. Which issues reached the default branch, through which pull request, and how sure are we?

It is a **simulation on synthetic data**. The [sample](fixtures/sample.json) is invented. There is no live transport, so nothing here connects to GitHub, needs a token or changes a ticket.

## Run it

With Python 3.9 or newer, from the repository root:

```sh
python3 integrations/github/run.py
python3 integrations/github/run.py --faults
python3 -m unittest discover -s integrations/github
```

`--faults` serves every page twice, hits two rate limits and loses the connection twice. Each time it starts again from the file on disk, and it prints the same result as the clean read. The clock is simulated, so it does not wait.

To restart by hand, stop a read after five requests and run it again:

```sh
python3 integrations/github/run.py --state .local/github.json --stop-after 5
python3 integrations/github/run.py --state .local/github.json
```

The first command exits with status 75 and prints no outcomes, because the read is not whole.

## Issue status

| Status | Meaning |
| --- | --- |
| `landed` | A `confirmed` or `stated` pull request reached the default branch, after the last reopen if there was one |
| `reopened` | It landed, was reopened, and nothing has landed since, even if a new pull request is open |
| `merged_elsewhere` | Merged, but the merge commit was not found on the default branch, and nothing suggests the work arrived another way |
| `in_progress` | The issue and a `confirmed` or `stated` pull request are open |
| `open` | No `confirmed` or `stated` pull request is open or merged |
| `closed_without_landing` | Closed with no sign of a landing |
| `unknown` | The evidence is missing or conflicts. `reason` says why |

Each issue is counted once, however many pull requests it took. `landed` does not mean the acceptance criteria were verified, and a passing check never changes a status.

**Stacked merges.** A pull request merged into another branch lands when a pull request that contains its merge commit lands. `landing.via` names that pull request. One merged into a branch that had already landed stays `not_on_default`.

**Times.** `landing.at` and `landed_at` are given only when no gap could hide an earlier landing. Otherwise they are null, and `landing.not_before` is the earliest time the evidence leaves open. Removing evidence can turn an answer into `unknown` or drop a time, but should never change it to a different answer. A randomized test checks this.

**Associations.** `confirmed` means GitHub closed the issue with a commit of that pull request. `stated` means its description has a closing keyword. `uncertain` means a plain mention, or a closing commit that several pull requests hold or might hold. An uncertain association never makes an issue `landed`. `unidentified_links` counts links made by hand, because GitHub's issue events do not name the other side. `unidentified_commits` lists closing commits not found in any pull request that was read.

A `stated` association also counts for a pull request into another branch. GitHub ignores the keyword there, so the issue can be `landed` while `github_state` is still `open`.

**Replaced pull requests.** `replaced_by` is `stated` when the newer description says "Replaces #N" or "Supersedes #N". It is `uncertain` when a later pull request only closes the same issue.

**Checks.** The verdict covers the head revision only. Green results for its other commits appear in `other_green_revisions` and do not count. Any conclusion other than success, neutral or skipped is a failure.

## How reading works

`sync` in [reader.py](reader.py) takes a transport with one method, `get(url)`, which returns a status, lowercase headers and a parsed body. It raises `Interrupted` if the response did not arrive whole.

- Each page is saved in one file replacement together with the position after it. Items are keyed by their GitHub ID, so a repeated page changes nothing.
- On a rate limit it saves the time to resume and returns. Called earlier than that, it makes no request.
- The previous snapshot stays in place until a new read is whole. If pages contradict each other or have an unexpected shape, the read stops with an error, and the next one starts from the first page.
- If checks, commit lists or branch history are refused, the read continues and the affected outcomes become `unknown`. A refused issue or pull request list stops it with an error.
- Only the fields used here are saved. People, titles and descriptions are not.

## Limits

- It reads check runs, not the older commit statuses, and does not know which checks a branch requires.
- It finds references with simple rules, not GitHub's own Markdown parser.
- GitHub often names no commit when it closes an issue, so expect `stated` more often than `confirmed`.
- It cannot see a head revision that a force push removed.
- A stacked merge that was later rebased has a new commit, so it can show as `merged_elsewhere`.
- It does not detect reverts. A reopened issue is the only sign of one.
- It rereads everything each time, with a request or more per pull request and per commit. It rewrites the whole checkpoint after every page. That suits a small repository.
- One process may use a checkpoint at a time.

## Proposed interface extension

Nothing shared changes here, and the adapter does not write [v1 events](../../contracts/events/README.md) yet. A first landing already fits v1, with the extra evidence in extension fields:

```json
{"version":1,"id":"x","seq":2,"issue":"3","attempt":"pr-13","kind":"landed","event_ms":360000,"revision":"head-13","x_via":"pr-12","x_association":"stated"}
```

A reopen does not fit, because `landed` ends an issue in v1. A later version could add this record:

```json
{"version":2,"id":"y","seq":3,"issue":"3","kind":"reopened","event_ms":540000}
```

Expected result: issue 3 counts once, and its state is `reopened` until a new attempt lands.
