"""Replay invented work through the overflow trial and compare it with frontier-only execution. Nothing is paid or called."""
import argparse
import copy
import json
from collections import Counter
from pathlib import Path
from tempfile import TemporaryDirectory

from experiments.overflow.compare import compare
from experiments.overflow.trial import Trial, benchmark
from providers.budget.ledger import Ledger

FIXTURES = Path(__file__).with_name("fixtures")
START = "2026-03-02T09:00:00Z"


def inputs():
    """Read every file once. The benchmark's report on its own cases decides which model may take which task."""
    triage = benchmark.FIXTURES
    policy = benchmark.load(triage / "policy.json")
    outputs = [row for name in ("small", "medium") for row in benchmark.load(triage / f"outputs-{name}.jsonl", lines=True)]
    report = benchmark.benchmark(
        benchmark.load(triage / "cases.jsonl", lines=True), benchmark.load(triage / "answers.jsonl", lines=True),
        outputs, policy, benchmark.load(triage / "prices.json"))
    return dict(
        settings=benchmark.load(FIXTURES / "settings.json"), budget=benchmark.load(FIXTURES / "budget.json"),
        work=benchmark.load(FIXTURES / "work.jsonl", lines=True), tape=benchmark.load(FIXTURES / "tape.jsonl", lines=True),
        key=benchmark.load(FIXTURES / "key.jsonl", lines=True), policy=policy, stop=None,
        advice={task: row["recommendation"] for task, row in report["tasks"].items()})


def opt_in(given):
    """Both switches are off in the committed files. The operator has to turn on each one."""
    given["settings"]["paid_overflow"] = True
    given["budget"]["allow_paid_routes"] = True


def fail_first(given, case, times):
    """Put failed attempts in front of a saved answer. Each one is billed."""
    row = next(row for row in given["tape"] if row["case"] == case)
    row["attempts"] = [dict(minutes=2, cents=1, response=None)] * times + row["attempts"]


def off(given):
    """The committed settings. Paid overflow is off, so every case stays with the frontier model."""
    given["settings"]["paid_overflow"] = False
    given["budget"]["allow_paid_routes"] = False


def funded(given):
    """The operator opts in, with 60 cents of promotional credit."""
    opt_in(given)


def expiry(given):
    """The credit expires 25 minutes into the run."""
    opt_in(given)
    given["budget"]["grants"]["trial-credit"]["expires"] = "2026-03-02T09:25:00Z"


def no_funds(given):
    """The credit is already used up. Cash is authorized in the budget, but nobody chose it."""
    opt_in(given)
    given["budget"]["grants"]["trial-credit"]["amount"] = 0


def runs_out(given):
    """Only 8 cents of credit are left, so it runs out partway."""
    opt_in(given)
    given["budget"]["grants"]["trial-credit"]["amount"] = 8


def retries(given):
    """Some attempts fail. A case gets one retry with its own hold, and three failures in a row close a route."""
    opt_in(given)
    for case, times in (("overlap-1", 1), ("acceptance-1", 2), ("overlap-7", 1), ("overlap-8", 1), ("overlap-9", 1)):
        fail_first(given, case, times)


def rollback(given):
    """The operator stops the trial at minute 9, with one call running and others waiting."""
    opt_in(given)
    given["stop"] = 9


SCENARIOS = {play.__name__: play for play in (off, funded, expiry, no_funds, runs_out, retries, rollback)}


def play(given, root):
    """Run one trial on a new ledger file in `root`, and return it with its comparison."""
    floors = {task: limits["min_confidence"] for task, limits in given["policy"].items()}
    trial = Trial(given["settings"], given["budget"], given["work"], given["tape"], given["advice"], floors,
                  Ledger(Path(root) / "budget.sqlite"), START, given["stop"]).run()
    return trial, compare(trial, given["key"], given["policy"])


def scenario(name, base=None):
    given = copy.deepcopy(base or inputs())
    SCENARIOS[name](given)
    with TemporaryDirectory() as root:
        return play(given, root)


def share(scored):
    return f"{scored['correct']}/{scored['cases']}"


def show(name, trial, report, trace=False):
    total = report["totals"]
    lines = [f"== {name} (simulated): {' '.join(SCENARIOS[name].__doc__.split())}"]
    if trace:
        lines += [f"  {minute:>3}  {case or '*'}: {text}" for minute, case, text in trial.log]
    lines.append(f"  frontier minutes: {total['baseline_minutes']} baseline, {total['trial_minutes']} trial,"
                 f" {total['saved_minutes']} saved")
    lines.append(f"  calls {total['calls']}, billed {total['billed_cents']} cents, still held {total['held_cents']},"
                 f" cash {report['cash_cents']}")
    for minute, case, text in trial.log:
        if case is None and not trace:
            lines.append(f"  minute {minute}: {text}")
    reasons = Counter()
    for row in report["tasks"].values():
        reasons.update(row["kept_back"])
    lines.append("  kept on the frontier model: " + (
        ", ".join(f"{reason} {count}" for reason, count in sorted(reasons.items())) or "none"))
    for task, row in report["tasks"].items():
        if row["calls"]:
            route = row["route"]
            lines.append(
                f"  {task} on {row['model']}: calls {row['calls']}, frontier minutes saved {row['saved_minutes']},"
                f" cents {row['billed_cents'] + row['held_cents']}")
            lines.append(
                f"    correct: baseline {share(row['baseline'])}, accepted {share(row['accepted'])},"
                f" route alone {share(route) if route else 'unknown'}")
            lines.append(
                f"    missed blockers: baseline {row['baseline']['blockers']['missed']},"
                f" accepted {row['accepted']['blockers']['missed']},"
                f" route alone {route['blockers']['missed'] if route else 'unknown'}")
            lines.append(f"    {row['verdict']}" + (f": {', '.join(row['reasons'])}" if row["reasons"] else ""))
    return "\n".join(lines)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--scenario", choices=SCENARIOS, help="replay one scenario and print every step")
    parser.add_argument("--json", action="store_true", help="print the comparison as data")
    args = parser.parse_args()
    base, reports = inputs(), {}
    for name in [args.scenario] if args.scenario else SCENARIOS:
        trial, reports[name] = scenario(name, base)
        if not args.json:
            print(show(name, trial, reports[name], trace=bool(args.scenario)))
    if args.json:
        print(json.dumps(reports, indent=2))


if __name__ == "__main__":
    main()
