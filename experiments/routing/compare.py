"""Compare four scheduling and selection policies offline. Prints a report and changes nothing."""
import argparse
import json
import os
import statistics
from concurrent.futures import ProcessPoolExecutor
from functools import lru_cache
from math import comb
from pathlib import Path

from experiments.routing.evidence import (
    SAMPLES, Sample, Z, confirm, digest, learn, read, save, separate, synthesize)
from experiments.routing.factory import (
    Factory, Policy, Trial, audit, check_scenario, groups_of, measure, vary)
from metrics.model_comparison.compare import unique_fields

FIXTURES = Path(__file__).with_name("fixtures")
ARMS = ("baseline", "critical-path", "model", "combined")
SEEDS = 40
# (name, title, whether higher is better, decimals)
MEASURES = (
    ("release", "Minutes to release", False),
    ("released", "Released before the tape ended", True),
    ("clean_release", "Releases with no defect landed", True),
    ("verified", "Verified changes per hour", True),
    ("escaped", "Defects landed", False),
    ("rework", "Rework rounds", False),
    ("interventions", "Handed to a person", False),
    ("longest_wait", "Longest wait", False),
    ("starved", "Starved tasks", False),
    ("other_wait", "Mean wait, other repository", False),
)
GOALS = ("release", "verified")
# Mostly 0 or 1 in a run, so an average with a normal interval would claim too much.
RARE = ("released", "clean_release", "interventions", "starved")
NOT_CHOSEN = {"better": "better, but not the best", "unclear": "unclear", "worse": "worse",
              "thin": "with too few records"}


def load(name):
    return json.loads((FIXTURES / f"{name}.json").read_text(encoding="utf-8"),
                      object_pairs_hook=unique_fields)


def merge(base, change):
    """Overlay nested settings without changing either input."""
    return {**base, **{key: merge(base[key], value) if isinstance(value, dict) and key in base
                       else value for key, value in change.items()}}


class Scenario:
    """Everything the four policies share: tape, quota and both samples."""

    def __init__(self, name, records=None):
        found = load("scenarios")
        row = next(row for row in found["scenarios"] if row["name"] == name)
        settings, tape = load("trial"), load("tapes")[row["tape"]]
        for pool, limit in row.get("limits", {}).items():
            settings["pools"][pool]["limits"]["5h"] = limit
        self.evidence = dict(trial=digest(settings), tape=digest(tape))
        self.name, self.about, self.trial = name, row["about"], Trial(settings)
        self.source = "invented" if records is None else "imported"
        if records is not None:
            self.about = ("The records were imported. Only the tape and the allowances come from "
                          "this scenario.")
        self.tape, self.classes, self.milestone = tape["tape"], tape["classes"], tape["milestone"]
        self.groups = groups_of(self.classes)
        self.recorded = {}
        for label in SAMPLES if records is None else ():
            rates = merge(merge(found["rates"], row.get("both", {})), row.get(label, {}))
            sizes = row.get("sizes", {}).get(label, found["sizes"])
            models = {route.provider: route.model for route in self.trial.rules.config.routes.values()}
            self.recorded[label] = synthesize(rates, sizes, models, label)
        self.samples = {label: Sample(*self.recorded[label]) if records is None
                        else read(Path(records) / label) for label in SAMPLES}
        self.evidence.update({label: self.samples[label].digest for label in SAMPLES})
        separate(*(self.samples[label] for label in SAMPLES))
        self.thin = check_scenario(self.trial, self.tape, self.classes, self.milestone,
                                   self.samples["holdout"])
        # The choice is final before anything looks at the held-out sample.
        learned, found = learn(self.trial, self.groups, self.samples["calibration"])
        self.comparisons = confirm(self.trial, found, self.samples["holdout"])
        self.settings = {"baseline": self.trial.defaults(self.groups)}
        self.settings["critical-path"] = dict(self.settings["baseline"], order="unlock")
        self.settings["model"] = dict(self.settings["baseline"], **learned)
        self.settings["combined"] = dict(self.settings["model"], order="unlock")


@lru_cache(maxsize=1)
def scenario(name, records=None):
    return Scenario(name, records)


def play(chosen, arm, seed):
    """One policy on one variation. The variation is the same for every policy."""
    varied = vary(chosen.tape, chosen.classes, chosen.milestone, seed)
    policy = Policy(chosen.trial, chosen.settings[arm], varied.planned)
    return Factory(chosen.trial, varied, policy, chosen.samples["holdout"], seed).run()


def job(work):
    name, records, seed, evidence = work
    chosen, runs = scenario(name, records), {}
    if chosen.evidence != dict(evidence):
        raise ValueError("the inputs changed during the run")
    for arm in ARMS:
        same = next((a for a in runs if chosen.settings[a] == chosen.settings[arm]), None)
        if same:  # Identical settings cannot give another result.
            runs[arm] = runs[same]
            continue
        world = play(chosen, arm, seed)
        runs[arm] = dict(measure(world), problems=[f"{name} {arm} {seed}: {text}"
                                                   for text in audit(world, chosen.settings[arm])])
    return runs


def paired(name, higher, runs, base):
    """The mean difference from the baseline on the same variations, and whether it is clear.

    Rare events use an exact sign test on the runs that differ, the others a 95% interval. The sign
    test ignores size, so a gain must also show in the mean. The interval is too narrow when few
    runs differ, so a gain must then pass the sign test too. Neither check withdraws a regression.
    """
    gaps = [run[name] - before[name] for run, before in zip(runs, base)]
    mean = statistics.mean(gaps)
    up, down = sum(gap > 0 for gap in gaps), sum(gap < 0 for gap in gaps)
    tail = sum(comb(up + down, n) for n in range(max(up, down), up + down + 1))
    clear, improves = 2 * tail < 0.05 * 2 ** (up + down), (up > down) == higher
    gain = mean > 0 if higher else mean < 0
    if name in RARE:
        status = ("same" if not up + down else "unclear" if not clear or improves and not gain else
                  "better" if improves else "worse")
        return dict(mean=mean, up=up, down=down, status=status)
    margin = Z * statistics.stdev(gaps) / len(gaps) ** 0.5
    if not any(gaps):
        status = "same"
    elif mean - margin <= 0 <= mean + margin:
        status = "unclear"
    elif gain and 2 * (up + down) < len(gaps) and not (clear and improves):
        status = "unclear"
    else:
        status = "better" if gain else "worse"
    return dict(mean=mean, low=mean - margin, high=mean + margin, status=status)


def switches(before, after):
    return [dict(setting=name, **{"from": before[name], "to": after[name]})
            for name in before if before[name] != after[name]]


def apply(settings, changes):
    """Return changed settings. Refuse if the current ones are not those the change expects."""
    result = dict(settings)
    for change in changes:
        if result.get(change["setting"]) != change["from"]:
            raise ValueError(f"{change['setting']} is not {change['from']}")
        result[change["setting"]] = change["to"]
    return result


def judge(chosen, arm, effects, violations=0):
    """Every regression and low-confidence flag, and whether it rules this policy out."""
    flags = []

    def flag(kind, text, blocks=True):
        flags.append(dict(kind=kind, text=text, blocks=blocks))
    if violations:
        flag("rule violation", f"{violations} found by the audit")
    doubtful = []
    for name, title, higher in MEASURES:
        effect, limit = effects[name], chosen.trial.tolerated.get(name)
        if effect["status"] == "worse":
            flag("regression", f"{title}: worse by {effect['low']:.2f} to {effect['high']:.2f}"
                 if limit else f"{title}: worse", not limit or effect["high"] > limit)
        elif effect["status"] == "unclear" and limit and effect["high"] > limit:
            flag("low confidence", f"{title}: may be worse by up to {effect['high']:.2f}")
        elif name == "released" and effect["mean"] < 0:
            # An unreleased run counts at the end of the tape, which flatters a policy with more.
            flag("low confidence", f"{title}: fewer than the baseline, though not clearly")
        elif effect["status"] == "unclear" and name in GOALS:
            flag("low confidence", f"{title}: no clear change", False)
        elif effect["status"] == "unclear" and (-effect["mean"] if higher else effect["mean"]) > 0:
            doubtful.append(title.lower())
    if doubtful:
        flag("low confidence", f"Worse on average, but not clearly: {', '.join(doubtful)}", False)
    for text in chosen.thin if arm != "baseline" else ():
        flag("low confidence", text)
    for row in chosen.comparisons if arm in ("model", "combined") else ():
        label = f"{row['setting']} on {row['policy']}"
        if row["chosen"] and row["holdout"] == "worse":
            flag("regression", f"{label}: held-out records are worse than for {row['default']}")
        elif row["chosen"] and row["holdout"] != "better":
            flag("low confidence", f"{label}: not confirmed on held-out records ({row['holdout']})")
    thin = [row["calibration"] for row in chosen.comparisons].count("thin")
    if thin and arm in ("model", "combined"):
        flag("low confidence", f"{thin} comparisons had too few calibration records and kept the "
             "default", False)
    return flags


def recommend(chosen, results):
    """Propose at most one trial for an operator to approve. Settings only, never an assignment."""
    base = chosen.settings["baseline"]

    def gains(arm):
        return sum(results[arm]["effects"][goal]["status"] == "better" for goal in GOALS)

    def size(arm):
        return len(switches(base, chosen.settings[arm]))
    # Without a valid baseline there is nothing to compare with.
    valid = not any(flag["blocks"] for flag in results["baseline"]["flags"])
    fit = [arm for arm in ARMS if valid and gains(arm) and size(arm)
           and not any(flag["blocks"] for flag in results[arm]["flags"])]
    # The policy that clearly improves more goals, then the smaller change. Close averages
    # do not decide, because these runs cannot tell them apart.
    best = min(fit, key=lambda arm: (-gains(arm), size(arm)), default="baseline")
    changes = switches(base, chosen.settings[best])
    return dict(
        kind="recommendation", dry_run=True, data="simulated", needs="operator approval",
        action="propose a trial" if changes else "keep the current settings", policy=best,
        changes=changes,
        revert=[dict(setting=change["setting"], **{"from": change["to"], "to": change["from"]})
                for change in reversed(changes)],
        known_costs=[flag["text"] for flag in results[best]["flags"]],
        evidence=dict(chosen.evidence, settings=digest(base),
                      settings_after=digest(apply(base, changes))))


def evaluate(names, records=None, seeds=SEEDS):
    if seeds < 2:
        raise ValueError("an interval needs at least two variations")
    chosen = {name: Scenario(name, records) for name in names}  # Refuse bad input before any run.
    work = [(name, records, seed, tuple(chosen[name].evidence.items()))
            for name in names for seed in range(1, seeds + 1)]
    with ProcessPoolExecutor(min(16, os.cpu_count() or 1)) as pool:
        done = list(pool.map(job, work, chunksize=5))
    return [summarize(chosen[name], done[n * seeds:(n + 1) * seeds]) for n, name in enumerate(names)]


def summarize(chosen, runs):
    """Report one scenario. `runs` has the results of all four policies for each variation."""
    results = {}
    for arm in ARMS:
        mine, base = [run[arm] for run in runs], [run["baseline"] for run in runs]
        effects = {name: paired(name, higher, mine, base) for name, _, higher in MEASURES}
        results[arm] = dict(
            means={name: statistics.mean(run[name] for run in mine)
                   for name in [name for name, *_ in MEASURES] + ["needless", "turns"]},
            effects=effects, flags=judge(chosen, arm, effects, sum(len(r["problems"]) for r in mine)))
    return dict(
        name=chosen.name, about=chosen.about, records=chosen.source, variations=len(runs),
        samples={label: dict(chosen.samples[label].size, left_out=dict(chosen.samples[label].skipped))
                 for label in SAMPLES},
        comparisons=chosen.comparisons, settings=chosen.settings, results=results,
        # Policies with the same settings share a run, so its problems count once.
        violations=list(dict.fromkeys(
            text for run in runs for arm in ARMS for text in run[arm]["problems"])),
        recommendation=recommend(chosen, results))


def cell(result, name):
    effect, mean = result["effects"][name], f"{result['means'][name]:.2f}"
    if effect["status"] == "same":
        return mean
    if "up" in effect:
        return (f"{mean} ({effect['mean']:+.2f}, {effect['up']} up {effect['down']} down, "
                f"{effect['status']})")
    # Adding 0.0 turns -0.0 into 0.0.
    change, low, high = (f"{round(effect[part], 2) + 0.0:+.2f}" for part in ("mean", "low", "high"))
    return f"{mean} ({change} [{low}, {high}] {effect['status']})"


def advice(found):
    """The recommendation in words. `--json` has the same content as data."""
    def steps(changes):
        return "; ".join(f"{c['setting']} from {c['from']} to {c['to']}" for c in changes)
    yield (f"Recommendation ({found['data']}, dry run, needs {found['needs']}): {found['action']}"
           + (f" of {found['policy']}" if found["changes"] else ""))
    if found["changes"]:
        yield f"  change: {steps(found['changes'])}"
        yield f"  revert: {steps(found['revert'])}"
    yield "  based on: " + ", ".join(f"{name} {value}" for name, value in found["evidence"].items())


def counts(label, report):
    found = report["samples"][label]
    left = "".join(f", {n} left out ({why})" for why, n in sorted(found["left_out"].items()))
    return (f"{label}: {found['issues']} {report['records']} issues and "
            f"{found['review_trials']} review trials{left}")


def render(reports):
    lines = ["SIMULATED. Invented tapes. Nothing was assigned, started or changed."]
    for report in reports:
        results, variations = report["results"], report["variations"]
        lines += ["", f"== {report['name']} ==", report["about"],
                  *(counts(label, report) for label in SAMPLES), ""]
        learned = [row for row in report["comparisons"] if row["chosen"]]
        if learned:
            lines += ["| Learned from calibration | From | To | Calibration, to against from "
                      "| Held out, to against from | Held-out result |", "| --- " * 6 + "|"]
            lines += [f"| {row['setting']} | {row['default']} | {row['policy']} "
                      f"| {row['learned']} against {row['against']} "
                      f"| {row['scored']} against {row['scored_against']} | {row['holdout']} |"
                      for row in learned]
        kept = [NOT_CHOSEN[row["calibration"]] for row in report["comparisons"] if not row["chosen"]]
        lines += [f"{len(kept)} other comparisons changed nothing: " + ", ".join(
            f"{kept.count(status)} {status}" for status in sorted(set(kept))), ""]
        lines += [f"| Mean of {variations} variations | " + " | ".join(ARMS) + " |",
                  "| --- |" + " ---: |" * len(ARMS)]
        lines += [f"| {title} | " + " | ".join(cell(results[arm], name) for arm in ARMS) + " |"
                  for name, title, _ in MEASURES]
        lines += ["| Turns used | " + " | ".join(
            f"{results[arm]['means']['turns']:.2f}" for arm in ARMS) + " |", ""]
        lines += [f"{arm}: {flag['kind']}{' (blocks)' if flag['blocks'] else ''}. {flag['text']}"
                  for arm in ARMS for flag in results[arm]["flags"]]
        distinct = len({digest(settings) for settings in report["settings"].values()})
        lines += [f"Rule violations in {variations * distinct} runs of {distinct} different policies: "
                  f"{len(report['violations'])}",
                  *(f"! {text}" for text in report["violations"]), *advice(report["recommendation"])]
    return "\n".join(lines)


def main(argv=None):
    names = [row["name"] for row in load("scenarios")["scenarios"]]
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--scenario", choices=names, action="append", help="only this one (repeatable)")
    parser.add_argument("--records", metavar="DIR",
                        help="read both samples from DIR instead of inventing them")
    parser.add_argument("--export", metavar="DIR",
                        help="write one scenario's invented samples to a new DIR and stop")
    parser.add_argument("--json", action="store_true", help="print the full report as JSON")
    args = parser.parse_args(argv)
    wanted = [name for name in names if name in (args.scenario or names)]
    try:
        if args.export:
            if len(wanted) != 1 or args.records:
                raise ValueError("--export needs exactly one --scenario and no --records")
            for label, sample in Scenario(wanted[0]).recorded.items():
                save(Path(args.export) / label, *sample)
            return
        reports = evaluate(wanted, args.records)
    except (OSError, ValueError) as error:
        parser.error(str(error))
    print(json.dumps(reports, indent=2) if args.json else render(reports))


if __name__ == "__main__":
    main()
