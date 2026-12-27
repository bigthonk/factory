# Did the accepted finding survive later changes?

Run this synthetic replay from the repository root with Python 3.9+ and
the standard library. It runs offline and creates only temporary test data.

```sh
(set -e
export HOME="$(mktemp -d)" PYTHONNOUSERSITE=1
trap 'if test -f "$HOME/window.json"; then unlink "$HOME/window.json"; fi; rmdir "$HOME"' EXIT
python3 -m unittest discover -s examples/replay
python3 -m unittest discover -s integrations/exograph/outcomes
python3 -m unittest discover -s metrics/retention_window
python3 -m metrics.retention_window.demo > "$HOME/window.json"
python3 -m metrics.retention_window --project p0 --repository sample/pools --vault demo --input "$HOME/window.json"
)
```

The [original trial](../../integrations/exograph/outcomes/sample.json) kept
the large pool at slot 1. Four of six later checks are verified. Slot 2
still has the large pool. Slot 3 has no sample. At slot 4 the checker
confirmed removal. Slot 5 lacks a conclusive value. A correction explains
the medium pool at slot 6. The large pool returns at slot 7. The original
trial still says `retained=true` and `reverted=false`.

## Collect a private window

Use the generated JSON as a local input example. Work within one authorized
project, repository, vault and reader context per run. Supply the expected
scope independently on the command line. Authenticate sources, verify
current permissions and revocation before collection and use, and keep
inputs and reports private outside the checkout. Use opaque names only.
The tool cannot authenticate evidence, grant access or update a handoff.

* **revisions** is the trusted list of distinct default-branch revisions
  in ancestry order. Include every planned checkpoint, even when observation
  failed. Slots count from one. A claim's window runs from the slot after
  its original landing through the last planned slot. Neither issue-local
  minutes nor sample arrival order establishes ancestry.
* **originals** is a fixed inventory of claims. Each row holds an
  `outcome` (the complete frozen input to the existing
  [outcomes command](../../integrations/exograph/outcomes/README.md#did-a-finding-survive-review))
  and a one-based `trial` number. Retain the input at first acceptance.
  The printed summary and private audit export omit fields needed here.
  Each original needs a landing reference and an attributed action. The
  output's `claim` indexes this inventory and `slot` identifies the landing.
  The original stage results are copied unchanged. Only a verified retained
  original opens a window. Otherwise `window` is null.
* **samples** uses the same rows for subsequent issues. Supply a new frozen
  outcome for each applicable revision, preserving source order within
  each snapshot for tied events. Use the same versioned evidence, writer,
  artifact ID and expected value for an exact claim, all case sensitive.
  Issue, attempt and change may differ. The existing `assess` must verify
  the later trial's own acceptance, landed revision, attribution and
  independent check. Use an explicit observed value such as `absent` for
  confirmed removal. An edit can be replaced during review. Never invent
  an attributed edit to fill in a checkpoint. If a later change lacks a
  comparable trial, leave the slot unobserved.
* Optional **replacements** are explicit decisions from a trusted approval
  source. Bind each to the same project, repository, vault, writer, evidence,
  artifact and expected value, plus the original revision (`original`),
  later `revision`, new `value` and a distinct `correction` reference.
  Set `authorized` to true only with verified authorization. See the
  [synthetic decision](demo.py). Neither an approval alone nor a merge
  proves what happened to the artifact.

The command rejects mixed scopes, ambiguous originals, unlisted landing
revisions for tracked claims, conflicting verified values for one claim and
revision, conflicting decisions and malformed input with exit 2 and a fixed
diagnostic. Repeat deliveries of the same value or decision count once.
An inconclusive check cannot erase a verified value. After scope and input
validation, unrelated sample claims and planned observations at or before
the original are ignored. No input identifiers or artifact values are printed.

## Read the history

`first` gives the earliest confirmed slot for each event. Null means no
such observation. Check `verified`, `planned` and `gaps` before interpreting
a null. An `unknown` slot leaves the last verified comparison intact.
Its reason is `missing` if no trial can be tied to the claim and revision,
or `unverified` if matching trials supplied no verified value.
Complete coverage only covers planned
checkpoints. Changes between them can go undetected.

A different verified value is a `reversal` (unexplained regression) unless a
matching authorized decision establishes `replacement`. A repeated observation
of that replacement keeps its explanation until a different verified value
or a new decision at a verified checkpoint. A return to the original after
either kind of change is a `restoration`. Other original matches are
`retained`. These labels describe observations and cannot determine the
actual first change within a gap, semantic equivalence, intent beyond supplied
decisions or the cause of a regression.
