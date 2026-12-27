"""Match observed decisions during review waits. No scheduling or external reads."""
from collections import defaultdict
from datetime import datetime

from dispatcher.plan import fields, integer
from metrics.ci_usage.ci_usage import number
from metrics.verified.report import STAMP, is_plain, is_time
from scheduling.reviewer_reserve.snapshot import label, rows
from .report import _union, report


def _seconds(stamp, epoch):
    if not is_time(stamp):
        raise ValueError("expected UTC timestamp")
    return int((datetime.strptime(stamp, STAMP) - epoch).total_seconds())


def _outcomes(verified, epoch):
    """Index the first standing acceptance from metrics.verified, in UTC seconds."""
    coverage, outcomes = {}, {}
    if verified is None:
        return coverage, outcomes
    if not isinstance(verified, dict) or not isinstance(verified.get("repositories"), dict):
        raise ValueError("expected verified report")
    as_of = _seconds(verified.get("as_of"), epoch)
    for repo, summary in verified["repositories"].items():
        if not isinstance(summary, dict):
            raise ValueError("expected repository summary")
        watched = summary.get("observed_through")
        if watched is not None:
            end = _seconds(watched, epoch)
            if not end <= _seconds(summary.get("read_at"), epoch) <= as_of:
                raise ValueError("invalid coverage")
            coverage[repo] = end

    for row in rows(verified.get("issues")):
        if not isinstance(row, dict):
            raise ValueError("expected verified issue")
        key = label(row.get("repository")), number(row.get("issue"))
        state = row.get("state")
        at = row.get("accepted_at")
        if state == "accepted":
            if (not is_plain(row.get("evidence")) or not rows(row.get("pulls"))
                    or _seconds(row.get("evidence_recorded_at"), epoch) > as_of):
                raise ValueError("invalid acceptance evidence")
            for pull in row["pulls"]:
                number(pull)
            at = _seconds(at, epoch)
            if at > as_of:
                raise ValueError("future acceptance")
        elif state not in ("unclear", "not_landed", "unverified") or at is not None:
            raise ValueError("invalid issue state")
        if outcomes.setdefault(key, (state, at)) != (state, at):
            raise ValueError("conflicting outcomes")
    return coverage, outcomes


def _active(row, minute):
    """A matching review start at the decision minute already ends the wait."""
    return (row["wait_minutes"] is not None and row["ready"] <= minute
            and row["observed_through"] >= minute
            and (row["first_start"] is None or row["first_start"] > minute))


def _cost(builds, attempts, start, end, intervals, gaps):
    """Clip existing waits and measured rerun starts to one decision window."""
    repeated = []
    for key, row in attempts:
        # report() requires completed <= ready < exposed change <= repeat start.
        # Even an unknown job inventory here cannot add an in-window repeat.
        if row["completed"] >= end:
            continue
        build = builds[key]
        if (row["wait_minutes"] is None
                or (row["first_start"] is None and row["observed_through"] < end)):
            gaps.append(f"review:{key}")
        else:
            left = max(start, row["ready"])
            right = min(end, row["ready"] + row["wait_minutes"])
            if left < right:
                intervals[build["reviewer"], build["route"]].append((left, right))
        if not row["reruns_complete"]:
            gaps.append(f"checks:{key}")
            continue
        starts = {job["id"]: job["started"] for job in build["checks"]["jobs"]}
        repeated.extend(pair["repeated"] for pair in row["reruns"]
                        if start <= starts[pair["repeated"]] < end)
    return sorted(repeated)


def _observe(decision, window, capacity, attempts, coverage, outcomes):
    fields(decision, "decision", ("repository", "minute", "task_class", "action",
                                  "waiting", "candidate", "complete"))
    repo = label(decision["repository"])
    start = integer(decision["minute"], "minute")
    end = start + window
    waiting = sorted(number(i) for i in rows(decision["waiting"]))
    candidate = number(decision["candidate"])
    action = decision["action"]
    if (not waiting or len(set(waiting)) != len(waiting) or candidate in waiting
            or action not in ("wait", "start", None) or type(decision["complete"]) is not bool
            or start > capacity["through"]):
        raise ValueError("invalid decision")

    gaps = []
    if not decision["complete"]:
        gaps.append("inventory")
    if action is None or decision["task_class"] is None:
        gaps.append("decision")
    if decision["task_class"] is not None:
        label(decision["task_class"])
    if end > capacity["through"]:
        gaps.append("horizon")
    if coverage.get(repo, -1) < end * 60:
        gaps.append("outcome_coverage")
    active = {issue for issue, builds in attempts.items()
              if any(_active(row, start) for _, row in builds)}
    if active != set(waiting):
        gaps.append("queue")
    for _, row in attempts.get(candidate, ()):
        if row["completed"] < start or (row["completed"] == start and action == "wait"):
            raise ValueError("candidate built before admission")

    intervals = defaultdict(list)
    members = []
    for issue in waiting + [candidate]:
        state, at = outcomes.get((repo, issue), (None, None))
        if state in (None, "unclear"):
            gaps.append(f"outcome#{issue}")
        elif at is not None and at < start * 60:
            gaps.append(f"already_accepted#{issue}")

        repeated = _cost(capacity["builds"], attempts.get(issue, ()), start, end, intervals, gaps)
        members.append(dict(issue=issue, state=state,
                            accepted=at is not None and start * 60 <= at < end * 60,
                            repeated=repeated))

    result = dict(repository=repo, minute=start, task_class=decision["task_class"],
                  pending_reviews=len(waiting), action=action, waiting=waiting, candidate=candidate)
    if gaps:
        return dict(result, gaps=gaps)
    return dict(result, issues=members, reviewer_minutes=sum(map(_union, intervals.values())))


def _totals(cohort):
    issues = [issue for decision in cohort for issue in decision["issues"]]
    return dict(decisions=len(cohort), observed_issues=len(issues),
                accepted=sum(issue["accepted"] for issue in issues),
                accepted_candidates=sum(i["accepted"] for d in cohort for i in d["issues"]
                                        if i["issue"] == d["candidate"]),
                repeated_checks=sum(len(issue["repeated"]) for issue in issues))


def compare(data):
    """Pair complete decisions one to one within exact strata, without replacement."""
    fields(data, "comparison", ("capacity", "attempts", "epoch", "window_minutes",
                                "decisions", "verified"))
    capacity = data["capacity"]
    builds = report(capacity)["builds"]
    if not isinstance(data["attempts"], dict) or data["attempts"].keys() != builds.keys():
        raise ValueError("bind each build to one issue")
    attempts = defaultdict(lambda: defaultdict(list))
    for key, row in builds.items():
        repo, _ = key.split("#")
        attempts[repo][number(data["attempts"][key])].append((key, row))

    window = number(data["window_minutes"])
    if not is_time(data["epoch"]):
        raise ValueError("invalid minute origin")
    epoch = datetime.strptime(data["epoch"], STAMP)
    coverage, outcomes = _outcomes(data["verified"], epoch)
    groups = defaultdict(lambda: dict(wait=[], start=[]))
    incomplete, seen = [], set()
    decisions = rows(data["decisions"])
    for decision in decisions:
        if not isinstance(decision, dict):
            raise ValueError("expected decision")
        repo = label(decision.get("repository"))
        row = _observe(decision, window, capacity, attempts[repo], coverage, outcomes)
        for issue in row["waiting"] + [row["candidate"]]:
            if (repo, issue) in seen:
                raise ValueError("issue reused across decisions")
            seen.add((repo, issue))
        if "gaps" in row:
            incomplete.append(row)
        else:
            groups[repo, row["task_class"], row["pending_reviews"]][row["action"]].append(row)

    pairs, unmatched = [], []
    for key in sorted(groups):
        group = groups[key]
        count = min(len(group["wait"]), len(group["start"]))
        for arm in group.values():
            arm.sort(key=lambda d: (d["minute"], d["candidate"]))
            unmatched.extend(arm[count:])
        pairs.extend(dict(wait=w, start=s) for w, s in zip(group["wait"], group["start"]))
    comparison = {arm: _totals([p[arm] for p in pairs]) for arm in ("wait", "start")} if pairs else None
    return dict(epoch=data["epoch"], window_minutes=window, through=capacity["through"],
                as_of=data["verified"]["as_of"] if data["verified"] else None, decisions=len(decisions),
                matched_pairs=len(pairs), comparison=comparison, pairs=pairs,
                unmatched=unmatched, incomplete=incomplete)
