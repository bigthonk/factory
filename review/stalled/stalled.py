"""Name the smallest next action for each open pull request in a saved export. Read-only, no network."""
import argparse
import json
from collections import defaultdict, namedtuple

from export import GOOD, read, when

PATIENCE = 4  # Hours that a named party may hold a step before it counts as stalled.
NO_VERDICT = ("CANCELLED", "TIMED_OUT", "STARTUP_FAILURE", "STALE")
FOREVER = float("inf")

# One thing in the way. `rank` is the order to clear them in. `patience` is how long someone may
# hold it: None means nobody holds it, so it is a stall at once. `since` is when that began, or None
# for the last progress. If a step covers several things, the one outstanding longest sets it.
Step = namedtuple("Step", "rank category role action reason patience since")


def quote(text):
    """Names of checks come from pull requests. Escape them so they cannot drive a terminal."""
    return json.dumps(text)


def short(sha):
    return quote(sha[:12])[1:-1]


def replaces(later, run):
    """Runs that overlap are separate jobs with one name. A retry starts after the last one ended."""
    began = later.started or later.completed
    return later.order > run.order and run.completed and (not began or began >= run.completed)


def results(pull):
    """Judge every check on the head. A run counts until a later run of the same check replaces it."""
    checks = defaultdict(list)
    for run in pull.runs:
        checks[run.group, run.name].append(run)
    found, current = defaultdict(list), []  # outcome -> [(name, since)]
    for (group, name), runs in checks.items():
        runs.sort(key=lambda run: run.order)
        live = [run for run in runs if not any(replaces(later, run) for later in runs)]
        current += live
        past = [run.conclusion for run in runs if run not in live]
        done = [run for run in live if run.status == "COMPLETED"]
        failed = [run for run in done if run.conclusion not in GOOD]
        # A newer suite with no jobs yet will run this check again. One with jobs would show it above.
        retry = [suite.created for suite in pull.suites if suite.group == group and suite.status != "COMPLETED"
                 and not suite.runs and failed and all(run.completed and suite.created >= run.completed for run in failed)]
        if retry:
            found["pending"].append((name, min(retry)))
            continue
        since = min((run.completed for run in failed if run.completed), default=None)
        streak = []  # Failing again does not give the owner more time.
        for run in runs:
            if run.conclusion == "FAILURE" and run.completed:
                streak.append(run.completed)
            elif run.conclusion == "SUCCESS":
                streak = []
        kinds = {run.conclusion for run in failed}
        failures = past.count("FAILURE") + sum(run.conclusion == "FAILURE" for run in failed)
        if "FAILURE" in kinds:
            flaky = "SUCCESS" in past
            found["flaky" if flaky and failures == 1 else "unstable" if flaky else "failed"].append(
                (name, min(streak, default=since)))
        elif "ACTION_REQUIRED" in kinds:
            found["approval"].append((name, since))
        elif kinds:
            again = any(conclusion in NO_VERDICT for conclusion in past)
            found["repeated" if again else "no verdict"].append((name, since))
        elif len(done) < len(live):
            ended = [run.completed for run in runs if run.completed]  # A queued rerun began after these.
            found["pending"].append((name, min(run.started or max([run.created, *ended])
                                               for run in live if run.status != "COMPLETED")))
        else:
            found["passed"].append((name, None))
            if "FAILURE" in past:
                passed = any(run.conclusion == "SUCCESS" for run in done)
                found["recovered" if passed else "sidestepped"].append((name, None))
    for name, state, at in pull.statuses:
        outcome = {"SUCCESS": "passed", "FAILURE": "failed", "ERROR": "no verdict"}.get(state, "pending")
        found[outcome].append((name, at))
    for suite in pull.suites:
        if suite.status != "COMPLETED":
            if not suite.unfinished:  # Between jobs, or none has started. An unfinished job speaks for itself.
                found["pending"].append((suite.name, max(suite.created, suite.ended)))
            continue
        newest = max(other.created for other in pull.suites if other.group == suite.group)
        if suite.created < newest or any((run.group, run.created) == (suite.group, suite.created)
                                         and run.conclusion not in GOOD for run in current):
            continue  # Replaced, or one of its own jobs explains it.
        if suite.conclusion == "ACTION_REQUIRED":
            found["approval"].append((suite.name, suite.created))
        elif not suite.runs and not suite.group[2] and suite.conclusion == "FAILURE":
            found["app failure"].append((suite.name, suite.created))
        elif suite.conclusion not in GOOD:
            found["unexplained" if suite.runs else "never ran"].append((suite.name, None))
        elif not suite.runs and not suite.group[2]:
            found["passed"].append((suite.name, None))
    return found


def names(entries):
    unique = sorted({quote(name) for name, _ in entries})
    return ", ".join(unique[:3]) + (" and %d more" % (len(unique) - 3) if len(unique) > 3 else "")


def check_steps(pull, found, patience):
    def since(outcome):
        return min((at for _, at in found[outcome] if at), default=None)

    head = short(pull.head)
    optional = "; GitHub would still allow a merge" if pull.merge_state == "UNSTABLE" else ""
    if found["failed"]:
        yield Step(30, "failing_checks", "owner", "fix " + names(found["failed"]),
                   "failed on the current head %s with no passing run there%s" % (head, optional),
                   patience, since("failed"))
    if found["unstable"]:
        yield Step(31, "failing_checks", "owner", "make %s reliable" % names(found["unstable"]),
                   "passed once and failed more than once on the same head %s%s" % (head, optional),
                   patience, since("unstable"))
    if found["approval"]:
        yield Step(80, "failing_checks", "operator", "decide whether %s may run" % names(found["approval"]),
                   "GitHub holds it until a maintainer allows it", None, None)
    if found["repeated"]:
        yield Step(81, "failing_checks", "operator", "find out why %s keeps stopping" % names(found["repeated"]),
                   "it ended without a verdict more than once on %s%s" % (head, optional), None, None)
    if found["flaky"]:
        yield Step(82, "failing_checks", "operator", "rerun %s once" % names(found["flaky"]),
                   "it passed and then failed on the same head %s, so the result looks flaky%s" % (head, optional),
                   None, None)
    if found["no verdict"]:
        yield Step(83, "failing_checks", "operator", "rerun %s once" % names(found["no verdict"]),
                   "it was cancelled, timed out or broke on %s before giving a verdict%s" % (head, optional),
                   None, None)
    if found["app failure"]:
        yield Step(85, "failing_checks", "operator", "inspect " + names(found["app failure"]),
                   "the app reported failure on %s without listing any jobs%s" % (head, optional), None, None)
    if found["never ran"]:
        yield Step(94, "failing_checks", "operator", "find out why %s never ran" % names(found["never ran"]),
                   "it ended on %s before starting any job%s" % (head, optional), None, None)
    if found["unexplained"]:
        yield Step(85, "failing_checks", "operator", "open %s and see why it did not succeed" % names(found["unexplained"]),
                   "the workflow ended badly on %s, but no job in the export did%s" % (head, optional), None, None)
    if found["pending"]:
        yield Step(84, "pending_checks", "ci", "finish " + names(found["pending"]),
                   "still queued or running on %s" % head, patience, since("pending"))


def review_steps(pull, patience):
    head = short(pull.head)
    held = None if pull.asked is False else patience
    asked = {True: "a review was requested", False: "nobody has been asked",
             None: "whether anyone was asked is not known"}[pull.asked]
    changes = [(commit, at) for state, commit, at in pull.opinions if state == "CHANGES_REQUESTED"]
    current = [at for commit, at in changes if commit == pull.head]
    if current:
        yield Step(40, "unresolved_review", "owner", "address the requested changes",
                   "a reviewer asked for changes on the current head " + head, patience, min(current))
    elif changes:
        where = "an unknown head" if any(commit is None for commit, _ in changes) else "an older head"
        yield Step(90, "unresolved_review", "reviewer", "check whether %s settles the requested changes" % head,
                   "changes were requested on %s, and %s" % (where, asked), held, pull.asked_at)
    if pull.owner_threads:
        yield Step(50, "unresolved_review", "owner", "answer or resolve %d review thread(s)" % len(pull.owner_threads),
                   "the last word is not known to be the owner's", patience, min(pull.owner_threads))
    if pull.reviewer_threads:
        yield Step(93, "unresolved_review", "reviewer", "resolve or answer %d review thread(s)" % len(pull.reviewer_threads),
                   "the owner replied last", patience, min(pull.reviewer_threads))
    if pull.unread_threads:
        yield Step(86, "unresolved_review", "operator", "see whose turn it is on %d review thread(s)" % pull.unread_threads,
                   "still open, but the last comment could not be read", None, None)
    if changes or "reviews" in pull.unknown:
        return
    if pull.decision == "CHANGES_REQUESTED":
        pull.unknown["reviews"] = "GitHub reports requested changes that the export does not show"
        return
    approved = [commit for state, commit, _ in pull.opinions if state == "APPROVED"]
    older = pull.withdrawn + approved
    if pull.head in approved:
        if pull.decision == "REVIEW_REQUIRED":
            yield Step(92, "missing_review", "reviewer", "give the further approval that %s needs" % head,
                       "GitHub requires more than the approval it has, and " + asked, held, pull.asked_at)
    elif pull.head in pull.withdrawn:
        yield Step(92, "missing_review", "reviewer", "review the current head " + head,
                   "its approval was dismissed, and " + asked, held, pull.asked_at)
    elif older:
        was = "covers %s" % short(older[-1]) if older[-1] else "covers a head that is gone"
        yield Step(91, "outdated_approval", "reviewer", "review the current head " + head,
                   "the approval %s, and %s" % (was, asked), held, pull.asked_at)
    elif pull.decision == "APPROVED":
        pull.unknown["reviews"] = "GitHub reports an approval that the export does not show"
    else:
        yield Step(92, "missing_review", "reviewer", "review the current head " + head,
                   "no approval is recorded, and " + asked, held, pull.asked_at)


def dependency_steps(pull, graph, patience):
    if pull.finished_base:
        yield Step(10, "pending_dependency", "owner", "point it at a live base branch",
                   pull.finished_base, patience, None)
    if pull.key not in graph.landable and pull.key in graph.after(pull.key):
        yield Step(5, "pending_dependency", "operator", "break the dependency loop",
                   "it waits for itself through its base branch or linked issues", None, None)
        return
    for parent in pull.parents:
        # A parent in this export has its own entry, so waiting for it hides nothing.
        if parent in graph.pulls:
            yield Step(70, "pending_dependency", parent, "land " + parent, "this change is stacked on it",
                       FOREVER, None)
        else:
            yield Step(70, "pending_dependency", parent, "check the status of " + parent,
                       "this change is stacked on an open parent missing from the export", patience, None)
    for issue, needed in pull.blockers:
        via = graph.routes[pull.key, needed]
        yield Step(71, "pending_dependency", " or ".join(via) or "operator",
                   "land " + " or ".join(via) if via else "get %s moving, or drop the dependency" % needed,
                   "%s is blocked by open issue %s" % (issue, needed), FOREVER if via else patience, None)


def merge_steps(pull, patience):
    if pull.mergeable == "CONFLICTING":
        yield Step(20, "conflict", "owner", "resolve the conflict with the base branch",
                   "GitHub cannot merge %s cleanly" % short(pull.head), patience, None)
    if pull.merge_state == "BEHIND":
        yield Step(75, "behind_base", "owner", "update the branch from its base",
                   "GitHub requires it to be up to date; this makes a new head", patience, None)


class Graph:
    """What waits for what. An edge from X to Y means that Y needs X first."""

    def __init__(self, pulls):
        self.pulls, self.edges, self.closing = pulls, defaultdict(set), defaultdict(list)
        for key in sorted(pulls):
            for issue in dict.fromkeys(pulls[key].closes):
                self.closing[issue].append(key)
        for pull in pulls.values():  # A link may be readable from one end only.
            for issue, later in pull.blocks:
                for key in self.closers(later):
                    if issue not in pulls[key].closes and (later, issue) not in pulls[key].blockers:
                        pulls[key].blockers.append((later, issue))

        self.landable, self.routes = self.settle(), {}
        for pull in pulls.values():
            for parent in pull.parents:
                self.edges[parent].add(pull.key)
            first = self.settle(without=pull.key) if pull.blockers else ()
            for _, needed in pull.blockers:  # A closer that needs this change cannot go first.
                via = self.closers(needed)
                self.routes[pull.key, needed] = via = [key for key in via if key in first] or via
                for key in via:
                    self.edges[key].add(pull.key)

    def settle(self, without=None):
        """Return what can land once the changes it needs have landed. Any one closer settles an issue."""
        landable, size = set(), -1
        while size < len(landable):
            size = len(landable)
            landable |= {key for key, pull in self.pulls.items() if key != without and self.ready(pull, landable)}
        return landable

    def ready(self, pull, landable):
        needs = [self.closers(needed) for _, needed in pull.blockers]
        return (all(parent in landable for parent in pull.parents)
                and all(not via or landable.intersection(via) for via in needs))

    def closers(self, issue):
        return self.closing.get(issue, [])

    def after(self, key):
        """Return the pull requests that wait for `key`, directly or not. A loop includes `key` itself."""
        seen, stack = set(), [key]
        while stack:
            new = self.edges.get(stack.pop(), set()) - seen
            seen |= new
            stack += new
        return seen

    def downstream(self, key):
        """Count waiting pull requests, plus waiting issues that none of them closes."""
        pulls = self.after(key) - {key}
        landed = [self.pulls[each] for each in pulls | {key}]
        # If a change for the later issue waits for this one, that change was counted above.
        issues = {later for pull in landed for issue, later in pull.blocks
                  if all(issue in self.pulls[each].closes for each in self.closers(later))}
        return len(pulls), len(issues - {issue for pull in landed for issue in pull.closes})


def assess(pull, graph, now, patience):
    """Return one row: what blocks this change, whose turn it is and whether that turn is overdue."""
    found = results(pull)
    steps = [*dependency_steps(pull, graph, patience), *merge_steps(pull, patience),
             *check_steps(pull, found, patience), *review_steps(pull, patience)]
    notes = list(pull.notes)
    if "checks" in pull.unknown:  # A run that was not read may have replaced any of these.
        for outcomes, what in ((("failed", "unstable", "flaky", "app failure"), "failed"),
                               (("no verdict", "repeated", "never ran", "unexplained"), "ended without passing"),
                               (("approval", "pending"), "had not finished")):
            seen = [entry for outcome in outcomes for entry in found[outcome]]
            if seen:
                notes.append("%s %s among the checks that were read" % (names(seen), what))
        steps = [step for step in steps if step.category not in ("failing_checks", "pending_checks")]
    if pull.draft:
        steps.append(Step(0, "draft", "owner", "finish the draft", "the owner has not marked it ready",
                          FOREVER, None))
    # Among equally ranked blockers, surface work without its own entry first, in a stable order.
    steps.sort(key=lambda step: (step.rank, step.patience == FOREVER, step.reason, step.action))
    if steps and steps[0].role == "owner" and pull.owner == "none":  # A draft still waits, with this next.
        steps.insert(int(pull.draft), Step(0, "missing_owner", "operator", "assign someone to " + steps[0].action,
                             "nobody is assigned and no personal account wrote it", None, None))
    if found["recovered"]:
        notes.append("%s failed on this head, then passed on a rerun" % names(found["recovered"]))
    if found["sidestepped"]:
        notes.append("%s failed on this head, and a later run was skipped or neutral" % names(found["sidestepped"]))
    if not any(found.values()) and "checks" not in pull.unknown:
        notes.append("no checks are reported on this head")
    if not steps and not pull.unknown:
        if pull.merge_state in ("BLOCKED", "UNSTABLE"):
            steps = [Step(95, "unexplained_block", "operator", "open the merge box and read what is missing",
                          "GitHub says %s, but nothing in the export explains it" % pull.merge_state, None, None)]
        else:
            steps = [Step(99, "awaiting_merge", "operator", "decide whether to merge " + short(pull.head),
                          "a merge is already requested" if pull.queued_at else "nothing in the export blocks it",
                          patience if pull.queued_at else None, pull.queued_at)]

    # Clocks set by a committer or an app can run ahead. Ignore what claims to be later than now.
    events = [event for event in pull.events + progress(pull) if event[0] <= now]
    last, event = max(events)
    idle = (now - last).total_seconds() / 3600
    if steps:
        first = steps[0]
        start = min(first.since or last, now)
        if first.role in ("reviewer", "operator"):  # Their turn comes only after the work before it.
            start = max(start, last)
        held = (now - start).total_seconds() / 3600
        status = "waiting" if first.patience is not None and held < first.patience else "actionable"
    else:
        first = Step(0, "unknown", "operator",
                     "look on GitHub, or export again with access, for " + ", ".join(sorted(pull.unknown)),
                     "nothing seen blocks it, but not everything was seen", None, None)
        status = "unknown"
    pulls, issues = graph.downstream(pull.key)
    return {
        "pull": pull.key, "head": pull.head, "status": status, "category": first.category,
        "next_role": first.role, "action": first.action, "reason": first.reason,
        "then": [{"category": step.category, "role": step.role, "action": step.action, "reason": step.reason}
                 for step in steps[1:]],
        "owner": pull.owner, "unknown": dict(sorted(pull.unknown.items())), "notes": notes,
        "last_progress": {"at": last.strftime("%Y-%m-%dT%H:%M:%SZ"), "event": event},
        "idle_hours": round(idle, 1),
        "downstream": {"pulls": pulls, "issues": issues},
        "delay_hours": round(idle * (1 + pulls + issues), 1),
    }


def progress(pull):
    """List when each check gave a new answer on the head. Repeating the same answer is not progress."""
    checks, events = defaultdict(list), []
    for run in sorted(pull.runs, key=lambda run: run.order):
        if run.status == "COMPLETED" and run.completed:
            checks[run.group, run.name].append(run)
    for runs in checks.values():
        events += [(run.completed, "a check gave a new result") for before, run in zip([None, *runs], runs)
                   if before is None or before.conclusion != run.conclusion]
    return events + [(at, "a commit status was reported") for _, state, at in pull.statuses
                     if state in ("SUCCESS", "FAILURE", "ERROR")]


def triage(pulls, partial, now, patience=PATIENCE):
    if any(stamp > now for pull in pulls.values() for stamp in pull.stamps):
        raise ValueError("--as-of is earlier than something in the export")
    graph = Graph(pulls)
    rows = [assess(pull, graph, now, patience) for pull in pulls.values()]
    rows.sort(key=lambda row: (-row["delay_hours"], row["pull"]))
    exact = not partial and not any("dependencies" in row["unknown"] for row in rows)
    return {
        "mode": "recommendation only", "as_of": now.strftime("%Y-%m-%dT%H:%M:%SZ"), "patience_hours": patience,
        "incomplete_lists": sorted(partial), "downstream_is_exact": exact,
        **{status: [row for row in rows if row["status"] == status] for status in ("actionable", "waiting", "unknown")},
    }


def render(report, top):
    lines = ["As of %s: %d to act on, %d waiting, %d unknown" % (
        report["as_of"], len(report["actionable"]), len(report["waiting"]), len(report["unknown"]))]
    lines += ["INCOMPLETE: not every open pull request in %s was read" % name for name in report["incomplete_lists"]]
    least = "" if report["downstream_is_exact"] else "at least "
    for status, title in (("actionable", "ACT"), ("waiting", "WAIT"), ("unknown", "CANNOT TELL")):
        rows = report[status]
        if rows:
            lines += ["", title]
        for place, row in enumerate(rows[:top], 1):
            down = row["downstream"]
            lines.append("%d. %s at %s, idle %sh, holds up %s%d" % (
                place, row["pull"], short(row["head"]), row["idle_hours"], least, down["pulls"] + down["issues"]))
            lines.append("   %s: %s" % (row["next_role"], row["action"]))
            lines.append("   %s: %s" % (row["category"], row["reason"]))
            lines.append("   last progress: %s at %s" % (row["last_progress"]["event"], row["last_progress"]["at"]))
            if row["then"]:
                lines.append("   then: " + "; ".join("%s: %s" % (step["role"], step["action"]) for step in row["then"]))
            lines += ["   note: " + note for note in row["notes"]]
            lines += ["   not known: %s, %s" % item for item in row["unknown"].items()]
        if len(rows) > top:
            lines.append("   ... and %d more" % (len(rows) - top))
    return "\n".join(lines)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("exports", nargs="+", help="files saved with export.graphql, one per repository")
    parser.add_argument("--as-of", required=True, help="UTC time of the export, such as 2026-01-01T00:00:00Z")
    parser.add_argument("--patience", type=float, default=PATIENCE, metavar="HOURS",
                        help="how long someone may hold a step before it is a stall (default %(default)s)")
    parser.add_argument("--trunk", action="append", default=[], metavar="BRANCH",
                        help="another long-lived branch that takes finished work; repeatable")
    parser.add_argument("--shared-account", action="append", default=[], metavar="LOGIN",
                        help="a login several workers use, which therefore owns nothing; repeatable")
    parser.add_argument("--top", type=int, default=5, help="entries to print per section (default %(default)s)")
    parser.add_argument("--json", action="store_true", help="print everything, with the evidence")
    args = parser.parse_args()
    if not 0 <= args.patience < FOREVER or args.top < 1:
        parser.error("--patience must not be negative and --top must be positive")
    try:
        pulls, partial = read(args.exports, args.trunk, args.shared_account)
        report = triage(pulls, partial, when(args.as_of), args.patience)
    except (OSError, ValueError) as error:
        parser.error(str(error))
    print(json.dumps(report, indent=2) if args.json else render(report, args.top))


if __name__ == "__main__":
    main()
