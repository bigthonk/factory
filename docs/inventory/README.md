# Inventory an existing installation

Before Factory replaces any part of a running installation, its operator needs to know what that part really does. This directory has a worksheet for recording it, a completed fictional example, and a small tool that checks a worksheet and prints a version with the private text left out.

| File | Use |
| --- | --- |
| [worksheet.md](worksheet.md) | Blank worksheet with 25 transitions across intake, claims, worktrees, provider choice, retry, review, merge and recovery |
| [example.md](example.md) | The worksheet filled in for Lantern, an invented installation with a stalled worker and a stacked change |
| [compare.md](compare.md) | Checklist for comparing real behavior in private |
| [example-export.json](example-export.json) | The redacted export of the example |
| [example-events.jsonl](example-events.jsonl) | The synthetic events cited by the example |

## Try the example

With Python 3.9 or newer, run these from the repository root. They read local files, need no account and make no network requests.

```sh
python3 docs/inventory/inventory.py check
python3 docs/inventory/inventory.py export
python3 -m unittest discover -s docs/inventory
```

`check` prints a finding for the owner and the action of each transition. In the example, the scheduler closes L-3 before its work reaches the default branch.

```text
merge.complete       matches          differs
```

The right component did the job, but it did not do what the policy says.

## Record your own

The repository ignores `.local/`, so a copy there stays out of ordinary commits. These commands also keep other accounts on the computer from reading it, and they leave an existing copy as it is.

```sh
mkdir -p .local &&
chmod 700 .local &&
{ test -e .local/inventory.md || cp docs/inventory/worksheet.md .local/inventory.md; } &&
chmod 600 .local/inventory.md &&
python3 docs/inventory/inventory.py check .local/inventory.md
```

Fill in the copy by hand from records you already have. The tool never connects to your installation. When it rejects a worksheet, the message names a line and a rule without quoting what you wrote.

## Read the findings

| Finding | Meaning |
| --- | --- |
| `matches` | Every observation has the same listed answer as the policy |
| `differs` | No observation has the policy's answer |
| `mixed` | Some observations have the policy's answer and others do not |
| `partly observed` | Nothing disagrees, but at least one observation is unknown |
| `unwritten` | It happens, and no policy covers it |
| `not observed` | There may be a policy, but nothing shows what happens |
| `policy unknown` | It happens, and nobody has checked the policy |
| `unknown` | Neither side is known |
| `compare by hand` | Both sides say `other`, so read the notes |

A match covers only the tasks and window you recorded, and it compares only the listed answers. If policy allows three attempts and the scheduler stops after five, both rows say `attempt limit` and the finding is `matches`. Compare limits, timing and exceptions yourself. The tool checks that you cited a record, but only you can judge whether the record supports the answer.

## What the redacted export contains

The export copies listed answers and drops everything else. It does not search for secrets to remove.

| Included | Left out |
| --- | --- |
| Whether the data is real or fictional | Installation name, window and task names |
| Transition IDs | Notes and open questions |
| Owner roles and actions from the published lists | Evidence IDs, descriptions and locations |
| Kinds of evidence cited | Dates, durations and how often each behavior was seen |
| Findings | Any other text in the file |

The lists come from `worksheet.md` in this checkout. An answer that is not on them is rejected instead of exported.

The result can still be sensitive. For example, it may say that nothing stops a stalled worker from writing. Read it before sharing and keep a real installation's export out of public issues and pull requests unless its operator has decided to publish it.

## Proposed extensions

These are local proposals. Nothing outside this directory depends on them.

**Export format.** `factory-inventory-draft-1` is the JSON shown in `example-export.json`. The name should change if the transitions or allowed answers change.

**Events.** The example needs more than the starter replay records. It keeps `id`, `issue`, `minute` and `kind`, then adds `actor`, `by`, `attempt`, `client`, `expires`, `model`, `choice_rule`, `worktree`, `base`, `change`, `revision`, `into`, `needs`, `override`, `fixes`, `result`, `claim`, `inherits` and `approval` where they apply. It also adds event kinds, so `examples/replay/replay.py` does not accept this file. For example, this event shows a stacked change merging into its prerequisite instead of the default branch.

```json
{"id":"e25","minute":58,"issue":"L-3","kind":"merged","actor":"person","change":"C-3","revision":"c3r1","into":"C-2","result":"c2r3"}
```

A consumer should count L-3 as landed at minute 70, when C-2 merges into `main`.
