"""Preview one landing group from a single authorized, pinned export."""


def label(value):
    return isinstance(value, str) and value and value == value.strip() and "\0" not in value


def names(values):
    return (isinstance(values, list) and all(map(label, values))
            and len(values) == len(set(values)))


def valid_tips(tips):
    return (isinstance(tips, dict) and all(map(label, tips)) and all(map(label, tips.values()))
            and len(set(tips.values())) == len(tips))


def complete_pin(pin):
    if pin is None:
        return False
    if not isinstance(pin, dict):
        raise ValueError
    for key in ("repo", "base", "generation"):
        if pin.get(key) is not None and not label(pin[key]):
            raise ValueError
    tips = pin.get("revisions")
    if tips is not None and not valid_tips(tips):
        raise ValueError
    return (tips is not None and pin.get("base") in tips
            and pin.get("repo") is not None and pin.get("generation") is not None)


def valid_path(path):
    return (label(path) and "\\" not in path
            and not any(part in ("", ".", "..") for part in path.split("/")))


def blocker(head, pin, failures):
    """Return the first reason this branch cannot enter the ready queue."""
    name = head["branch"]
    tips = pin["revisions"]
    if name in failures:
        return "blocked", "composition_" + failures[name][0]
    if head.get("mergeable") is False:
        return "blocked", "unmergeable"
    if head.get("mergeable") is not True:
        return "unknown", "mergeability"

    review = head.get("review")
    if not isinstance(review, dict) or not label(review.get("revision")):
        return "unknown", "review"
    if review["revision"] != tips[name]:
        return "stale", "review"
    if review.get("requirements_met") is False:
        return "blocked", "review"
    if review.get("requirements_met") is not True:
        return "unknown", "review_requirements"

    required = head.get("required_checks")
    if not names(required) or "integration" not in required:
        return "unknown", "required_checks"
    checks = head.get("checks")
    if not isinstance(checks, dict) or not all(map(label, (
            checks.get("base"), checks.get("revision")))):
        return "unknown", "checks"
    if checks["base"] != tips[pin["base"]] or checks["revision"] != tips[name]:
        return "stale", "checks"
    results = checks.get("results")
    if not isinstance(results, dict):
        return "unknown", "checks"
    for check in required:
        result = results.get(check)
        if result in ("failed", "flaky", "pending"):
            return "blocked", check + "/" + result
        if result != "passed":
            return "unknown", check

    dependencies = head.get("depends_on")
    if not names(dependencies):
        return "unknown", "dependencies"
    if dependencies:
        parent = dependencies[0]
        if parent not in tips or parent == pin["base"]:
            return "unknown", "dependency/" + parent
        return "blocked", "dependency/" + parent

    paths = head.get("paths")
    if not names(paths) or not paths or not all(map(valid_path, paths)):
        return "unknown", "paths"
    return None


def composition(reports, pin, work):
    """Use compose.py trials as recorded, including diagnostic subsets."""
    clean, failures = [], {}
    base = pin["base"]
    for index, report in enumerate(reports):
        if not isinstance(report, dict):
            raise ValueError
        if (report.get("status") == "inconclusive" and set(report) == {"status", "reason"}
                and label(report["reason"])):
            work["inconclusive"] += 1
            continue
        tips = report.get("revisions")
        branches = report.get("branches")
        subsets = report.get("subsets", [])
        if (report.get("base") != base or not names(branches) or len(branches) < 2
                or base in branches or not isinstance(subsets, list)
                or not valid_tips(tips) or set(tips) != {base, *branches}):
            raise ValueError
        members = set(branches)
        for trial_index, trial in enumerate([report, *subsets]):
            work["trials"] += 1
            if not isinstance(trial, dict):
                raise ValueError
            group = trial.get("branches")
            status = trial.get("status")
            if not names(group) or not group or not members.issuperset(group):
                raise ValueError
            if status not in ("failed", "conflict", "inconclusive", "clean"):
                raise ValueError
            if status == "clean" and (type(trial.get("exit")) is not int or trial["exit"] != 0):
                raise ValueError
            if any(tips[b] != pin["revisions"].get(b) for b in [base, *group]):
                work["stale"] += 1
            elif status in ("failed", "conflict"):
                # A later green report cannot silently dismiss a failure.
                for branch in group:
                    failures.setdefault(branch, (status, index, trial_index))
            elif status == "inconclusive":
                work["inconclusive"] += 1
            elif len(group) > 1:
                clean.append(group)
    return clean, failures


def footprint(head):
    paths = set(head["paths"])
    parents = {path[:i] for path in paths for i, char in enumerate(path) if char == "/"}
    return paths, parents


def overlaps(left, right):
    """Detect shared files and file/directory collisions, but allow siblings."""
    files, directories = left
    paths, parents = right
    return (not files.isdisjoint(paths) or not directories.isdisjoint(paths)
            or not files.isdisjoint(parents))


def combined(group, ready):
    scope = set(), set()
    for name in group:
        if overlaps(scope, ready[name]):
            return None
        scope[0].update(ready[name][0])
        scope[1].update(ready[name][1])
    return scope


def choose(ready, clean):
    """Compare exact trials only. FIFO can reuse a verified prefix too."""
    queue = list(ready)
    positions = {name: i for i, name in enumerate(queue)}
    best = fifo = queue[:1]
    best_rank = (-len(best), [0])

    for group in clean:
        if not all(name in ready for name in group) or combined(group, ready) is None:
            continue
        if len(group) > len(fifo) and group == queue[:len(group)]:
            fifo = group
        rank = (-len(group), [positions[name] for name in group])
        if rank < best_rank:
            best, best_rank = group, rank
    return best.copy(), fifo.copy()


def plan(data):
    work = dict(heads=0, trials=0, stale=0, inconclusive=0)

    def reject(reason):
        return dict(status=reason, next_group=[], estimate=None, work=work)

    if not isinstance(data, dict):
        raise ValueError
    pin, current = data.get("snapshot"), data.get("current")
    if not all((complete_pin(pin), complete_pin(current))):
        return reject("unknown_snapshot")
    if pin["repo"] != current["repo"] or pin["base"] != current["base"]:
        return reject("scope_mismatch")
    if pin != current:
        return reject("stale_snapshot")

    heads, reports = data.get("heads"), data.get("reports")
    if any(value is not None and not isinstance(value, list) for value in (heads, reports)):
        raise ValueError
    if heads is None or reports is None:
        return reject("unknown_inventory")
    branches = [h.get("branch") for h in heads if isinstance(h, dict)]
    if len(heads) != len(branches) or not names(branches):
        raise ValueError
    if set(branches) != set(pin["revisions"]) - {pin["base"]}:
        return reject("inconsistent_inventory")

    clean, failures = composition(reports, pin, work)
    ready, held = {}, []
    for head in heads:
        work["heads"] += 1
        name = head["branch"]
        reason = blocker(head, pin, failures)
        if reason:
            row = dict(branch=name, state=reason[0], reason=reason[1])
            if name in failures:
                _, row["report"], row["trial"] = failures[name]
            held.append(row)
        else:
            ready[name] = footprint(head)

    best, fifo = choose(ready, clean)
    selected = set(best)
    scope = combined(best, ready)
    deferred = []
    for name in ready:
        if name not in selected:
            reason = "path_overlap" if overlaps(scope, ready[name]) else "needs_composition"
            deferred.append(dict(branch=name, reason=reason))
    estimate = dict(fifo_group=fifo, fifo_invalidated=len(ready) - len(fifo),
                    proposed_invalidated=len(ready) - len(best),
                    saved=len(best) - len(fifo))
    return dict(status="ok", base=pin["revisions"][pin["base"]],
                next_group=best, revisions={n: pin["revisions"][n] for n in best},
                deferred=deferred, held=held, estimate=estimate, work=work)
