"""Replay synthetic tapes through the existing and proposed schedulers and compare them."""
import argparse
import json
import os
import statistics
from collections import Counter
from concurrent.futures import ProcessPoolExecutor
from pathlib import Path

from experiments.capacity_shadow.schedulers import Existing, Proposed, Rules, digest, item_of
from experiments.capacity_shadow.world import (
    World, audit, authority, earlier_reports, jitter, measure, p90)
from experiments.shadow.compare import compare

FIXTURES = Path(__file__).with_name("fixtures")
SCENARIOS = ("control", "saturation", "reset", "stale", "burst")
SCHEDULERS = {"existing": Existing, "proposed": Proposed}
SEEDS = 20


def load(name):
    return json.loads((FIXTURES / f"{name}.json").read_text(encoding="utf-8"))


def explain(decision):
    """One line with every refusal, reservation, delay and fallback, in the order they arose."""
    if decision is None:
        return "no decision"
    parts = []
    for step in decision.steps:
        kind, *rest = step
        if kind == "refused":
            route, reason, detail = rest
            parts.append(f"refused {route} ({reason}{', ' + detail if detail else ''})")
        elif kind == "fallback":
            parts.append(f"fallback to {rest[1]} ({rest[2]})")
        elif kind == "delayed":
            parts.append(f"delayed by {rest[0]} ({rest[1]})")
        elif kind == "paused":
            parts.append(f"paused on {rest[0]} ({rest[1]}, {rest[2]})")
        elif kind == "reserved":
            parts.append(f"reserves {rest[0]} for {rest[1]} turns ({rest[2]})")
        elif kind == "released":
            parts.append(f"releases {rest[0]} ({rest[1]})")
        elif kind == "slot":
            parts.append("holds a slot")
        else:
            parts.append(f"starts on {rest[0]} for {rest[1]} turns")
    return "; ".join(parts)


def collapse(rows):
    """Merge rows for one item that repeat unchanged over consecutive minutes."""
    merged, latest = [], {}
    for minute, item, details in rows:
        before = latest.get(item)
        if before and before["last"] == minute - 1 and all(
                before[name] == value for name, value in details.items()):
            before["last"] = minute
        else:
            latest[item] = dict(details, first=minute, last=minute, item=item)
            merged.append(latest[item])
    return merged


def when(row):
    return str(row["first"]) + (f"-{row['last']}" if row["last"] > row["first"] else "")


def keeps(tick):
    """Turns the proposal holds for starts that a pool's last report does not show."""
    for key, pool, turns, observed, reason in tick["kept"]:
        since = f"the report from {observed}" if observed >= 0 else "any report"
        yield f"{pool} pool", (f"cannot hold {turns} turns for {key}, missing from {since} ({reason})"
                               if reason else
                               f"holds {turns} turns for {key}, missing from {since}")


def gather(pairs):
    """Join the texts for each item, so that every item has one row a minute."""
    joined = {}
    for item, text in pairs:
        joined.setdefault(item, []).append(text)
    return [(item, "; ".join(texts)) for item, texts in joined.items()]


def trace(rules, tape, name):
    """Every decision one scheduler makes in its own run of a tape."""
    world = World(rules, tape, SCHEDULERS[name](rules)).run()
    return [f"{when(row)} {row['item']}: {row['text']}" for row in collapse(
        (tick["minute"], item, dict(text=text)) for tick in world.ticks
        for item, text in [*gather(keeps(tick)),
                           *((d.key, explain(d)) for d in tick["actual"][1])])]


def compare_tick(tick):
    """Diff both answers to one input with the #13 comparison, flags included."""
    record = json.loads(tick["input"])
    items = {work["key"]: work for work in record["followups"] + list(record["work"].values())}
    source = digest(tick["input"])
    tasks = []
    for key, work in items.items():
        queue = record["queues"][work["repo"]]
        queued = next((t for t in queue["tasks"] if t["issue"] == work["issue"]), None)
        claims = [row["key"] for row in record["active"] if item_of(row["key"]) == item_of(key)]
        if work not in record["followups"] and (
                work["issue"] in [claim["issue"] for claim in queue["claims"]]
                or item_of(key) in (record["host"] or {}).get("claims", ())):
            claims.append("an earlier claim")
        tasks.append(dict(
            issue=key, claims=claims, evidence=[source],
            blocked_by=[i for i in queued["requires"] if i not in queue["completed"]]
            if queued else []))

    def stream(name):
        cited, decisions = tick[name]
        for position, decision in enumerate(decisions):
            row = dict(id=f"{name}-{position}", snapshot=source, minute=record["minute"],
                       issue=decision.key, evidence=[cited])
            if decision.route is None:
                yield dict(row, kind="defer", reason=decision.reason)
            else:
                work = items[decision.key]
                yield dict(row, kind="assign", worker=decision.route, policy=work["policy"],
                           budget=work["turns"])

    snapshot = dict(id=source, minute=record["minute"], tasks=tasks)
    return items, compare(snapshot, stream("actual"), stream("shadow"))


def shadow(rules, tape):
    """Let the existing scheduler act while the proposed one answers the same inputs."""
    return contrast(rules, World(rules, tape, Existing(rules), shadow=Proposed(rules)).run())


def contrast(rules, world):
    """Compare both answers to every input that offered or received a decision."""
    rows, counts, problems = [], Counter(), audit(world)
    records = [json.loads(tick["input"]) for tick in world.ticks]
    for tick, record, earlier in zip(world.ticks, records, earlier_reports(records)):
        minute = tick["minute"]
        rows += [(minute, pool, dict(change="none", existing="keeps no hold", proposed=text))
                 for pool, text in gather(keeps(tick))]
        existing, proposed = ({d.key: d for d in tick[name][1]} for name in ("actual", "shadow"))
        if not (record["followups"] or record["work"] or existing or proposed):
            continue
        items, report = compare_tick(tick)
        problems += [f"{minute} {f['issue']}: {f['stream']} {f['flag']}, {f['detail']}"
                     for f in report["flags"]]
        problems += [f"{found} (shadow)" for found in
                     authority(rules, world.shadow, record, earlier, tick["shadow"][1])]
        differ = {found["issue"] for found in report["differences"]}
        for key in items:
            pair = existing.get(key), proposed.get(key)
            # Both can wait for different reasons. Only another route changes the action.
            change = "none" if key not in differ else (
                "reason" if None not in pair and pair[0].route == pair[1].route else "action")
            counts[change] += 1
            rows.append((minute, key, dict(
                change=change, existing=explain(pair[0]), proposed=explain(pair[1]))))
    return dict(inputs=len(world.ticks), decided=sum(counts.values()), same=counts["none"],
                reason_only=counts["reason"], action=counts["action"], problems=problems,
                rows=collapse(rows))


def separate(rules, tape, name, slowdown):
    """Give one scheduler its own run of the tape, then of each jittered copy."""
    runs, problems = [], []
    for seed in range(SEEDS + 1):
        world = World(rules, jitter(tape, seed), SCHEDULERS[name](rules), slowdown=slowdown).run()
        problems += [f"seed {seed}, {found}" for found in audit(world)]
        runs.append(measure(world))
    return dict(tape=summary(runs[:1]), jittered=summary(runs[1:]), problems=problems)


def summary(runs):
    """Pool issues and reviews over runs. A 90th percentile is the nearest rank."""
    def pooled(field):
        return [value for run in runs for value in run[field]]

    def mean(values):
        return round(statistics.mean(values), 1)
    return dict(
        accepted=mean([run["accepted"] for run in runs]), offered=runs[0]["offered"],
        accepted_per_hour=round(sum(run["accepted"] for run in runs) * 60
                                / sum(run["minutes"] for run in runs), 1),
        lead_mean=mean(pooled("leads")),
        reviews=len(pooled("delays")), open_reviews=sum(run["open_reviews"] for run in runs),
        review_delay_p90=p90(pooled("delays")), review_wait_p90=p90(pooled("waits")),
        provider_refusals=mean([run["provider_refusals"] for run in runs]),
        peak_processes=max(run["peak_processes"] for run in runs),
        overloaded_minutes=mean([run["overloaded_minutes"] for run in runs]),
        turns=mean([run["turns"] for run in runs]))


def job(work):
    """One independent part of the report, so that parts can run in separate processes."""
    scenario, part, *options = work
    rules, tape = Rules(load("rules")), load(scenario)
    return shadow(rules, tape) if part == "shadow" else separate(rules, tape, *options)


def evaluate(scenarios=SCENARIOS):
    views = ("with_slowdown", True), ("without_slowdown", False)
    work = [(name, "shadow") for name in scenarios] + [
        (name, view, scheduler, slowdown) for name in scenarios
        for view, slowdown in views for scheduler in SCHEDULERS]
    with ProcessPoolExecutor(min(8, os.cpu_count() or 1)) as pool:
        done = dict(zip(work, pool.map(job, work)))
    results = []
    for name in scenarios:
        tape = load(name)
        results.append(dict(
            name=name, about=tape["about"], start=tape["start"], end=tape["end"],
            shadow=done[name, "shadow"],
            **{view: {s: done[name, view, s, slowdown] for s in SCHEDULERS}
               for view, slowdown in views}))
    return results


COLUMNS = (
    ("Accepted", lambda s: f"{s['accepted']:g} of {s['offered']}"),
    ("Per hour", lambda s: f"{s['accepted_per_hour']:.1f}"),
    ("Mean lead", lambda s: f"{s['lead_mean']:.1f}"),
    ("p90 review delay", lambda s: str(s["review_delay_p90"])),
    ("p90 wait to start", lambda s: str(s["review_wait_p90"])),
    ("Reviews (open)", lambda s: f"{s['reviews']} ({s['open_reviews']})"),
    ("Provider refusals", lambda s: f"{s['provider_refusals']:g}"),
    ("Peak processes", lambda s: str(s["peak_processes"])),
    ("Overloaded minutes", lambda s: f"{s['overloaded_minutes']:g}"),
)


def table(results, view, sample):
    lines = ["| Scenario | Scheduler | " + " | ".join(title for title, _ in COLUMNS) + " |",
             "| --- | --- |" + " ---: |" * len(COLUMNS)]
    for result in results:
        for name in SCHEDULERS:
            cells = [show(result[view][name][sample]) for _, show in COLUMNS]
            lines.append(f"| {result['name']} | {name} | " + " | ".join(cells) + " |")
    return lines


def render(results):
    lines = ["SIMULATED. Synthetic tapes and invented assumptions. Nothing was dispatched."]
    for result in results:
        found = result["shadow"]
        lines += ["", f"== {result['name']}, minutes {result['start']} to {result['end']} ==",
                  result["about"],
                  f"{found['inputs']} identical inputs, {found['decided']} item decisions, "
                  f"{found['same']} the same, {found['reason_only']} wait for another reason, "
                  f"{found['action']} change the action, {len(found['problems'])} violations"]
        for row in found["rows"]:
            mark = {"none": " ", "reason": "~", "action": "*"}[row["change"]]
            lines.append(f"{mark} {when(row)} {row['item']}")
            lines += [f"      existing: {row['existing']}", f"      proposed: {row['proposed']}"]
        lines += [f"! {problem}" for problem in found["problems"]]
    for title, view, sample in (
            ("Each tape once", "with_slowdown", "tape"),
            (f"The same tapes with {SEEDS} seeded variations", "with_slowdown", "jittered"),
            (f"The same {SEEDS} variations if overload slowed nothing", "without_slowdown",
             "jittered")):
        lines += ["", f"== Separate runs. {title} ==", *table(results, view, sample)]
    problems = [f"{result['name']} {name}: {problem}" for result in results
                for view in ("with_slowdown", "without_slowdown")
                for name in SCHEDULERS for problem in result[view][name]["problems"]]
    lines += ["", "Audit of every run for double claims, unauthorized routes and added spend: "
                  f"{len(problems)} violations", *(f"! {problem}" for problem in problems)]
    return "\n".join(lines)


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--scenario", choices=SCENARIOS, action="append",
                        help="replay only this tape (repeatable)")
    view = parser.add_mutually_exclusive_group()
    view.add_argument("--json", action="store_true", help="print the same results as JSON")
    view.add_argument("--trace", choices=SCHEDULERS,
                      help="print only this scheduler's decisions in its own run of each tape")
    args = parser.parse_args(argv)
    chosen = [name for name in SCENARIOS if name in (args.scenario or SCENARIOS)]
    if args.trace:
        for name in chosen:
            print(f"== {name}, {args.trace} ==",
                  *trace(Rules(load("rules")), load(name), args.trace), sep="\n")
        return
    results = evaluate(chosen)
    print(json.dumps(results, indent=2) if args.json else render(results))


if __name__ == "__main__":
    main()
