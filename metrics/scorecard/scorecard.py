"""Build a delivery and rework scorecard from synthetic events. No external actions."""
import argparse
import json
import re
from pathlib import Path

SAMPLE = Path(__file__).with_name("fixtures") / "events.jsonl"
NAME = re.compile(r"[A-Za-z0-9][A-Za-z0-9._/#:-]*")
USD = re.compile(r"[0-9]+(\.[0-9]{1,6})?")
BASES = ("estimated", "actual")
# Fields each kind accepts besides id, issue, minute and kind.
FIELDS = {
    "queued": (),
    "started": ("attempt",),
    "stopped": ("attempt",),
    "cost": ("attempt", "basis", "usd"),
    "passed": ("change",),
    "failed": ("change",),
    "review_requested": ("change",),
    "review": ("change",),
    "landed": ("change", "into"),
    "accepted": ("changes",),
    "reopened": (),
    "intervention": (),
}


def is_name(value):
    return isinstance(value, str) and NAME.fullmatch(value) is not None


def validate(event):
    if not isinstance(event, dict):
        raise ValueError("expected a JSON object")
    if not is_name(event.get("id")):
        raise ValueError("expected a plain string id")
    where = "event " + event["id"] + ": "
    kind = event.get("kind")
    if not isinstance(kind, str) or kind not in FIELDS:
        raise ValueError(where + "unexpected kind")
    unknown = set(event) - {"id", "issue", "minute", "kind"} - set(FIELDS[kind])
    if unknown:
        raise ValueError(where + "unexpected fields " + ", ".join(sorted(unknown)))
    if type(event.get("minute")) is not int or event["minute"] < 0:
        raise ValueError(where + "expected a nonnegative integer minute")
    for field in ("issue", "attempt", "change", "into"):
        if (field in event or field == "issue") and not is_name(event.get(field)):
            raise ValueError(where + "expected a plain string " + field)
    if "changes" in event:
        names = event["changes"]
        if not isinstance(names, list) or not names or not all(map(is_name, names)):
            raise ValueError(where + "expected a nonempty list of changes")
    if kind == "cost":
        if event.get("basis") not in BASES:
            raise ValueError(where + "basis must be estimated or actual")
        if not isinstance(event.get("usd"), str) or not USD.fullmatch(event["usd"]):
            raise ValueError(where + "usd must be a decimal string with at most 6 places")
    return where


def new_issue():
    return dict(
        queued=None, attempts={}, changes=set(), checks=[], unstarted=False,
        requests={}, waits=[], reviews=0, unmatched_reviews=0, retries=0,
        parallel=0, interventions=0, acceptances=[], reopened=0,
    )


def has_run(attempt):
    """An attempt with only an estimate is still a plan."""
    return attempt["start"] is not None or attempt["stop"] is not None or "actual" in attempt["costs"]


def names_in(event, row, field, plural=None):
    """Return the named attempts or changes, or a placeholder no event can name."""
    issue = event["issue"]
    if field in event:
        names = [event[field]]
    elif plural in event:
        names = event[plural]
    else:
        names = [issue + " unnamed"]
    used = set(row[field + "s"]) | set(names)
    if issue + " unnamed" in used and len(used) > 1:
        raise ValueError("issue " + issue + " mixes named and unnamed " + field + "s")
    return names


def collect(events):
    issues, seen = {}, {}
    contents, landed, reached = {}, {}, {}
    last = 0
    for event in events:
        where = validate(event)
        if event["id"] in seen:
            if event != seen[event["id"]]:
                raise ValueError(where + "conflicting event ID")
            continue
        seen[event["id"]] = event
        minute, kind = event["minute"], event["kind"]
        if minute < last:
            raise ValueError(where + "expected ordered minutes")
        last = minute
        position = len(seen)
        row = issues.setdefault(event["issue"], new_issue())
        attempts = row["attempts"]

        if kind in ("started", "stopped", "cost"):
            name = names_in(event, row, "attempt")[0]
            attempt = attempts.setdefault(name, dict(start=None, stop=None, costs={}))
            if kind == "started":
                if has_run(attempt):
                    raise ValueError(where + "attempt has already run")
                others = [a for a in attempts.values() if a is not attempt and has_run(a)]
                if any(a["stop"] is None for a in others):
                    row["parallel"] += 1
                elif others:
                    row["retries"] += 1
                attempt["start"] = minute
            elif kind == "stopped":
                if attempt["stop"] is not None:
                    raise ValueError(where + "attempt already stopped")
                attempt["stop"] = minute
            else:
                whole, _, part = event["usd"].partition(".")
                micros = int(whole) * 10**6 + int(part.ljust(6, "0"))
                costs = attempt["costs"]
                costs[event["basis"]] = costs.get(event["basis"], 0) + micros
        elif kind == "queued":
            if row["queued"] is not None or row["changes"] or any(map(has_run, attempts.values())):
                raise ValueError(where + "issue already queued or started")
            row["queued"] = minute
        elif kind == "intervention":
            row["interventions"] += 1
        elif kind == "reopened":
            row["reopened"] += 1
            row["acceptances"] = []
        else:
            names = names_in(event, row, "change", "changes")
            row["changes"].update(names)
            change = names[0]
            if not any(map(has_run, attempts.values())):
                row["unstarted"] = True
            if kind in ("passed", "failed"):
                row["checks"].append((position, kind))
            elif kind == "review_requested":
                row["requests"].setdefault(change, minute)
            elif kind == "review":
                row["reviews"] += 1
                if change in row["requests"]:
                    row["waits"].append((row["requests"].pop(change), minute))
                else:
                    row["unmatched_reviews"] += 1
            elif kind == "accepted":
                row["acceptances"].append((minute, names))
            else:
                if change in landed:
                    raise ValueError(where + "change already landed")
                landed[change] = position
                carried = contents.setdefault(change, {change})
                if "into" not in event:
                    for name in carried:
                        reached.setdefault(name, minute)
                elif event["into"] == change:
                    raise ValueError(where + "change cannot land into itself")
                else:
                    contents.setdefault(event["into"], {event["into"]}).update(carried)
    return issues, set(contents), landed, reached, last, len(seen)


def covered_minutes(intervals):
    """Length of the union, so overlapping intervals count once."""
    total, end = 0, 0
    for start, stop in sorted(intervals):
        total += max(0, stop - max(start, end))
        end = max(end, stop)
    return total


def measure(status, minutes=None, **extra):
    return dict(status=status, minutes=minutes, **extra)


def score_issue(row, landed, reached, as_of):
    recorded = list(row["attempts"].values())
    attempts = [a for a in recorded if has_run(a)]
    lost_start = row["unstarted"] or any(a["start"] is None for a in attempts)

    if lost_start or (attempts and row["queued"] is None):
        queue = measure("missing")
    elif row["queued"] is None:
        queue = measure("not_applicable")
    elif attempts:
        first = min(a["start"] for a in attempts)
        queue = measure("observed", first - row["queued"])
    else:
        queue = measure("open", as_of - row["queued"])

    if not attempts or lost_start:
        status = "missing" if lost_start else "not_applicable"
        active = measure(status, worker_minutes=None)
        retries = dict(status=status, count=None, parallel=None)
    else:
        spans = [(a["start"], as_of if a["stop"] is None else a["stop"]) for a in attempts]
        is_open = any(a["stop"] is None for a in attempts)
        active = measure(
            "open" if is_open else "observed",
            covered_minutes(spans),
            worker_minutes=sum(stop - start for start, stop in spans),
        )
        retries = dict(status="observed", count=row["retries"], parallel=row["parallel"])

    if row["unmatched_reviews"]:
        review = measure("missing")
    elif row["requests"]:
        waits = row["waits"] + [(start, as_of) for start in row["requests"].values()]
        review = measure("open", covered_minutes(waits))
    elif row["waits"]:
        review = measure("observed", covered_minutes(row["waits"]))
    else:
        review = measure("not_applicable")
    review["reviews"] = row["reviews"]

    # A landing before the first recorded check means an earlier check may be lost.
    first, result = row["checks"][0] if row["checks"] else (None, None)
    if result and not any(landed.get(c, first) < first for c in row["changes"]):
        first_check = dict(status="observed", result=result)
    else:
        first_check = dict(status="missing" if row["changes"] else "not_applicable", result=None)

    arrivals = [reached[c] for c in row["changes"] if c in reached]
    accepted = [
        max([minute] + [reached[c] for c in names])
        for minute, names in row["acceptances"]
        if all(c in reached for c in names)
    ]
    return dict(
        queue_time=queue,
        active_time=active,
        review_delay=review,
        first_check=first_check,
        retries=retries,
        interventions=row["interventions"],
        landed_minute=min(arrivals, default=None),
        accepted_minute=min(accepted, default=None),
        verified_off_default=bool(row["acceptances"]) and not accepted,
        reopened=row["reopened"],
        cost={basis: total_cost(recorded, basis) for basis in BASES},
    )


def total_cost(attempts, basis):
    amounts = [a["costs"][basis] for a in attempts if basis in a["costs"]]
    micros = sum(amounts)
    usd = "%d.%06d" % divmod(micros, 10**6) if amounts else None
    return dict(usd=usd, attempts_covered=len(amounts), attempts=len(attempts))


def coverage(rows):
    counts = {s: sum(r["status"] == s for r in rows) for s in ("observed", "open", "missing")}
    return dict(applicable=sum(counts.values()), **counts)


def median(values):
    if not values:
        return None
    values = sorted(values)
    middle = values[(len(values) - 1) // 2] + values[len(values) // 2]
    return middle // 2 if middle % 2 == 0 else middle / 2


def summarize_time(rows):
    minutes = [r["minutes"] for r in rows if r["status"] == "observed"]
    return dict(coverage(rows), total_minutes=sum(minutes), median_minutes=median(minutes))


def build(events, as_of=None):
    """Return the scorecard. as_of closes the observation window, by default at the last event."""
    raw, stacked, landed, reached, last, count = collect(events)
    if as_of is None:
        as_of = last
    if type(as_of) is not int or as_of < last:
        raise ValueError("as-of must be an integer minute at or after the last event")
    issues = {name: score_issue(raw[name], landed, reached, as_of) for name in sorted(raw)}
    rows = list(issues.values())

    def column(field):
        return [r[field] for r in rows]

    active = summarize_time(column("active_time"))
    active["worker_minutes"] = sum(
        r["worker_minutes"] for r in column("active_time") if r["status"] == "observed"
    )
    retries = [r for r in column("retries") if r["status"] == "observed"]
    changes = stacked.union(*(r["changes"] for r in raw.values()))
    attempts = [a for r in raw.values() for a in r["attempts"].values()]
    on_default = sum(m is not None for m in column("landed_minute"))
    accepted = sum(m is not None for m in column("accepted_minute"))
    summary = dict(
        issues=len(rows),
        queue_time=summarize_time(column("queue_time")),
        active_time=active,
        review_delay=dict(
            summarize_time(column("review_delay")),
            reviews=sum(r["reviews"] for r in column("review_delay")),
        ),
        first_check=dict(
            coverage(column("first_check")),
            passed=sum(r["result"] == "passed" for r in column("first_check")),
        ),
        retries=dict(
            coverage(column("retries")),
            count=sum(r["count"] for r in retries),
            parallel=sum(r["parallel"] for r in retries),
        ),
        interventions=dict(
            count=sum(column("interventions")),
            issues=sum(n > 0 for n in column("interventions")),
        ),
        outcomes=dict(
            landed=on_default,
            accepted=accepted,
            landed_not_accepted=on_default - accepted,
            verified_off_default=sum(column("verified_off_default")),
            reopened=sum(n > 0 for n in column("reopened")),
        ),
        changes=dict(
            total=len(changes),
            on_default=len(changes & set(reached)),
            landed_elsewhere=len(changes & set(landed) - set(reached)),
            not_landed=len(changes - set(landed)),
        ),
        cost={basis: total_cost(attempts, basis) for basis in BASES},
    )
    return dict(as_of_minute=as_of, events=count, summary=summary, issues=issues)


def to_json(card):
    return json.dumps(card, indent=2, sort_keys=True) + "\n"


def table(header, rows):
    lines = [header, ["---"] * len(header)] + rows
    return ["| " + " | ".join(map(str, line)) + " |" for line in lines] + [""]


def show(value):
    return "-" if value is None else value


def show_measure(row, key="minutes"):
    if row["status"] == "observed":
        return row[key]
    if row["status"] == "open":
        return "%d so far" % row[key]
    return row["status"].replace("_", " ")


def show_usd(row):
    return row["usd"] or ("missing" if row["attempts"] else "not applicable")


def show_cost(row):
    covered = " (%d of %d)" % (row["attempts_covered"], row["attempts"]) if row["attempts"] else ""
    return show_usd(row) + covered


def to_markdown(card):
    total, outcomes = card["summary"], card["summary"]["outcomes"]
    issues, checks, retries = total["issues"], total["first_check"], total["retries"]
    changes, active = total["changes"], total["active_time"]
    lines = [
        "# Delivery and rework scorecard", "",
        "Observed through minute %d. %d issues, %d events. Definitions are in the scorecard README."
        % (card["as_of_minute"], issues, card["events"]), "",
        "## Outcomes", "",
    ]
    lines += table(["Outcome", "Issues", "Of"], [
        ["Landed on the default branch", outcomes["landed"], issues],
        ["Accepted", outcomes["accepted"], issues],
        ["Landed, not accepted", outcomes["landed_not_accepted"], outcomes["landed"]],
        ["Verified, not on the default branch", outcomes["verified_off_default"], issues],
        ["Reopened", outcomes["reopened"], issues],
        ["With a recorded intervention", total["interventions"]["issues"], issues],
    ])
    lines += [
        "Changes: %d. On the default branch: %d. Landed only on another branch: %d. Not landed: %d."
        % (changes["total"], changes["on_default"], changes["landed_elsewhere"], changes["not_landed"]),
        "", "## Time in minutes", "",
        "Totals and medians cover observed issues only. Open and missing issues are left out.", "",
    ]
    times = [("Queue time", "queue_time"), ("Active time", "active_time"), ("Review delay", "review_delay")]
    lines += table(
        ["Measure", "Total", "Median", "Observed", "Open", "Missing", "Applicable"],
        [[label, total[key]["total_minutes"], show(total[key]["median_minutes"]), total[key]["observed"],
          total[key]["open"], total[key]["missing"], total[key]["applicable"]] for label, key in times],
    )
    lines += [
        "Worker minutes over the same observed issues: %d. Overlapping workers each count here."
        % active["worker_minutes"],
        "", "## Rework", "",
        "- First check passed on %d of %d observed issues. Missing: %d."
        % (checks["passed"], checks["observed"], checks["missing"]),
        "- Retries: %d. Parallel attempts: %d. Observed issues: %d. Missing: %d."
        % (retries["count"], retries["parallel"], retries["observed"], retries["missing"]),
        "- Recorded interventions: %d." % total["interventions"]["count"],
        "- Completed reviews: %d." % total["review_delay"]["reviews"],
        "", "## Cost in USD", "",
        "Estimated and actual costs may cover different attempts. Do not add them.", "",
    ]
    lines += table(["Basis", "Recorded", "Attempts covered", "Attempts"], [
        [basis.capitalize(), show_usd(total["cost"][basis]),
         total["cost"][basis]["attempts_covered"], total["cost"][basis]["attempts"]] for basis in BASES
    ])
    lines += ["## Issues", "", "Landed and accepted show the minute each was reached. "
              "Costs show the attempts covered.", ""]
    lines += table(
        ["Issue", "Queue", "Active", "Worker", "Review", "First check", "Retries", "Parallel",
         "Interventions", "Landed", "Accepted", "Reopened", "Estimated", "Actual"],
        [["`%s`" % name, show_measure(r["queue_time"]), show_measure(r["active_time"]),
          show_measure(r["active_time"], "worker_minutes"), show_measure(r["review_delay"]),
          show_measure(r["first_check"], "result"), show_measure(r["retries"], "count"),
          show_measure(r["retries"], "parallel"), r["interventions"],
          show(r["landed_minute"]), show(r["accepted_minute"]), r["reopened"],
          show_cost(r["cost"]["estimated"]), show_cost(r["cost"]["actual"])]
         for name, r in card["issues"].items()],
    )
    return "\n".join(lines)


def load(path):
    events = []
    with open(path, encoding="utf-8") as stream:
        for number, line in enumerate(stream, 1):
            if line.strip():
                try:
                    events.append(json.loads(line))
                except json.JSONDecodeError as error:
                    raise ValueError("line %d: %s" % (number, error)) from error
    return events


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("events", nargs="?", default=SAMPLE, help="JSON Lines file (default: the fixture)")
    parser.add_argument("--format", choices=("json", "markdown"), default="markdown")
    parser.add_argument("--as-of", type=int, help="last observed minute (default: the last event)")
    args = parser.parse_args()
    try:
        result = build(load(args.events), args.as_of)
    except (OSError, ValueError) as error:
        parser.error(str(error))
    print({"json": to_json, "markdown": to_markdown}[args.format](result), end="")
