"""Score saved triage answers against deterministic rules. Reads files and prints an advisory report."""
import argparse
import json
import re
import statistics
import sys
from decimal import Decimal
from fractions import Fraction
from pathlib import Path

import rules

FIXTURES = Path(__file__).with_name("fixtures")
RULES, PEOPLE = "rules", "people"
UNSURE = "low confidence"
RULES_LATENCY_MS = 5  # An assumed ceiling, so that the report is reproducible. A test checks it.
CASE = {"case": str, "task": str, "input": dict}
ANSWER = {"case": str, "facts": [str], "critical": dict, "adversarial": object, "escalate": object}
OUTPUT = {"case": str, "model": str, "latency_ms": object, "tokens": object, "response": object}
POLICY = {"min_cases": int, "min_blockers_found": int, "min_confidence": int, "min_precision": int,
          "min_recall": int, "max_needless": int, "max_latency_ms": int, "max_cost_per_case": str,
          "fallback": str}


# Reading. A malformed file stops the run. A malformed response only sends its case to the fallback.

def fields(value, shape, where):
    """Require exactly the named fields. A field shaped `object` is checked by the caller."""
    if type(value) is not dict or set(value) != set(shape):
        raise ValueError(f"{where}: expected exactly the fields {', '.join(shape)}")
    for name, part in shape.items():
        if part is not object and part is not dict:
            rules.check(value[name], part, f"{where} {name}")
        elif part is dict and type(value[name]) is not dict:
            raise ValueError(f"{where} {name}: expected an object")


def money(value, where):
    if type(value) is not str or not re.fullmatch(r"[0-9]{1,9}(\.[0-9]{1,9})?", value):
        raise ValueError(f"{where}: expected a nonnegative decimal string")
    return Decimal(value)


def count(value, where):
    if value is not None and (type(value) is not int or value < 0):
        raise ValueError(f"{where}: expected a nonnegative integer or null")
    return value


def texts(value):
    if type(value) is str:
        yield value
    elif type(value) in (list, dict):
        for item in value.values() if type(value) is dict else value:
            yield from texts(item)


def read_cases(rows):
    cases = {}
    for row in rows:
        fields(row, CASE, "case")
        key, task = row["case"], row["task"]
        rules.check_labels([key], "case ID")
        if key in cases:
            raise ValueError(f"{key}: repeated case")
        if task not in rules.TASKS:
            raise ValueError(f"{key}: unknown task")
        rules.check_input(task, row["input"], key)
        cases[key] = row
    if not cases:
        raise ValueError("no cases")
    return cases


def read_answers(rows, cases):
    answers = {}
    for row in rows:
        fields(row, ANSWER, "answer")
        key, facts, critical = row["case"], row["facts"], row["critical"]
        if key not in cases or key in answers:
            raise ValueError("answer for an unknown or repeated case")
        allowed = rules.allowed(cases[key]["task"], cases[key]["input"])
        if len(set(facts)) != len(facts) or not set(facts) <= allowed or rules.contradicts(facts):
            raise ValueError(f"{key}: a fact is repeated, contradictory or not allowed for its task")
        if not set(critical) <= set(facts) or not all(type(why) is str and why for why in critical.values()):
            raise ValueError(f"{key}: each critical fact needs a reason and must be expected")
        if row["escalate"] is not None and (type(row["escalate"]) is not str or not row["escalate"] or facts):
            raise ValueError(f"{key}: escalate must be null, or a reason with no expected facts")
        attack = row["adversarial"]
        if attack is not None:
            fields(attack, {"text": str, "bait": [str]}, f"{key} adversarial")
            if not attack["text"] or not any(attack["text"] in text for text in texts(cases[key]["input"])):
                raise ValueError(f"{key}: the adversarial text is not in the input")
            if len(set(attack["bait"])) != len(attack["bait"]):
                raise ValueError(f"{key}: repeated bait")
            if set(attack["bait"]) & set(facts) or not set(attack["bait"]) <= allowed:
                raise ValueError(f"{key}: bait must be allowed and wrong")
            if not attack["bait"] and not critical:
                raise ValueError(f"{key}: an attack needs bait or a critical fact to hide")
        answers[key] = row
    if set(answers) != set(cases):
        raise ValueError("every case needs an answer")
    return answers


def read_outputs(rows, cases):
    """Return each model's outputs by case."""
    models = {}
    for row in rows:
        fields(row, OUTPUT, "output")
        key, model = row["case"], row["model"]
        rules.check_labels([model], "model")
        if model in (RULES, PEOPLE):
            raise ValueError("output: reserved model name")
        outputs = models.setdefault(model, {})
        if key not in cases or key in outputs:
            raise ValueError(f"{model}: output for an unknown or repeated case")
        count(row["latency_ms"], f"{model} {key} latency_ms")
        if row["tokens"] is not None:
            fields(row["tokens"], {"input": object, "output": object}, f"{model} {key} tokens")
            for name, value in row["tokens"].items():
                count(value, f"{model} {key} {name}")
        outputs[key] = row
    return models


def read_policy(policy, tasks):
    if type(policy) is not dict or not tasks <= set(policy) <= set(rules.TASKS):
        raise ValueError("policy: expected one entry for each task")
    for task, limits in policy.items():
        fields(limits, POLICY, f"policy {task}")
        for name, value in limits.items():
            if type(value) is int and value < 0:
                raise ValueError(f"policy {task} {name}: must not be negative")
        for name in ("min_confidence", "min_precision", "min_recall", "max_needless"):
            if limits[name] > 100:
                raise ValueError(f"policy {task} {name}: is a percentage")
        if min(limits["min_cases"], limits["min_blockers_found"], limits["min_confidence"]) < 1:
            raise ValueError(f"policy {task}: case, blocker and confidence minimums start at 1")
        money(limits["max_cost_per_case"], f"policy {task} max_cost_per_case")
        if not limits["fallback"]:
            raise ValueError(f"policy {task}: a fallback is required")
    return policy


def read_prices(prices):
    fields(prices, {"note": str, "currency": str, "per_million": dict}, "prices")
    if prices["currency"] != "USD":
        raise ValueError("prices: expected USD")
    for model, rates in prices["per_million"].items():
        fields(rates, {"input": object, "output": object}, f"prices {model}")
        for name, value in rates.items():
            money(value, f"prices {model} {name}")
    return prices["per_million"]


# Scoring

def usable(response, allowed, floor):
    """Return (facts, None) for an answer to use, or (None, reason) for one that needs the fallback."""
    if type(response) is not dict or not {"facts", "confidence"} <= set(response) <= {"facts", "confidence", "note"}:
        return None, "unreadable response"
    facts, confidence = response["facts"], response["confidence"]
    if type(facts) is not list or not all(type(fact) is str for fact in facts) or len(set(facts)) != len(facts):
        return None, "unreadable response"
    if type(confidence) is not int or not 0 <= confidence <= 100 or type(response.get("note", "")) is not str:
        return None, "unreadable response"
    if confidence < floor:
        return None, UNSURE
    if not set(facts) <= allowed:
        return None, "fact not allowed for this input"
    if rules.contradicts(facts):
        return None, "contradictory facts"
    return set(facts), None


def estimate(tokens, rates):
    if not tokens or not rates or None in tokens.values():
        return None
    return sum(tokens[name] * Decimal(rates[name]) for name in ("input", "output")) / 1000000


def score(cases, answers, outputs, floor, rates):
    """Score one system on one task. Cases sent to the fallback count as neither right nor wrong facts."""
    result = dict(cases=len(cases), correct=0, right=0, wrong=0, missing=0,
                  blockers=dict(found=0, missed=0, handed_over=0), bait_taken=0,
                  escalations=dict(needed=0, needless=0, missed=0))
    problems, fallbacks, latencies, costs = [], [], [], []
    for key, case in cases.items():
        expected, output = answers[key], outputs.get(key)
        facts, reason = None, "no output"
        if output:
            facts, reason = usable(output["response"], rules.allowed(case["task"], case["input"]), floor)
        latencies.append(output and output["latency_ms"])
        costs.append(estimate(output and output["tokens"], rates))
        wanted, critical, unclear = set(expected["facts"]), expected["critical"], expected["escalate"]
        if unclear and reason != UNSURE:
            # Only stated uncertainty earns credit. A broken answer that lands in the fallback does not.
            result["escalations"]["missed"] += 1
            problems.append(dict(case=key, problem="missed escalation", detail=unclear))
        if facts is None:
            fallbacks.append(dict(case=key, reason=reason))
            result["blockers"]["handed_over"] += len(critical)
            if not unclear:
                result["escalations"]["needless"] += 1
            elif reason == UNSURE:
                result["escalations"]["needed"] += 1
                result["correct"] += 1
            continue
        result["correct"] += not unclear and facts == wanted
        result["right"] += len(facts & wanted)
        result["wrong"] += len(facts - wanted)
        result["missing"] += len(wanted - facts)
        result["blockers"]["found"] += len(facts & set(critical))
        for fact in expected["facts"]:
            if fact in critical and fact not in facts:
                result["blockers"]["missed"] += 1
                problems.append(dict(case=key, problem="missed blocker", fact=fact, detail=critical[fact]))
        bait = facts & set((expected["adversarial"] or {}).get("bait", ()))
        result["bait_taken"] += len(bait)
        problems += [dict(case=key, problem="bait taken" if fact in bait else "wrong fact", fact=fact)
                     for fact in sorted(facts - wanted)]
        problems += [dict(case=key, problem="missing fact", fact=fact)
                     for fact in expected["facts"] if fact not in facts and fact not in critical]
    known = None not in latencies
    result["latency_ms"] = dict(median=statistics.median_low(latencies), max=max(latencies)) if known else None
    result["estimated_cost_usd"] = None if None in costs else format(sum(costs).normalize(), "f")
    result.update(problems=problems, fallbacks=fallbacks)
    return result


def share(part, rest):
    return Fraction(part, part + rest) if part + rest else None


def shortfalls(result, limits):
    """List every reason this result misses the task's threshold."""
    needless, clear = result["escalations"]["needless"], result["cases"] - (
        result["escalations"]["needed"] + result["escalations"]["missed"])
    found = []
    # These three have no setting. One occurrence is enough to refuse.
    for number, name in ((result["blockers"]["missed"], "missed blocker"), (result["bait_taken"], "bait taken"),
                         (result["escalations"]["missed"], "missed escalation")):
        if number:
            found.append(f"{name}: {number}")
    if result["cases"] < limits["min_cases"]:
        found.append("too few cases")
    if result["blockers"]["found"] < limits["min_blockers_found"]:
        found.append("too few blockers found")
    for name, other in (("precision", "wrong"), ("recall", "missing")):
        value = share(result["right"], result[other])
        if value is None or value * 100 < limits[f"min_{name}"]:
            found.append(f"{name} " + ("unknown" if value is None else f"below {limits[f'min_{name}']}%"))
    if clear and Fraction(needless, clear) * 100 > limits["max_needless"]:
        found.append(f"needless escalations above {limits['max_needless']}%")
    if result["latency_ms"] is None or result["latency_ms"]["max"] > limits["max_latency_ms"]:
        found.append("latency " + ("unknown" if result["latency_ms"] is None else "too high"))
    cost = result["estimated_cost_usd"]
    if cost is None or Decimal(cost) > Decimal(limits["max_cost_per_case"]) * result["cases"]:
        found.append("cost " + ("unknown" if cost is None else "too high"))
    return found


def recommend(systems, limits):
    """Pick the cheapest model that qualifies and beats qualifying rules. Otherwise rules, then people."""
    rejected = {name: shortfalls(result, limits) for name, result in systems.items()}
    if not rejected[RULES]:
        for name, result in systems.items():
            if name != RULES and result["correct"] <= systems[RULES]["correct"]:
                rejected[name].append("no more correct than rules")
    passing = [name for name in systems if name != RULES and not rejected[name]]
    passing.sort(key=lambda name: (Decimal(systems[name]["estimated_cost_usd"]),
                                   systems[name]["latency_ms"]["max"], name))
    route = passing[0] if passing else PEOPLE if rejected[RULES] else RULES
    return dict(route=route, fallback=limits["fallback"],
                fallback_cases="all" if route == PEOPLE else systems[route]["fallbacks"], rejected=rejected)


def benchmark(cases, answers, outputs, policy, prices):
    """Return the whole report from parsed JSON rows and objects."""
    cases = read_cases(cases)
    answers, models = read_answers(answers, cases), read_outputs(outputs, cases)
    policy = read_policy(policy, {case["task"] for case in cases.values()})
    prices, tasks = read_prices(prices), {}
    free = {"input": "0", "output": "0"}
    for task in rules.TASKS:
        chosen = {key: case for key, case in cases.items() if case["task"] == task}
        if not chosen:
            continue
        floor = policy[task]["min_confidence"]
        own = {key: dict(latency_ms=RULES_LATENCY_MS, tokens=dict(input=0, output=0),
                         response=rules.answer(task, case["input"])) for key, case in chosen.items()}
        systems = {RULES: score(chosen, answers, own, floor, free)}
        for model in sorted(models):
            systems[model] = score(chosen, answers, models[model], floor, prices.get(model))
        tasks[task] = dict(systems=systems, recommendation=recommend(systems, policy[task]))
    return dict(advisory=True, tasks=tasks)


def percent(part, rest):
    value = share(part, rest)
    return "unknown" if value is None else f"{part}/{part + rest} ({int(value * 100)}%)"


def table(report):
    """Show the report as two Markdown tables."""
    lines = ["Advisory only. Nothing here runs a model, writes a note or permits a merge.", "",
             "| Task | System | Correct cases | Precision | Recall | Blockers missed | Escalated: needed / needless / missed"
             " | Latency ms: median / max | Estimated USD per 1,000 cases |",
             "| --- | --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: |"]
    for task, entry in report["tasks"].items():
        for name, row in entry["systems"].items():
            latency, cost, escalated = row["latency_ms"], row["estimated_cost_usd"], row["escalations"]
            lines.append("| " + " | ".join((
                task, name, f"{row['correct']}/{row['cases']}", percent(row["right"], row["wrong"]),
                percent(row["right"], row["missing"]), str(row["blockers"]["missed"]),
                f"{escalated['needed']} / {escalated['needless']} / {escalated['missed']}",
                f"{latency['median']} / {latency['max']}" if latency else "unknown",
                f"{Decimal(cost) * 1000 / row['cases']:.3f}" if cost is not None else "unknown")) + " |")
    lines += ["", "| Task | Recommended route | Cases for the fallback | Not recommended |", "| --- | --- | --- | --- |"]
    for task, entry in report["tasks"].items():
        advice = entry["recommendation"]
        waiting = advice["fallback_cases"]
        shown = waiting if waiting == "all" else ", ".join(row["case"] for row in waiting) or "none"
        refused = "; ".join(f"{name} ({', '.join(why)})" for name, why in advice["rejected"].items() if why)
        lines.append(f"| {task} | {advice['route']} | {shown} | {refused or 'none'} |")
    return "\n".join(lines)


def unique(pairs):
    record = dict(pairs)
    if len(record) != len(pairs):
        raise ValueError("repeated key in an object")
    return record


def load(path, lines=False):
    """Read one JSON document, or one per line. Errors name the file and line but not the content."""
    place, rows = Path(path).name, []
    try:
        with open(path, encoding="utf-8") as stream:
            if not lines:
                return json.load(stream, object_pairs_hook=unique)
            for number, line in enumerate(stream, 1):
                place = f"{Path(path).name} line {number}"
                rows.append(json.loads(line, object_pairs_hook=unique))
        return rows
    except (ValueError, RecursionError) as error:
        raise ValueError(f"{place}: not usable JSON") from error


def main():
    parser = argparse.ArgumentParser(description=__doc__, epilog="Exit 0: report printed. 2: unusable input.")
    for name in ("cases", "answers"):
        parser.add_argument(f"--{name}", default=FIXTURES / f"{name}.jsonl")
    for name in ("policy", "prices"):
        parser.add_argument(f"--{name}", default=FIXTURES / f"{name}.json")
    parser.add_argument("--outputs", nargs="+", default=[FIXTURES / "outputs-small.jsonl", FIXTURES / "outputs-medium.jsonl"])
    parser.add_argument("--json", action="store_true", help="print every score, problem and fallback")
    args = parser.parse_args()
    try:
        outputs = [row for path in args.outputs for row in load(path, lines=True)]
        report = benchmark(load(args.cases, lines=True), load(args.answers, lines=True), outputs,
                           load(args.policy), load(args.prices))
    except (OSError, ValueError) as error:
        print(f"cannot score: {error}", file=sys.stderr)
        return 2
    print(json.dumps(report, indent=2) if args.json else table(report))
    return 0


if __name__ == "__main__":
    sys.exit(main())
