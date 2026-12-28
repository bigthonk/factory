"""Compare bounded intake with an exhaustive replay of the same local polls."""
from collections import Counter, defaultdict
from copy import deepcopy
from dataclasses import dataclass, replace
from typing import Optional

from dispatcher.plan import integer, plan_intake
from scheduling.refill import bounded
from scheduling.refill.intake import Snapshot, _candidates, _leases, _prepare
from scheduling.resume_gate.gate import Reading
from scheduling.resume_gate.unclaimed import Candidate, UnclaimedGate


@dataclass(frozen=True)
class Alternative:
    pinned: Optional[bool]
    candidate: Candidate


@dataclass(frozen=True)
class Poll:
    minute: int
    snapshot: Snapshot
    readings: Optional[dict]
    alternatives: dict  # proposal ID -> Alternative, absent means primary only


class _Evidence:
    """Count both gate probes and entries read for change detection."""
    def __init__(self, readings):
        self.readings = readings if readings is not None else {}
        self.checks = self.indexed = 0

    def get(self, scope):
        self.checks += 1
        return self.readings.get(scope)

    def items(self):
        for key, value in self.readings.items():
            self.indexed += 1
            yield key, value


class _Sweep:
    """Keep unfinished indices, including earlier rows affected by a change."""
    def __init__(self):
        self.pending = set()
        self.previous = {}
        self.states = set()
        self.watch = defaultdict(set)
        self.full = defaultdict(set)
        self.no_fit = {}

    def refresh(self, rows, poll, evidence, prepared, snapshot):
        for role, free in (("build", snapshot.build_slots), ("review", snapshot.review_slots)):
            if free:
                self.pending.update(self.full.pop(role, ()))
        states = {(scope, r.state) for scope, r in evidence.items()
                  if isinstance(r, Reading) and r.scope == scope
                  and r.observed == poll.minute and r.valid_at(poll.minute)}
        for scope, _ in states ^ self.states:
            self.pending.update(self.watch[scope])
        self.states = states
        self.watch.clear()
        for i, (source, claim) in enumerate(rows):
            alt = poll.alternatives.get(claim.attempt_id)
            repo, issue = claim.work.identity
            if source == "resume":
                ownership = _leases(prepared.audit["projects"][repo], issue)
            else:
                ownership = prepared.projects[repo]["inventory"]["excluded"].get(issue)
                if i in self.no_fit and self.no_fit[i] != prepared.data["projects"][repo]["dispatcher"]:
                    self.pending.add(i)
                    del self.no_fit[i]
            controls = (claim, alt, ownership)
            if self.previous.get(i) != controls:
                self.pending.add(i)
            self.previous[i] = controls
            self.watch[claim.scope].add(i)
            if alt and alt.pinned is False:
                self.watch[alt.candidate.scope].add(i)


def _batch(snapshot, rows, order, alternatives, limit):
    # Resolve any switch before spending capacity on lower priorities.
    indices = []
    for i in order:
        indices.append(i)
        alt = alternatives.get(rows[i][1].attempt_id)
        if (alt and alt.pinned is not True) or len(indices) == limit:
            break
    resumes = tuple(rows[i][1] for i in indices if rows[i][0] == "resume")
    backlog = tuple(rows[i][1] for i in indices if rows[i][0] == "backlog")
    return indices, replace(snapshot, resumes=resumes, backlog=backlog)


def _fallback(row, alt, minute, evidence):
    decision, = UnclaimedGate().scan(
        minute, [alt.candidate], evidence.get,
        policy_revision="current" if alt.pinned is False else None)
    return dict(row, provider=alt.candidate.work.provider, reason=decision.reason)


class _Lane:
    """Simulated selections occupy their slots and paths for the whole run."""
    def __init__(self, limits):
        self.limits = limits
        self.sweep = _Sweep()
        self.claims = {}
        self.reservations = defaultdict(list)
        self.cost = Counter()
        self.pages = []

    def _snapshot(self, base):
        used = Counter(row["role"] for row in self.claims.values())
        snapshot = replace(base, bundle=deepcopy(base.bundle),
                           build_slots=max(0, base.build_slots - used["build"]),
                           review_slots=max(0, base.review_slots - used["review"]))
        for repo, reservations in self.reservations.items():
            data = snapshot.bundle["projects"][repo]["dispatcher"]["data"]
            data["claims"].extend(reservations)
            if data["budget_remaining"] is not None:
                data["budget_remaining"] = max(0, data["budget_remaining"] - self.cost[repo])
        return snapshot

    def _accept(self, snapshot, row):
        repo, issue = row["repo"], row["issue"]
        self.claims[repo, issue] = row
        if row["source"] == "backlog":
            data = snapshot.bundle["projects"][repo]["dispatcher"]["data"]
            task = next(t for t in data["tasks"] if t["issue"] == issue)
            self.reservations[repo].append({k: task[k] for k in ("issue", "reads", "writes")})
            self.cost[repo] += task["estimate"] or 0

    def run(self, poll, rows, prepared):
        evidence = _Evidence(poll.readings)
        visits = []
        page = dict(minute=poll.minute, gaps=prepared.gaps, visits=visits, rows=0, checks=0,
                    indexed=0, stop="unknown", pending=None)
        self.pages.append(page)
        if prepared.gaps:
            return

        snapshot = self._snapshot(poll.snapshot)
        if self.limits:
            self.sweep.refresh(rows, poll, evidence, prepared, snapshot)
            row_limit, lookup_limit = self.limits
            pending = self.sweep.pending
        else:
            # Independent exhaustive pass from the front, with its own ledger.
            pending = set(range(len(rows)))
            row_limit = lookup_limit = 2 * len(rows)
        pending.difference_update(i for i, (_, c) in enumerate(rows)
                                  if c.work.identity in self.claims)
        order = iter(sorted(pending))
        stop = "end"
        while pending:
            if not (snapshot.build_slots or snapshot.review_slots):
                stop = "filled"
                break
            if len(visits) >= row_limit:
                stop = "row_limit"
                break
            indices, batch = _batch(snapshot, rows, order, poll.alternatives,
                                    row_limit - len(visits))
            if self.limits:
                result = plan_intake(batch, poll.minute, evidence, row_limit=len(indices),
                                     lookup_limit=lookup_limit - evidence.checks)
            else:
                result = bounded.poll(batch, poll.minute, evidence, queue_id="audit",
                                      limit=len(indices))
            if result["gaps"]:
                page["gaps"] = result["gaps"]
                stop = "unknown"
                break
            for i, row in zip(indices, result["decisions"]):
                visits.append(dict(row, index=i))
                if row["reason"] == "lookup_limit":
                    stop = "lookup_limit"
                    break
                alt = poll.alternatives.get(row["attempt"])
                if row["reason"] == "held" and alt and alt.pinned is not True:
                    if len(visits) >= row_limit or evidence.checks >= lookup_limit:
                        stop = "row_limit" if len(visits) >= row_limit else "lookup_limit"
                        break  # Retry the primary too, on fresh evidence.
                    row = _fallback(row, alt, poll.minute, evidence)
                    visits.append(dict(row, index=i, fallback=True))
                pending.remove(i)
                if row["reason"] == "role_full":
                    # Restore priority when the role next has a free slot.
                    self.sweep.full[row["role"]].add(i)
                if row["reason"] == "does_not_fit":
                    self.sweep.no_fit[i] = prepared.data["projects"][row["repo"]]["dispatcher"]
                if row["reason"] == "eligible":
                    self._accept(snapshot, row)
            if stop != "end":
                break
            if result["stop"] == "filled":
                stop = "filled"
                break
            if pending:
                snapshot = self._snapshot(poll.snapshot)
        page.update(rows=len(visits), checks=evidence.checks, indexed=evidence.indexed,
                    stop=stop, pending=None if page["gaps"] else len(pending))

    def report(self, projects):
        counts = Counter(repo for repo, issue in self.claims)
        totals = {k: sum(p[k] for p in self.pages) for k in ("rows", "checks", "indexed")}
        unknown = any(p["gaps"] or any(v["reason"] == "unknown" for v in p["visits"])
                      for p in self.pages)
        return dict(polls=self.pages, claims=list(self.claims.values()),
                    by_project={p: counts[p] for p in sorted(projects)},
                    unknown=unknown, **totals)


def _validate(rows, alternatives):
    proposals = {c.attempt_id: c for source, c in rows if source == "backlog"}
    for key, alt in alternatives.items():
        primary = proposals.get(key)
        if (not primary or not isinstance(alt, Alternative)
                or not isinstance(alt.candidate, Candidate)
                or (alt.pinned is not None and type(alt.pinned) is not bool)
                or primary.work.identity != alt.candidate.work.identity
                or primary.work.kind != alt.candidate.work.kind):
            raise ValueError("expected one exact build alternative for a backlog proposal")


def replay(polls, *, row_limit, lookup_limit):
    """Replay one fixed ordered feed in a single access domain."""
    integer(row_limit, "row limit")
    integer(lookup_limit, "lookup limit")
    scan = _Lane((row_limit, lookup_limit))
    audit = _Lane(None)
    order = None
    minute = 0
    projects = None
    for poll in polls:
        minute = integer(poll.minute, "minute", minute)
        prepared = _prepare(poll.snapshot, minute)
        if projects is None:
            projects = set(prepared.projects)
        if projects != set(prepared.projects):
            raise ValueError("project set changed")
        rows = list(_candidates(poll.snapshot))
        if not prepared.gaps:
            current = [(s, c.work, c.attempt_id, c.account, c.window, c.offer) for s, c in rows]
            if order is not None and order != current:
                raise ValueError("ordered feed or pinned primary changed")
            order = current
            _validate(rows, poll.alternatives)
        for lane in (scan, audit):
            lane.run(poll, rows, prepared)
    if projects is None:
        raise ValueError("expected at least one poll")
    actual, reference = scan.report(projects), audit.report(projects)
    unknown = actual["unknown"] or reference["unknown"]
    missed = sorted(audit.claims.keys() - scan.claims.keys())
    return dict(bounded=actual, exhaustive=reference, confirmed_missed=missed,
                eligible_missed=None if unknown else len(missed),
                extra=sorted(scan.claims.keys() - audit.claims.keys()))
