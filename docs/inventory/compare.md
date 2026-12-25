# Compare actual behavior in private

Use this checklist after filling in a [worksheet](worksheet.md). The operator does this work with records they already hold. Contributors never need access to the installation, and nobody needs to change it.

## Prepare

- [ ] Keep the worksheet and its evidence where only the operator can read them.
- [ ] Work from saved logs, exported records and listings. Do not give this tool or a contributor any production credentials.
- [ ] Choose the observation window and tasks before looking at outcomes. Include a stalled or retried task and a stacked change if there was one.
- [ ] Write the Intended rows first, from policy and settings.

## Compare policy with behavior

- [ ] Fill in the Observed rows from records. Leave `unknown` where a record is missing, even if you are fairly sure.
- [ ] Check that each record shows the answer itself. A client's name does not show the rule that chose it, and a merge does not show who allowed it.
- [ ] Add another Observed row when two tasks behaved differently.
- [ ] Run `check` and read every finding.
- [ ] For each `matches`, compare the details that the listed answers leave out, such as limits, timing and exceptions. If they disagree, say so in Notes and treat it as a difference.
- [ ] For each `differs` or `mixed`, decide whether the policy or the behavior is wrong. Record the decision in Notes. Leave the Observed rows as they are.
- [ ] For each `unwritten`, decide whether people rely on the behavior.
- [ ] For each `policy unknown`, look for the policy and ask whoever would own it. Change the Intended row to the answer, or to `no policy` once you have looked.
- [ ] For each `compare by hand`, read the two explanations in Notes and record whether they describe the same behavior.
- [ ] For each `unknown`, `not observed` or `partly observed`, write a way to settle it with fictional inputs in a disposable project. Never provoke a failure in production to fill in a cell.

## Compare with a replacement

- [ ] Recreate each behavior with fictional inputs. The replacement never needs the real records.
- [ ] Give the replacement its own worksheet, with the same Intended rows and `Basis` set to `fictional`.
- [ ] Fill in its Observed rows from the replayed or simulated run.
- [ ] Compare the two runs task by task before looking at any export. For each fictional task and transition, check the owner, the action and the record behind it. The export merges tasks, so it cannot show that two of them swapped behavior.
- [ ] Export both worksheets and compare them with the commands below. The `basis` line will differ. Explain every other difference.
- [ ] Compare the private notes as well. The export leaves out timing, limits and the meaning of `other`.
- [ ] Do not replace a component while its owner or action is unknown for a transition it handles. Trace that transition first, or have the operator accept the gap in writing.

These commands run from the repository root. They expect the private `.local/` directory from the [README](README.md), with the replacement's worksheet saved there as `replacement.md`. Git ignores everything in it.

```sh
(
  stage=$(mktemp -d .local/compare.XXXXXX) || exit 1
  trap 'rm -rf "$stage"' EXIT
  umask 077
  python3 docs/inventory/inventory.py export .local/inventory.md > "$stage/old.json" &&
  python3 docs/inventory/inventory.py export .local/replacement.md > "$stage/new.json" &&
  mv -f "$stage/old.json" "$stage/new.json" .local/ &&
  diff .local/old.json .local/new.json
)
```

Both exports go to a new private directory first. If either one fails, the commands print its error, compare nothing and leave any earlier `old.json` and `new.json` as they were. Fix the worksheet and run them again before reading those files. The exit status is 0 only when both exports succeeded and are identical.

## Share

- [ ] Share the output of `export` only. Keep the worksheet, screenshots and terminal logs private.
- [ ] Read the whole export first. It can reveal a weak control even though it contains no names.
- [ ] Have the operator decide who may see it.
- [ ] Describe any problem you report publicly with an invented example that reproduces it.
