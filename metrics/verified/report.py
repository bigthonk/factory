"""Report accepted issues, merge volume and seven-day regressions. Offline, no external actions."""
import argparse
import json
import re
from collections import Counter
from datetime import datetime, timedelta
from pathlib import Path

from metrics.scorecard.scorecard import is_name, load, table, to_json

FIXTURES = Path(__file__).with_name("fixtures")
WINDOW_DAYS = 7
STAMP = "%Y-%m-%dT%H:%M:%SZ"
COMMON = {"id", "repository", "kind", "at", "recorded_at"}
# Required and optional fields of each kind, besides the common ones.
KINDS = {
    "accepted": ({"issue", "pulls"}, {"evidence"}),
    "passed": ({"issue", "pull"}, set()),
    "failed": ({"issue", "pull"}, set()),
    "intervention": ({"issue"}, {"minutes"}),
    "reopened": ({"issue"}, set()),
    "follow_up": ({"issue", "pull"}, set()),
    "reverted": ({"pull"}, {"by"}),
    "watched": (set(), set()),
}
REGRESSIONS = ("reopened", "reverted", "follow_up")
WINDOWS = ("pending", "regressed", "clean", "unclear")
LANDINGS = ("landed", "unknown", "not_on_default", "not_merged")
UNDATED = "accepted, but the landing time is unknown"
LINKS = ("accepted", "rework", "unverified", "uncertain_link", "no_link")


def is_time(value):
    """Accept the UTC form that #9 uses. It sorts as text."""
    if not isinstance(value, str) or not re.fullmatch(r"2\d{3}-\d\d-\d\dT\d\d:\d\d:\d\dZ", value):
        return False
    try:
        datetime.strptime(value, STAMP)
    except ValueError:
        return False
    return True


def is_number(value):
    return type(value) is int and value > 0


def is_plain(value):
    """Accept a short name. A link could be private, so it is refused."""
    return is_name(value) and "://" not in value


def add_days(stamp, days):
    return (datetime.strptime(stamp, STAMP) + timedelta(days=days)).strftime(STAMP)


def week_of(stamp):
    """Return the Monday that starts the UTC week."""
    day = datetime.strptime(stamp, STAMP)
    return (day - timedelta(days=day.weekday())).strftime("%Y-%m-%d")


# Input ----------------------------------------------------------------------------

def validate(event):
    if not isinstance(event, dict) or not is_name(event.get("id")):
        raise ValueError("expected a JSON object with a plain string id")
    where = "event " + event["id"] + ": "
    kind = event.get("kind")
    if not isinstance(kind, str) or kind not in KINDS:
        raise ValueError(where + "unexpected kind")
    required, optional = KINDS[kind]
    if not COMMON | required <= set(event) <= COMMON | required | optional:
        raise ValueError(where + "missing or unexpected fields")
    pulls, minutes = event.get("pulls", [1]), event.get("minutes", 0)
    checks = {
        "repository": is_plain(event["repository"]),
        "at": is_time(event["at"]),
        "recorded_at": is_time(event["recorded_at"]) and event["recorded_at"] >= str(event["at"]),
        "issue": is_number(event.get("issue", 1)),
        "pull": is_number(event.get("pull", 1)),
        "by": is_number(event.get("by", 1)),
        "pulls": isinstance(pulls, list) and bool(pulls) and all(map(is_number, pulls)),
        "minutes": type(minutes) is int and minutes >= 0,
        "evidence": is_plain(event.get("evidence", "none")),
    }
    for field, good in checks.items():
        if not good:
            raise ValueError(where + "invalid " + field)


def read_log(events):
    """Validate every record and drop exact redeliveries."""
    seen = {}
    for event in events:
        validate(event)
        if seen.setdefault(event["id"], event) != event:
            raise ValueError("event %s: conflicting event ID" % event["id"])
    return list(seen.values())


def read_snapshot(record):
    """Keep the fields of a #9 result that this report uses."""
    try:
        name, read_at, outcomes = record["repository"], record["read_at"], record["outcomes"]
        if not is_plain(name) or not is_time(read_at):
            raise ValueError
        pulls, issues = {}, {}
        for number, row in outcomes["pulls"].items():
            landing = row["landing"]
            if landing["state"] not in LANDINGS or not all(
                    landing[key] is None or is_time(landing[key]) for key in ("at", "not_before")):
                raise ValueError
            pulls[int(number)] = dict(
                merged=row["state"] == "merged", landing=landing["state"], at=landing["at"],
                not_before=landing["not_before"], via=landing["via"],
                has_checks=row["checks"]["verdict"] != "missing" or bool(row["checks"]["other_green_revisions"]),
                unresolved=row["unresolved_references"])
        for number, row in outcomes["issues"].items():
            ties = {tie["pull"]: tie["strength"] for tie in row["associations"]}
            if not set(ties) <= set(pulls) or type(row["reopens"]) is not int:
                raise ValueError
            issues[int(number)] = dict(
                status=row["status"], reopens=row["reopens"],
                firm={pull for pull, strength in ties.items() if strength != "uncertain"},
                loose={pull for pull, strength in ties.items() if strength == "uncertain"},
                unnamed=row["unidentified_links"] + len(row["unidentified_commits"]))
    except (KeyError, TypeError, AttributeError, ValueError) as error:
        raise ValueError("unexpected shape in a #9 outcomes record") from error
    return name, dict(read_at=read_at, pulls=pulls, issues=issues)


def latest_snapshots(records, as_of):
    chosen, seen = {}, {}
    for record in records:
        name, snapshot = read_snapshot(record)
        if seen.setdefault((name, snapshot["read_at"]), snapshot) != snapshot:
            raise ValueError("two different outcomes for %s at %s" % (name, snapshot["read_at"]))
        if snapshot["read_at"] <= as_of and (
                name not in chosen or snapshot["read_at"] > chosen[name]["read_at"]):
            chosen[name] = snapshot
    return chosen


# One repository -------------------------------------------------------------------

class Repository:
    """Join one #9 snapshot with the log records about the same repository."""

    def __init__(self, name, snapshot, events):
        self.name, self.pulls, self.issues = name, snapshot["pulls"], snapshot["issues"]
        self.read_at = snapshot["read_at"]
        self.events = events
        watched = max((e["at"] for e in self.of("watched")), default=None)
        self.observed_through = watched and min(watched, self.read_at)
        # A revert of a pull request also takes out whatever it carried to the default branch.
        self.reverts = {}
        for event in self.of("reverted"):
            when = self.landed_at(event.get("by")) or event["at"]
            for number, pull in self.pulls.items():
                if event["pull"] in (number, pull["via"]):
                    self.reverts.setdefault(number, set()).add((when, event["pull"], event.get("by")))

    def of(self, *kinds, issue=None):
        return [e for e in self.events if e["kind"] in kinds and issue in (None, e.get("issue"))]

    def landed_at(self, pull):
        return self.pulls[pull]["at"] if pull in self.pulls else None

    def judge(self, event, reopens):
        """Return (delivery time, None) if an acceptance record stands, else (None, reason)."""
        if "evidence" not in event:
            return None, "acceptance has no evidence"
        if any(self.pulls.get(p, {}).get("landing") != "landed" for p in event["pulls"]):
            return None, "acceptance names a pull request not shown on the default branch"
        dates = [self.landed_at(p) for p in event["pulls"]]
        if None in dates:
            return None, UNDATED
        at = max(event["at"], *dates)
        if any(event["at"] <= reopen < at for reopen in reopens):
            return None, "reopened before the accepted change landed"
        if any(when < at for p in event["pulls"] for when, _, _ in self.reverts.get(p, ())):
            return None, "acceptance names a reverted pull request"
        return at, None

    def score(self, number):
        issue = self.issues[number]
        reopens = {e["at"] for e in self.of("reopened", issue=number)}
        dated = sum(at <= self.read_at for at in reopens)
        if dated > issue["reopens"]:
            raise ValueError("%s#%d: the log has more reopens than GitHub" % (self.name, number))
        claims = sorted(self.of("accepted", issue=number), key=lambda e: (e["at"], e["recorded_at"], e["id"]))
        linked = set(issue["firm"])
        standing, problems = [], []
        for event in claims:
            at, problem = self.judge(event, reopens)
            if "evidence" in event:
                linked.update(event["pulls"])
            if at:
                standing.append((at, event["recorded_at"], event["id"], event))
            else:
                problems.append(problem)
        row = dict(
            repository=self.name, issue=number, github_status=issue["status"], state="accepted",
            reason=None, accepted_at=None, week=None, evidence=None, evidence_recorded_at=None,
            late_evidence=False, pulls=[], window=None, regressions=[],
            interventions=self.interventions(number), first_check=None)
        if not standing:
            landings = {self.pulls[p]["landing"] for p in linked if p in self.pulls}
            row["reason"] = problems[-1] if problems else "no acceptance record"
            if UNDATED in problems:
                row["state"], row["reason"] = "unclear", UNDATED
            elif "landed" in landings:
                row["state"] = "unverified"
            elif "unknown" in landings or issue["status"] == "unknown":
                row["state"], row["reason"] = "unclear", "GitHub evidence does not show whether work landed"
            else:
                row["state"] = "not_landed"
            return row
        start, recorded, _, first = min(standing, key=lambda item: item[:3])
        named = {p for item in standing for p in item[3]["pulls"]}
        row.update(
            accepted_at=start, week=week_of(start), evidence=first["evidence"],
            evidence_recorded_at=recorded, pulls=sorted(named),
            late_evidence=recorded >= add_days(week_of(start) + "T00:00:00Z", 7),
            first_check=self.first_check(number, linked))
        row["regressions"] = self.regressions(number, linked, first["pulls"], reopens, start)
        row["window"] = self.window(row, linked, named, issue["reopens"] - dated)
        return row

    def regressions(self, number, linked, delivered, reopens, start):
        """List what went wrong at or after the first acceptance, wherever the issue is now.

        A fix or revert named in that acceptance was part of the delivery, not a regression.
        """
        found = {("reopened", at, None) for at in reopens}
        found |= {("reverted", at, pull) for p in linked for at, pull, by in self.reverts.get(p, ())
                  if by not in delivered}
        found |= {("follow_up", self.landed_at(e["pull"]) or e["at"], e["pull"])
                  for e in self.of("follow_up", issue=number) if e["pull"] not in delivered}
        end = add_days(start, WINDOW_DAYS)
        return [dict(kind=kind, at=at, pull=pull, in_window=at < end)
                for kind, at, pull in sorted(found, key=lambda item: (item[1], item[0], item[2] or 0))
                if at >= start]

    def window(self, row, linked, named, undated_reopens):
        start, end = row["accepted_at"], add_days(row["accepted_at"], WINDOW_DAYS)
        regressed = any(r["in_window"] for r in row["regressions"])
        explained = named | {e["pull"] for e in self.of("follow_up", issue=row["issue"])}
        explained |= {by for p in linked for _, _, by in self.reverts.get(p, ())}
        loose_ends = []
        if undated_reopens:
            loose_ends.append("GitHub shows a reopen that the log does not date")
        # A pull request that landed together with the accepted work came from the same stack.
        for number in sorted(linked - explained):
            pull = self.pulls.get(number, {})
            if pull.get("landing") in ("landed", "unknown") and (
                    start < pull["at"] < end if pull["at"] else (pull["not_before"] or "") < end):
                loose_ends.append("pull request %d may have landed in the window and is not classified" % number)
        if not self.observed_through or self.observed_through < end:
            status = "pending"
        else:
            status = "regressed" if regressed else "unclear" if loose_ends else "clean"
        return dict(status=status, ends_at=end, regressed=regressed, loose_ends=loose_ends)

    def first_check(self, number, linked):
        """Follow #4. The first check counts across all pull requests, and gaps make it missing."""
        checks = self.of("passed", "failed", issue=number)
        first = min((e["at"] for e in checks), default=None)
        results = {e["kind"] for e in checks if e["at"] == first}
        if len(results) != 1:
            return "missing"
        logged = {e["pull"] for e in checks}
        opened = min(e["pull"] for e in checks if e["at"] == first)
        for p in linked & set(self.pulls):
            pull = self.pulls[p]
            landed_first = pull["landing"] in ("landed", "unknown") and (
                (pull["at"] or pull["not_before"] or "") < first)
            # Numbers follow creation order, so a lower one may hide an earlier check.
            if landed_first or (p < opened and p not in logged and pull["has_checks"]):
                return "missing"
        return results.pop()

    def interventions(self, number):
        """Add up people's minutes. A record of zero minutes says that nobody stepped in."""
        minutes = [e.get("minutes") for e in self.of("intervention", issue=number)]
        known = [m for m in minutes if m is not None]
        status = "missing" if not minutes else "observed" if len(known) == len(minutes) else "incomplete"
        return dict(status=status, count=sum(m != 0 for m in minutes), minutes=sum(known),
                    without_minutes=len(minutes) - len(known))

    def merges(self, rows):
        """Give every merged pull request one place, by the best evidence for it."""
        accepted = {p for row in rows for p in row["pulls"]}
        rework = {e["pull"] for e in self.of("follow_up") if e["issue"] in self.issues}
        rework |= {e.get("by") for e in self.of("reverted") if e["pull"] in self.pulls}
        firm = set().union(*(issue["firm"] for issue in self.issues.values()))
        firm |= {p for e in self.of("accepted") if "evidence" in e and e["issue"] in self.issues
                 for p in e["pulls"]}
        loose = set().union(*(issue["loose"] for issue in self.issues.values()))
        result = []
        for number, pull in sorted(self.pulls.items()):
            if pull["merged"]:
                link = next((name for name, group in zip(LINKS, (accepted, rework, firm, loose))
                             if number in group), "no_link")
                result.append(dict(
                    repository=self.name, pull=number, link=link, landing=pull["landing"],
                    week=week_of(pull["at"]) if pull["at"] else None,
                    unresolved_references=pull["unresolved"]))
        return result

    def unmatched(self):
        """List log records about issues or pull requests that the snapshot does not have."""
        for event in self.events:
            pulls = event.get("pulls", []) + [event[key] for key in ("pull", "by") if key in event]
            if event.get("issue") not in {None, *self.issues}:
                yield dict(id=event["id"], repository=self.name, reason="issue not in the outcomes")
            elif not set(pulls) <= set(self.pulls):
                yield dict(id=event["id"], repository=self.name, reason="pull request not in the outcomes")


# Totals ---------------------------------------------------------------------------

def summarize(rows, merges):
    accepted = [row for row in rows if row["state"] == "accepted"]
    windows = Counter(row["window"]["status"] for row in accepted)
    checks = Counter(row["first_check"] for row in accepted)
    people = [row["interventions"] for row in accepted]
    in_window = [{r["kind"] for r in row["regressions"] if r["in_window"]} for row in accepted]
    return dict(
        accepted_issues=len(accepted),
        late_evidence=sum(row["late_evidence"] for row in accepted),
        landed_pulls=sum(merge["landing"] == "landed" for merge in merges),
        windows={status: windows[status] for status in WINDOWS},
        pending_with_regression=sum(
            row["window"]["status"] == "pending" and row["window"]["regressed"] for row in accepted),
        # An issue can appear under several kinds, so these do not add up to regressed issues.
        issues_by_regression={kind: sum(kind in kinds for kinds in in_window) for kind in REGRESSIONS},
        issues_regressed_later=sum(
            any(not r["in_window"] for r in row["regressions"]) for row in accepted),
        first_check=dict(passed=checks["passed"], observed=checks["passed"] + checks["failed"],
                         missing=checks["missing"]),
        interventions=dict(
            minutes=sum(p["minutes"] for p in people), count=sum(p["count"] for p in people),
            without_minutes=sum(p["without_minutes"] for p in people),
            issues={status: sum(p["status"] == status for p in people)
                    for status in ("observed", "incomplete", "missing")}),
    )


def build(outcomes, events, as_of=None):
    """Return the report. as_of leaves out anything recorded later, by default nothing."""
    events = read_log(events)
    if as_of is None:
        reads = [read_snapshot(record)[1]["read_at"] for record in outcomes]
        as_of = max(reads + [e["recorded_at"] for e in events], default="")
    if not is_time(as_of):
        raise ValueError("as-of must be a UTC time such as 2026-01-20T00:00:00Z")
    snapshots = latest_snapshots(outcomes, as_of)
    if not snapshots:
        raise ValueError("no outcomes were read by " + as_of)
    known = [e for e in events if e["recorded_at"] <= as_of]
    rows, merges, repositories = [], [], {}
    unmatched = [dict(id=e["id"], repository=e["repository"], reason="repository has no outcomes")
                 for e in known if e["repository"] not in snapshots]
    unnamed = []
    for name in sorted(snapshots):
        repository = Repository(name, snapshots[name], [e for e in known if e["repository"] == name])
        own = [repository.score(number) for number in sorted(repository.issues)]
        merged = repository.merges(own)
        repositories[name] = dict(
            read_at=repository.read_at, observed_through=repository.observed_through,
            **summarize(own, merged))
        rows += own
        merges += merged
        unmatched += repository.unmatched()
        unnamed += [dict(repository=name, issue=number, count=issue["unnamed"])
                    for number, issue in sorted(repository.issues.items()) if issue["unnamed"]]
    landed = [merge for merge in merges if merge["landing"] == "landed"]
    keys = {(item["repository"], item["week"]) for item in rows if item["week"]}
    keys |= {(item["repository"], item["week"]) for item in landed}
    cohorts = [
        dict(repository=name, week=week, **summarize(
            [r for r in rows if (r["repository"], r["week"]) == (name, week)],
            [m for m in landed if (m["repository"], m["week"]) == (name, week)]))
        for name, week in sorted(keys, key=lambda key: (key[1] or "undated", key[0]))]
    states = Counter(row["state"] for row in rows)
    links = {link: [m for m in merges if m["link"] == link] for link in LINKS}
    return dict(
        as_of=as_of, window_days=WINDOW_DAYS, records=len(known), recorded_later=len(events) - len(known),
        summary=dict(
            summarize(rows, merges),
            issues={state: states[state] for state in ("accepted", "unverified", "unclear", "not_landed")},
            merged_pulls={link: dict(merged=len(group), on_default=sum(m["landing"] == "landed" for m in group))
                          for link, group in links.items()}),
        repositories=repositories, cohorts=cohorts, issues=rows, merged_pulls=merges,
        unnamed_links=unnamed, unmatched_records=sorted(unmatched, key=lambda u: u["id"]))


# Markdown -------------------------------------------------------------------------

def share(part, whole):
    return "%d of %d" % (part, whole) if whole else "none observed"


def show_regressed(row):
    windows = row["windows"]
    return share(windows["regressed"], windows["regressed"] + windows["clean"])


def show_regressions(row):
    return ", ".join(
        "%s %s%s" % (r["kind"].replace("_", "-"), r["at"][:10], "" if r["in_window"] else " (later)")
        for r in row["regressions"]) or "-"


def show_minutes(people):
    if people["status"] == "missing":
        return "missing"
    return "%d%s" % (people["minutes"], " (incomplete)" if people["status"] == "incomplete" else "")


def to_markdown(report):
    total = report["summary"]
    issues, pulls, windows = total["issues"], total["merged_pulls"], total["windows"]
    checks, people = total["first_check"], total["interventions"]
    name = "`{repository}#{issue}`".format
    lines = [
        "# Accepted issues and seven-day regressions", "",
        "As of %s, from %d log records. Definitions are in the README."
        % (report["as_of"], report["records"]), "",
        "## Issues", "",
    ]
    lines += table(["State", "Issues"], [
        ["Accepted with evidence", issues["accepted"]],
        ["Landed, not verified", issues["unverified"]],
        ["Unclear", issues["unclear"]],
        ["Not landed", issues["not_landed"]],
    ])
    lines += ["## Merged pull requests", ""]
    labels = ("Named in a standing acceptance", "Later fix or revert", "Issue link, no standing acceptance",
              "Uncertain issue link", "No issue link")
    lines += table(["Evidence", "Merged", "On the default branch"], [
        [label, pulls[link]["merged"], pulls[link]["on_default"]] for label, link in zip(labels, LINKS)
    ] + [["Total", sum(p["merged"] for p in pulls.values()), total["landed_pulls"]]])
    lines += ["## Weekly cohorts", "",
              "An issue stays in the week of its first acceptance. Regressed counts only complete windows "
              "with a known result.", ""]
    lines += table(
        ["Week of", "Repository", "Landed pull requests", "Accepted issues", "Late evidence", "Regressed",
         "Unclear", "Pending", "Pending, already regressed", "First check passed", "Intervention minutes",
         "Issues with all minutes"],
        [[c["week"] or "undated", "`%s`" % c["repository"], c["landed_pulls"], c["accepted_issues"],
          c["late_evidence"], show_regressed(c), c["windows"]["unclear"], c["windows"]["pending"],
          c["pending_with_regression"], share(c["first_check"]["passed"], c["first_check"]["observed"]),
          c["interventions"]["minutes"],
          share(c["interventions"]["issues"]["observed"], c["accepted_issues"])] for c in report["cohorts"]])
    kinds = total["issues_by_regression"]
    lines += [
        "## Totals for accepted issues", "",
        "- Regressed within seven days: %s complete windows. Unclear: %d. Pending: %d, of which %d already regressed."
        % (show_regressed(total), windows["unclear"], windows["pending"], total["pending_with_regression"]),
        "- Issues with a reopen: %d. With a revert: %d. With a follow-up fix: %d. These include pending "
        "windows and can overlap." % (kinds["reopened"], kinds["reverted"], kinds["follow_up"]),
        "- Issues with a regression after the window: %d." % total["issues_regressed_later"],
        "- First check passed: %s observed issues. Missing: %d."
        % (share(checks["passed"], checks["observed"]), checks["missing"]),
        "- Intervention minutes: %d over %d interventions, %d of them without minutes. Issues with all "
        "minutes: %d. With incomplete minutes: %d. With no record: %d."
        % (people["minutes"], people["count"], people["without_minutes"], people["issues"]["observed"],
           people["issues"]["incomplete"], people["issues"]["missing"]),
        "", "## Observation", "",
    ]
    lines += table(["Repository", "GitHub read at", "Regressions watched through"], [
        ["`%s`" % key, r["read_at"], r["observed_through"] or "never"]
        for key, r in report["repositories"].items()])
    lines += ["## Accepted issues", ""]
    lines += table(
        ["Issue", "Accepted", "Pull requests", "Window", "Ends", "Regressions", "First check",
         "Intervention minutes", "On GitHub now"],
        [[name(**r), r["accepted_at"], ", ".join(map(str, r["pulls"])), r["window"]["status"],
          r["window"]["ends_at"], show_regressions(r), r["first_check"], show_minutes(r["interventions"]),
          r["github_status"].replace("_", " ")] for r in report["issues"] if r["state"] == "accepted"])
    lines += ["## Other issues", ""]
    lines += table(["Issue", "State", "Reason", "On GitHub now", "Intervention minutes"], [
        [name(**r), r["state"].replace("_", " "), r["reason"], r["github_status"].replace("_", " "),
         show_minutes(r["interventions"])]
        for r in report["issues"] if r["state"] != "accepted"])
    missing = {"uncertain_link": "only an uncertain issue link", "no_link": "no issue link"}
    gaps = ["- Pull request `%s#%d` has %s." % (m["repository"], m["pull"], missing[m["link"]])
            for m in report["merged_pulls"] if m["link"] in missing]
    gaps += ["- Pull request `%s#%d` refers to %s, not found." % (
        m["repository"], m["pull"], ", ".join("#%d" % n for n in m["unresolved_references"]))
        for m in report["merged_pulls"] if m["unresolved_references"]]
    gaps += ["- `%s#%d` was linked or closed by something GitHub does not name." % (u["repository"], u["issue"])
             for u in report["unnamed_links"]]
    gaps += ["- `%s#%d`: %s." % (r["repository"], r["issue"], end) for r in report["issues"]
             if r["window"] for end in r["window"]["loose_ends"]]
    gaps += ["- Log record `%s` for `%s`: %s." % (u["id"], u["repository"], u["reason"])
             for u in report["unmatched_records"]]
    lines += ["## Gaps to resolve", ""] + (gaps or ["None."]) + [""]
    return "\n".join(lines)


def main():
    parser = argparse.ArgumentParser(prog="python3 -m metrics.verified.report", description=__doc__)
    parser.add_argument("--outcomes", type=Path, default=FIXTURES / "outcomes.jsonl",
                        help="JSON Lines of #9 results, one per repository and read")
    parser.add_argument("--log", type=Path, default=FIXTURES / "log.jsonl", help="JSON Lines of evidence records")
    parser.add_argument("--as-of", help="leave out anything recorded after this UTC time")
    parser.add_argument("--format", choices=("json", "markdown"), default="markdown")
    args = parser.parse_args()
    try:
        report = build(load(args.outcomes), load(args.log), args.as_of)
    except (OSError, ValueError) as error:
        parser.error(str(error))
    print({"json": to_json, "markdown": to_markdown}[args.format](report), end="")


if __name__ == "__main__":
    main()
