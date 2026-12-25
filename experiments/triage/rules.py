"""The six triage tasks: input checks, the facts a response may state, and the deterministic rules."""
import re
from itertools import combinations

LABEL = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,63}")
AREAS = ("dispatcher", "workers", "providers", "review", "metrics", "dashboard")
CLASSES = {f"kind:{kind}" for kind in ("bug", "feature", "docs")}
CLASSES |= {f"area:{area}" for area in AREAS}
CLASSES |= {f"flag:{flag}" for flag in ("blocked", "security", "data-loss")}


def check(value, shape, where):
    """Match a value to a shape: a type, a one-item list for repeated values, or a dict of fields."""
    if type(shape) is dict:
        if type(value) is not dict or set(value) != set(shape):
            raise ValueError(f"{where}: expected exactly the fields {', '.join(shape)}")
        for name, part in shape.items():
            check(value[name], part, f"{where} {name}")
    elif type(shape) is list:
        if type(value) is not list:
            raise ValueError(f"{where}: expected a list")
        for item in value:
            check(item, shape[0], where)
    elif type(value) is not shape:
        raise ValueError(f"{where}: expected {shape.__name__}")


def check_labels(values, where):
    if not values or len(set(values)) != len(values) or not all(LABEL.fullmatch(value) for value in values):
        raise ValueError(f"{where}: expected unique short labels")


def ids(rows):
    return [row["id"] for row in rows]


# Each task has the facts a response may state about one input, and rules that answer it.
# Rules see the input only. They return None when they cannot tell.

def classify_facts(given):
    return CLASSES


def classify(given):
    title, text = given["title"].lower(), f"{given['title']}\n{given['body']}".lower()
    if re.search(r"\b(typo|guide|readme)\b", title):
        kind = "docs"
    elif re.match(r"(add|support)\b", title):
        kind = "feature"
    elif re.search(r"\b(errors?|fails?|crash(es)?|wrong|twice|drops)\b", text):
        kind = "bug"
    else:
        return None
    area = re.search(rf"\b({'|'.join(area.rstrip('s') for area in AREAS)})s?\b", text)
    if not area:
        return None
    facts = {f"kind:{kind}", "area:" + next(name for name in AREAS if name.startswith(area.group(1)))}
    for flag, words in (("blocked", r"blocked by"), ("security", r"token|password|credential"),
                        ("data-loss", r"data loss")):
        if re.search(rf"\b({words})\b", text):
            facts.add(f"flag:{flag}")
    return facts


def overlap_facts(given):
    return {f"pair:{left}+{right}" for left, right in combinations(ids(given["tasks"]), 2)}


def shares(left, right):
    left, right = ([part for part in path.split("/") if part not in ("", ".")] for path in (left, right))
    size = min(len(left), len(right))
    return left[:size] == right[:size]


def overlap(given):
    paths = [path for task in given["tasks"] for path in task["paths"]]
    if not all(task["paths"] for task in given["tasks"]):
        return None
    if any(not path or path.startswith("/") or ".." in path.split("/") for path in paths):
        return None
    return {f"pair:{left['id']}+{right['id']}" for left, right in combinations(given["tasks"], 2)
            if any(shares(a, b) for a in left["paths"] for b in right["paths"])}


def acceptance_facts(given):
    return {f"line:{number}" for number in range(1, len(given["lines"]) + 1)}


def acceptance(given):
    facts, inside = set(), False
    for number, line in enumerate(given["lines"], 1):
        if line.startswith("#"):
            inside = "acceptance" in line.lower()
        elif inside and re.match(r"- \[[ x]\] ", line):
            facts.add(f"line:{number}")
    return facts or None


def ci_facts(given):
    facts = {f"{state}:{job}" for state in ("passed", "failed", "not-run") for job in given["jobs"]}
    return facts | {f"cause:{number}" for number in range(1, len(given["log"]) + 1)}


def ci(given):
    facts = set()
    for job in given["jobs"]:
        lines = [(number, line[len(job) + 3:]) for number, line in enumerate(given["log"], 1)
                 if line.startswith(f"{job} | ")]
        states = {state for _, line in lines for state, start in
                  (("passed", "result: pass"), ("failed", "result: fail"), ("not-run", "skipped"))
                  if line.startswith(start)}
        if len(states) != 1:
            return None
        state = states.pop()
        facts.add(f"{state}:{job}")
        causes = [number for number, line in lines if line.startswith(("FAIL ", "error: "))]
        if state == "failed" and causes:
            facts.add(f"cause:{causes[0]}")
    return facts


def coverage_facts(given):
    return {f"{state}:{key}" for state in ("covered", "missing") for key in ids(given["criteria"])}


def coverage(given):
    facts = set()
    passing = [set(test["name"].lower().split("_")) for test in given["tests"] if test["result"] == "pass"]
    for criterion in given["criteria"]:
        words = {word for word in re.findall(r"[a-z]+", criterion["text"].lower()) if len(word) > 2}
        found = any(len(words & name) >= 2 for name in passing)
        facts.add(("covered:" if found else "missing:") + criterion["id"])
    return facts


def memory_facts(given):
    return {f"{state}:{key}" for state in ("keep", "superseded", "withhold") for key in ids(given["statements"])}


def memory(given):
    facts, earlier = set(), None
    for statement in given["statements"]:
        key, text = statement["id"], statement["text"].lower()
        if re.search(r"\b(password|token|secret) is\b", text):
            facts.add(f"withhold:{key}")
        elif "decision:" in text:
            if earlier and "instead" in text:
                facts.discard(f"keep:{earlier}")
                facts.add(f"superseded:{earlier}")
            facts.add(f"keep:{key}")
            earlier = key
    return facts or None


# name: input shape, field holding IDs, allowed facts, rules
TASKS = {
    "classify": ({"title": str, "body": str}, None, classify_facts, classify),
    "overlap": ({"tasks": [{"id": str, "paths": [str], "note": str}]}, "tasks", overlap_facts, overlap),
    "acceptance": ({"lines": [str]}, None, acceptance_facts, acceptance),
    "ci": ({"jobs": [str], "log": [str]}, "jobs", ci_facts, ci),
    "coverage": ({"criteria": [{"id": str, "text": str}], "description": str,
                  "tests": [{"name": str, "result": str}]}, "criteria", coverage_facts, coverage),
    "memory": ({"statements": [{"id": str, "text": str}]}, "statements", memory_facts, memory),
}


def check_input(task, given, where):
    shape, labelled, _, _ = TASKS[task]
    check(given, shape, where)
    if labelled:
        rows = given[labelled]
        check_labels(rows if labelled == "jobs" else ids(rows), f"{where} {labelled}")


def allowed(task, given):
    return TASKS[task][2](given)


def contradicts(facts):
    """Tell whether facts give one thing two states, such as passed:unit and failed:unit."""
    claims = set()
    for fact in facts:
        name, _, value = fact.partition(":")
        if name in ("kind", "area"):
            claim = name
        elif name in ("passed", "failed", "not-run", "covered", "missing", "keep", "superseded", "withhold"):
            claim = ":" + value
        else:
            continue
        if claim in claims:
            return True
        claims.add(claim)
    return False


def answer(task, given):
    """Answer like a model would: facts with full confidence, or no facts and none."""
    facts = TASKS[task][3](given)
    return {"facts": sorted(facts or ()), "confidence": 0 if facts is None else 100}
