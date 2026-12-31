"""Explain dispatch silence from a queue_export report and local observations."""
import argparse
from collections import Counter
import json
from pathlib import Path

from dispatcher import plan
from scheduling.refill import report as refill
from . import planner
from .snapshot import Snapshot, flag, identifier, mapping


def observation(source, name, now, ages, gaps):
    if source is None:
        ages[name] = None
        gaps[name] = "missing"
        return None
    plan.fields(source, name, ("observed", "complete", "data"))
    ages[name] = refill.age(now, source["observed"])
    problem = refill.problem(ages[name])
    if not flag(source["complete"]):
        problem = "partial"
    if source["data"] is None:
        problem = "missing"
    if problem:
        gaps[name] = problem
    # Validate supplied payloads even when freshness prevents their use.
    return source["data"]


def inventory(export, history, now, gaps):
    projects = refill.preview(export, now)["projects"]
    sample = refill.starts(history, projects, now)
    latest = {}
    if not sample.problem:
        for event in history["events"]:
            repo = event["project"]
            if event["kind"] == "started":
                latest[repo] = max(latest.get(repo, 0), event["minute"])

    summary = {}
    for repo, row in projects.items():
        stock = row["inventory"]
        if row["unknown"]:
            gaps[repo] = row["unknown"]
        summary[repo] = dict(ages=row["ages"], latest_assignment=latest.get(repo),
                             eligible=stock["ready"] if stock else None,
                             independent=stock["independent"] if stock else None,
                             claimed=stock["claimed"] if stock else None)
    return projects, summary, dict(age=sample.age, problem=sample.problem,
                                   window_minutes=sample.window)


def capacity_probe(capacity, projects, now, observed, gaps):
    """Validate all routes and the existing idle inputs even with no vacancies."""
    plan.fields(capacity, "capacity", ("slots", "routes", "permitted", "pools", "pressure"))
    routes = capacity["routes"]
    if not isinstance(routes, dict) or routes.keys() - projects.keys():
        raise ValueError("invalid routes")
    for repo in projects:
        route = routes.get(repo)
        if route is None:
            gaps["routes"] = "incomplete coverage"
            continue
        plan.fields(route, "route", ("providers", "turns"))
        for provider in plan.names(route["providers"], "providers"):
            identifier(provider)
        plan.integer(route["turns"], "turns", 1)
    slots = {}
    for name, slot in mapping(capacity["slots"]).items():
        plan.fields(slot, "slot", ("provider", "online", "home", "borrowers"))
        home = slot["home"]
        plan.names([home], "home")
        allowed = plan.names(slot["borrowers"], "borrowers")
        if home in allowed or any(r not in projects for r in [home, *allowed]):
            raise ValueError("invalid sharing policy")
        slots[name] = dict(provider=slot["provider"], online=slot["online"])
    probe = dict(version=1, minute=now, queue=[], claims=[], prs=[], completed=[],
                 observed=dict.fromkeys(("queue", "claims", "prs", "slots", "pressure"), observed),
                 history=dict(start=0, observed=None, events=[]), slots=slots,
                 pressure=capacity["pressure"], permitted=capacity["permitted"],
                 pools=capacity["pools"])
    Snapshot(probe)
    return probe


def occupancy(processes, capacity, projects, export, gaps):
    """Require explicit coverage. A claim alone says nothing about a physical slot."""
    for process in mapping(processes).values():
        if process is None:
            continue
        plan.fields(process, "process", ("role",), ("project", "issue"))
        role = process["role"]
        if role != "idle":
            if role not in ("implementation", "checks", "review", "adjudication"):
                raise ValueError("invalid role")
            plan.fields(process, "occupant", ("role", "project", "issue"))
            repo, issue = process["project"], process["issue"]
            plan.names([repo, issue], "occupant")
            if repo not in export["projects"]:
                raise ValueError("unknown project")
        elif len(process) != 1:
            raise ValueError("idle slot with occupant")
    if "processes" in gaps or "capacity" in gaps:
        return None
    slots = capacity["slots"]
    if set(processes) != set(slots) or None in processes.values():
        gaps["processes"] = "incomplete roster"
        return None
    rows = {}
    for name, process in sorted(processes.items()):
        slot = slots[name]
        repo = process.get("project")
        if repo and not projects[repo]["unknown"]:
            claims = export["projects"][repo]["dispatcher"]["claims"]
            if process["issue"] not in {c["issue"] for c in claims}:
                gaps["processes"] = "occupant without matching claim"
        rows[name] = dict(process, home=slot["home"], provider=slot["provider"], online=slot["online"])
    return rows


def vacancy(name, capacity, projects, export, probe):
    """Probe one return at a time. Refill has already checked ownership and budget."""
    queue, labels = [], {}
    slot = capacity["slots"][name]
    routes = capacity["routes"]
    for repo in [slot["home"], *sorted(set(slot["borrowers"]))]:
        route = routes[repo]
        independent = projects[repo]["inventory"]["independent_issues"]
        if not independent:
            continue
        # One witness suffices under the uniform project route. Dispatcher IDs
        # need not be numbers, so translate them only inside the idle probe.
        issue = independent[0]
        tasks = export["projects"][repo]["dispatcher"]["tasks"]
        task = next(t for t in tasks if t["issue"] == issue)
        key = f"{repo}#1"
        labels[key] = (repo, issue)
        queue.append(dict(issue=key, priority=task["priority"], waited=task.get("waited", 0),
                          requires=[], reads=task["reads"], writes=task["writes"],
                          approved=True, providers=route["providers"], turns=route["turns"]))

    result = planner.preview(dict(probe, queue=queue, slots={name: probe["slots"][name]}))
    row = result["slots"][name]
    if row["reason"] == "refresh":
        pool = capacity["permitted"][slot["provider"]]
        return dict(reason="refresh", options=None, quota=result["unknowns"]["quota." + pool])
    # Show one witness per eligible repository. Home has first refusal.
    fits = dict(labels[key] for key in row["ready"])
    home = slot["home"]
    if home in fits:
        fits = {home: fits[home]}
    options = [dict(project=r, issue=i, borrow=r != home) for r, i in fits.items()]
    return dict(reason=row["reason"], options=options)


def explain(export, observations, now):
    plan.fields(observations, "observations", (), ("intake", "processes", "capacity", "history"))
    gaps, ages = {}, {}
    projects, summary, history = inventory(export, observations.get("history"), now, gaps)
    intake, processes, capacity = [
        observation(observations.get(key), key, now, ages, gaps)
        for key in ("intake", "processes", "capacity")
    ]
    if intake is not None:
        flag(intake)
    if "intake" in gaps:
        intake = None
    rows = counts = None
    if capacity is not None:
        probe = capacity_probe(capacity, projects, now, observations["capacity"]["observed"], gaps)
    if processes is not None:
        rows = occupancy(processes, capacity, projects, export, gaps)
        if rows is not None:
            counts = Counter(row["role"] for row in rows.values())

    if intake is False:
        status = "blocked_intake"
    elif gaps:
        status = "stale_snapshot"
    elif rows and not counts["idle"]:
        status = "awaiting_adjudication" if counts["adjudication"] else "healthy_saturation"
    else:
        status = "no_eligible_capacity"
        for name, row in rows.items():
            if row["role"] != "idle":
                continue
            row.update(vacancy(name, capacity, projects, export, probe))
            if row["options"] is None:
                gaps["quota." + name] = row["quota"]
            elif row["options"]:
                status = "unused_eligible_capacity"
        if gaps and status == "no_eligible_capacity":
            status = "stale_snapshot"
    eligible = None if any(r["eligible"] is None for r in summary.values()) else sum(
        r["eligible"] for r in summary.values())
    return dict(version=1, dry_run=True, minute=now, status=status, intake_ok=intake,
                ages=ages, unknowns=gaps, history=history, projects=summary,
                eligible=eligible, roles=None if counts is None else dict(counts), slots=rows)


def render(report):
    intake = {True: "ok", False: "failed", None: "unknown"}[report["intake_ok"]]
    total = report["eligible"]
    yield (f"Minute {report['minute']}  {report['status']}  intake {intake}  "
           f"eligible {total if total is not None else 'unknown'}")
    history = report["history"]
    ages = dict(report["ages"], history=history["age"])
    yield "Observation ages (min) " + json.dumps(ages, sort_keys=True)
    for repo, project in report["projects"].items():
        last = project["latest_assignment"]
        when = (f"unknown ({history['problem']})" if history["problem"] else
                f"none in {history['window_minutes']} min window" if last is None else
                f"minute {last} ({report['minute'] - last} min ago)")
        stock = ("unknown" if project["eligible"] is None else
                 f"{project['eligible']} eligible, {project['independent']} independent")
        yield f"{repo}  {stock}  latest assignment {when}"
    for name, row in (report["slots"] or {}).items():
        if row["role"] != "idle":
            detail = f"{row['role']} {row['project']} {ascii(row['issue'])}"
        else:
            detail = "idle " + row.get("reason", "unassessed")
            for option in row.get("options") or []:
                action = "borrow" if option["borrow"] else "home"
                detail += f"  {action} {option['project']} {ascii(option['issue'])}"
        yield f"{name} [{row['home']}]  {detail}"
    for source, reason in report["unknowns"].items():
        if isinstance(reason, dict):
            reason = ", ".join(f"{k} {v}" for k, v in sorted(reason.items()))
        yield f"Unknown {source} ({reason})"


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("export", type=Path, help="queue_export stdout")
    parser.add_argument("observations", type=Path, help="authorized local observations")
    parser.add_argument("--minute", required=True, type=int)
    parser.add_argument("--json", action="store_true")
    args = parser.parse_args()
    try:
        inputs = [json.loads(path.read_text(encoding="utf-8"), object_pairs_hook=plan.unique)
                  for path in (args.export, args.observations)]
        report = explain(*inputs, args.minute)
    except (ValueError, TypeError, OSError, RecursionError, OverflowError):
        parser.error("cannot read or validate local observations or queue export")
    print(json.dumps(report, indent=2, sort_keys=True) if args.json else "\n".join(render(report)))


if __name__ == "__main__":
    main()
