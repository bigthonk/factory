"""Simulate successive passes or audit local intake polls (see fairness.md).

A broad P2 task writes all of service/. Every pass a new P0 fix arrives inside
that directory, and each fix runs for two passes, so one is always active.
"""
import argparse
import json
from dataclasses import dataclass
from typing import TYPE_CHECKING, Optional

if TYPE_CHECKING:
    from scheduling.refill.intake import Snapshot
    from scheduling.resume_gate.gate import Reading, Scope

if __package__:
    from .plan import PATIENCE, integer, plan
else:  # Keep the standalone simulation usable from dispatcher/.
    from plan import PATIENCE, integer, plan

BROAD = {"issue": "restructure", "priority": 2, "requires": [], "reads": [],
         "writes": ["service"], "estimate": 1}


def positive(text):
    value = int(text)
    if value < 1:
        raise argparse.ArgumentTypeError("must be at least 1")
    return value


def simulate(patience=PATIENCE, passes=20):
    """Return one (assigned issues, waited count of the broad task) row per pass."""
    queue, running, completed, rows = {"restructure": dict(BROAD)}, {}, [], []
    for number in range(1, passes + 1):
        completed += sorted(i for i, (_, end) in running.items() if end <= number)
        running = {i: r for i, r in running.items() if r[1] > number}
        fix = f"fix-{number:03}"
        queue[fix] = dict(BROAD, issue=fix, priority=0, writes=[f"service/part-{number:03}"])
        result = plan({
            "capacity": 3, "budget_remaining": None, "patience": patience,
            "completed": completed,
            "claims": [{k: t[k] for k in ("issue", "reads", "writes")} for t, _ in running.values()],
            "tasks": list(queue.values()),
        })
        waited = queue.get("restructure", {}).get("waited", 0)
        for row in result["deferred"]:
            queue[row["issue"]]["waited"] = row["next_waited"]
        assigned = [row["issue"] for row in result["assigned"]]
        for issue in assigned:
            running[issue] = (queue.pop(issue), number + 2)
        rows.append((assigned, waited))
    return rows


@dataclass(frozen=True)
class BuildSlot:
    """One pre-poll vacancy and its verified outcome (None means stayed idle)."""
    provider: str
    projects: tuple[str, ...]
    started: Optional[str]

    def accepts(self, work):
        return (work.kind == "build" and work.provider == self.provider
                and work.repo in self.projects)


@dataclass(frozen=True)
class Poll:
    """One authorized refill Snapshot, local Scope readings and complete slot log."""
    minute: int
    snapshot: Optional["Snapshot"]
    readings: Optional[dict["Scope", "Reading"]]
    slots: Optional[tuple[BuildSlot, ...]]


def _starts(slots, candidates, projects):
    """Bind observations to the exact proposals or leases, never to a preview."""
    attempts = {claim.attempt_id: claim.work for _, claim in candidates}
    started = set()
    for slot in slots:
        if (not isinstance(slot, BuildSlot) or not isinstance(slot.provider, str)
                or not slot.provider.strip() or not isinstance(slot.projects, tuple)
                or not set(slot.projects) <= projects.keys()):
            raise ValueError("expected a provider and authorized projects for each build slot")
        attempt = slot.started
        if attempt is not None:
            if attempt in started or attempt not in attempts or not slot.accepts(attempts[attempt]):
                raise ValueError("duplicate, unknown or incompatible build start")
            started.add(attempt)
    return started


def _audit(poll, max_priority):
    from scheduling.refill.intake import _candidates, _pause, _prepare
    from scheduling.resume_gate.gate import Gate

    snapshot = poll.snapshot
    if snapshot is None:
        return [], {"snapshot": "missing"}
    prepared = _prepare(snapshot, poll.minute)
    if prepared.gaps:
        return [], prepared.gaps
    if poll.slots is None or len(poll.slots) != snapshot.build_slots:
        return [], {"build": "incomplete_slot_log"}

    candidates = list(_candidates(snapshot))
    started = _starts(poll.slots, candidates, prepared.projects)
    dispatchers = {repo: row["dispatcher"] for repo, row in prepared.data["projects"].items()}
    priorities = {(repo, task["issue"]): task["priority"]
                  for repo, dispatcher in dispatchers.items() for task in dispatcher["tasks"]}
    readings = poll.readings or {}
    gate = Gate()
    rows, earlier = [], {}
    proposed = {repo: set() for repo in dispatchers}
    for source, claim in candidates:
        work = claim.work
        repo, issue = work.identity
        attempt = claim.attempt_id
        priority = priorities.get(work.identity)
        track = source == "backlog" and (priority is None or priority <= max_priority)
        if not track and attempt not in started:
            continue

        # Probe alone first, even if an earlier start filled the last slot.
        # Refill checks existing claims, approval, budget and paths before quota.
        def pause(batch):
            return _pause(claim, source, prepared.audit["projects"][repo],
                          prepared.projects[repo]["inventory"], dispatchers[repo], batch)

        compatible = [slot for slot in poll.slots if slot.accepts(work)]
        reason = pause(set()) if compatible else "no_compatible_slot"
        if reason is None:
            decision, = gate.scan(poll.minute, [claim], readings.get)
            reason = decision.reason
        # Only actual starts ahead in refill order may explain a deferral.
        # Resumes already occupy their project claims in the export.
        batch = proposed[repo]
        project_blocked = (reason == "eligible" and source == "backlog"
                           and bool(batch) and pause(batch) is not None)
        higher = [earlier[s.started] for s in compatible if s.started in earlier]
        if attempt in started:
            if reason != "eligible" or project_blocked:
                return [], {"starts": "unverified_start"}
            earlier[attempt] = dict(project=repo, issue=issue, source=source)
            if source == "backlog":
                batch.add(issue)
            outcome, reason = "started", "observed_start"
        elif reason == "unknown":
            outcome = "unknown"
        elif reason != "eligible":
            outcome = "no_opportunity"
        elif len(higher) == len(compatible):
            outcome, reason = "deferred", "slots_taken"
        elif project_blocked:
            outcome, reason = "deferred", "project_limit"
            higher = [row for row in earlier.values()
                      if row["project"] == repo and row["source"] == "backlog"]
        else:
            outcome, reason = "bypassed", "unexplained"
        if track:
            rows.append(dict(project=repo, issue=issue, priority=priority, minute=poll.minute,
                             outcome=outcome, reason=reason, compatible=len(compatible),
                             higher=higher))
    return rows, {}


def history(polls, *, max_priority=1):
    """Rank confirmed bypasses over one local feed with one poll per minute."""
    integer(max_priority, "maximum priority")
    unique = {}
    duplicates = 0
    for poll in polls:
        minute = integer(poll.minute, "minute")
        if minute in unique:
            if unique[minute] != poll:
                raise ValueError("conflicting observations for one poll")
            duplicates += 1
        else:
            unique[minute] = poll

    gaps, issues = [], {}
    previous = oldest = None
    unknown = 0
    for minute, poll in sorted(unique.items()):
        if previous is not None and minute > previous + 1:
            gaps.append(dict(first=previous + 1, last=minute - 1, reason="missing_polls"))
        previous = minute
        rows, problems = _audit(poll, max_priority)
        if problems:
            gaps.append(dict(first=minute, last=minute, reason=problems))
        for row in rows:
            key = row.pop("project"), row.pop("issue")
            item = issues.setdefault(key, dict(project=key[0], issue=key[1], missed=0,
                                               oldest_missed=None, polls=[]))
            item["polls"].append(row)
            if row["outcome"] == "unknown":
                unknown += 1
            if row["outcome"] == "bypassed":
                item["missed"] += 1
                if item["oldest_missed"] is None:
                    item["oldest_missed"] = minute
                if oldest is None:
                    oldest = minute

    ranked = sorted(issues.values(), key=lambda r: (-r["missed"], r["oldest_missed"],
                                                    r["project"], r["issue"]))
    return dict(dry_run=True, polls=len(unique), duplicates=duplicates,
                complete=bool(unique) and not gaps and not unknown, gaps=gaps,
                unknown=unknown, oldest_missed=oldest, issues=ranked)


def example():
    """Replay one held proposal, a resume, two bypasses and incomplete coverage."""
    from dataclasses import replace
    from scheduling.refill.quota_replay import fixture
    from scheduling.resume_gate.gate import Reading

    def sample(minute):
        snapshot = fixture(minute)
        resume, proposal = snapshot.resumes[0], snapshot.backlog[1]
        snapshot = replace(snapshot, resumes=(resume,), backlog=(proposal,))
        readings = {resume.scope: Reading(resume.scope, minute, "available", True)}
        state = "quota_exhausted" if minute == 60 else "available"
        readings[proposal.scope] = Reading(proposal.scope, minute, state, True)
        slot = BuildSlot("codex", tuple(snapshot.bundle["projects"]),
                         resume.attempt_id if minute == 61 else None)
        return Poll(minute, snapshot, readings, (slot,))

    first = sample(62)
    return [sample(60), sample(61), first, first, replace(first, minute=63), sample(65)]


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--patience", type=positive, default=PATIENCE)
    parser.add_argument("--passes", type=positive, default=20)
    parser.add_argument("--history", action="store_true",
                        help="replay synthetic intake polls with python3 -m dispatcher.fairness")
    args = parser.parse_args()
    if args.history:
        if not __package__:
            parser.error("run python3 -m dispatcher.fairness --history from the repository root")
        print(json.dumps(history(example()), indent=2))
        raise SystemExit
    for number, (assigned, waited) in enumerate(simulate(args.patience, args.passes), 1):
        print(f"pass {number:2}  restructure waited {waited:2}  assigned {', '.join(assigned) or 'none'}")
