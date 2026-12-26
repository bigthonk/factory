"""Measure first deliveries and the evidence behind each worker handoff."""
from collections import defaultdict

from metrics.memory import report as memory
from metrics.scorecard import scorecard
from .inputs import RowError, fields, first_acceptances, key, require, stream, validate

STAGES = ("available", "delivered", "opened", "cited", "used", "verified")
LOSSES = ("writer_omission", "never_asked", "retrieval_miss", "delivery_miss",
          "unopened", "unused", "stale_action", "stale_after_read")
PROBLEMS = ("connection_failed", "access_denied", "lookup_outage", "degraded_lookup",
            "stale_lookup", "failed", "repeat_questions", "repeat_investigations", "review_rework")
COSTS = ("actual", "estimated")


def any_known(values):
    """One positive suffices. A negative requires full coverage."""
    if True in values:
        return True
    return None if None in values else False


def when(condition, value):
    return value if condition else None


def contains(rows, kind, name):
    observations = [name in e["evidence"] for _, e in rows if e["kind"] == kind]
    return any(observations) if observations else None


def action_results(facts, reads, authors, accepted, changes, landings):
    if "actions" not in facts:
        return dict(used=None, verified=None, stale_action=None, stale_after_read=None)
    verified, stale, ignored = [], [], []
    for action in facts["actions"]:
        old = action.get("superseded")
        stale.append(None if old is None else bool(old))
        if old is None:
            ignored.append(None)
        elif old:
            # Cross-stream minute ties cannot prove the worker saw it first.
            opened = [e["minute"] for _, e in reads
                      if e["kind"] == "read" and old["correction"] in e["evidence"]]
            if any(old["minute"] <= minute < action["minute"] for minute in opened):
                ignored.append(True)
            elif action["minute"] in opened or contains(reads, "read", old["correction"]) is None:
                ignored.append(None)
            else:
                ignored.append(False)
        check = action.get("check")
        change = action["change"]
        if changes is None:
            verified.append(None)
        elif change not in changes:
            verified.append(False)
        elif (check and check["by"] not in authors and check["minute"] >= accepted
              and action["minute"] <= landings[change]):
            verified.append(check["retained"])
        else:
            verified.append(None)
    return dict(used=bool(facts["actions"]), verified=any_known(verified),
                stale_action=any_known(stale) if stale else None,
                stale_after_read=any_known(ignored) if ignored else None)


def handoff(name, facts, rows, available, authors, accepted, changes, landings, connected):
    delivered = facts.get("delivered")
    opened = contains(rows, "read", name)
    cited = contains(rows, "cited", name)
    request = facts.get("request")
    lookup = next(((n, e) for n, e in rows if e["kind"] == "lookup" and e["id"] == request), None)
    returned = contains(rows, "lookup", name)
    miss = None
    if available and lookup and lookup[1]["status"] in ("ok", "no_hits"):
        # A start snapshot cannot establish availability at an earlier preflight.
        number, result = lookup
        at_lookup = next((e for n, e in reversed(rows) if e["kind"] == "available"
                          and (e["minute"], n) < (result["minute"], number)), None)
        if at_lookup and name in at_lookup["evidence"]:
            miss = name not in result["evidence"]
    # A prefetch or another request can already have found this item.
    results = action_results(facts, rows, authors, accepted, changes, landings)
    reached = opened or cited or results["used"]
    can_ask = connected and not returned and not reached
    request_known = request is False or lookup is not None
    receipt_known = delivered is True or (delivered is False and not reached)
    return dict(
        available=available, delivered=delivered, opened=opened, cited=cited, **results,
        writer_omission=when("recorded" in facts, facts.get("recorded") is False),
        never_asked=when(available and delivered is False and can_ask and request_known, request is False),
        retrieval_miss=miss,
        delivery_miss=when(returned and receipt_known, not delivered),
        unopened=when(delivered and opened is not None, not opened),
        unused=when(opened and results["used"] is not None, not results["used"]),
    )


def audit_check(condition, line):
    if not condition:
        raise RowError(f"Invalid audit row {line}.")


def observations(rows):
    outcome, handoffs = (None, {}), {}
    for n, row in rows:
        if row["kind"] == "outcome":
            audit_check(outcome[0] is None, n)
            outcome = n, row
        else:
            audit_check(row["evidence"] not in handoffs, n)
            handoffs[row["evidence"]] = n, row
    return outcome, handoffs


def repair_writes(name, facts, rows, writes, start, end, line):
    """Find mid-attempt writes before the first observed contact with this item."""
    signs = [(e["minute"], n) for n, e in rows
             if e["kind"] in ("available", "lookup", "read", "cited", "verified")
             and name in e["evidence"]]
    # An action has no ordering relative to memory rows in the same minute.
    signs.extend((action["minute"], 0) for action in facts.get("actions", []))
    if not signs and not facts.get("delivered"):
        return []
    first = min(signs, default=(end + 1, 0))
    prior = [(n, who) for minute, n, who in writes
             if start <= minute <= min(end, facts["minute"]) and (minute, n) < first]
    if facts.get("recorded") is False:
        audit_check(prior, line)
    return prior


def attempt_report(span, assignment, mem, audit, writers, accepted, changes, landings):
    start, stop = span["start"], span["stop"]
    end = min(accepted, stop) if stop is not None else accepted
    rows = [(n, e) for n, e in mem if start is not None and e["minute"] <= end
            and (start <= e["minute"] or e["kind"] in ("lookup", "available"))]
    (outcome_line, outcome), inventory = observations(audit)
    statuses = [e["status"] for _, e in rows if e["kind"] == "lookup"]
    connected = outcome.get("connected")
    if connected is False:
        audit_check(not any(e["kind"] == "lookup" and (e["status"] == "no_hits" or e["evidence"])
                            for _, e in rows), outcome_line)
    worker = assignment["worker"] if assignment else None
    result = dict(
        memory_rows=[n for n, _ in mem], outcome_row=outcome_line,
        assigned=assignment is not None, started=start is not None, stopped=stop is not None,
        connection_failed=when(connected is not None, not connected),
        access_denied=when(statuses, "denied" in statuses),
        lookup_outage=when(statuses, any(s in ("unavailable", "timeout") for s in statuses)),
        degraded_lookup=when(statuses, "degraded" in statuses),
        stale_lookup=when(statuses, "stale" in statuses),
        failed=outcome.get("failed"), review_rework=outcome.get("review_rework"),
        repeat_questions=outcome.get("repeat_questions"),
        repeat_investigations=outcome.get("repeat_investigations"),
        handoffs=[], unknown_origin=0, own=0,
        **{basis: span["costs"].get(basis) for basis in COSTS})
    snapshots = [e for _, e in rows if e["kind"] == "available" and e["minute"] <= start]
    snapshot = set(snapshots[-1]["evidence"]) if snapshots else set()
    result["snapshot"] = bool(snapshots)
    if not worker or assignment["memory"] == "off" or start is None:
        result["unlinked"] = len(inventory)
        return result
    result["unlinked"] = 0
    # Include known cross-worker items even if no supplemental audit was captured.
    for name in sorted(snapshot | inventory.keys()):
        line, facts = inventory.get(name, (None, {}))
        earlier = [(n, who) for minute, n, who in writers[name] if minute < start]
        sources = {who for _, who in earlier}
        if facts:
            sources.add(facts["writer"])
        if worker in sources or not sources:
            result["own" if worker in sources else "unknown_origin"] += 1
            continue
        if "actions" in facts:
            for action in facts["actions"]:
                audit_check(start <= action["minute"] and (stop is None or action["minute"] <= stop), line)
            facts = dict(facts, actions=[a for a in facts["actions"] if a["minute"] <= accepted])
        writer_rows = [n for n, _ in earlier]
        if facts.get("recorded") is False:
            audit_check(name not in snapshot and not earlier, line)
        if not earlier and name not in snapshot and not facts.get("recorded"):
            repairs = repair_writes(name, facts, rows, writers[name], start, end, line)
            if any(who == worker for _, who in repairs):
                result["own"] += 1
                continue
            writer_rows.extend(n for n, _ in repairs)
        authors = sources | {worker} | {who for _, _, who in writers[name]}
        available = name in snapshot if snapshots else None
        values = handoff(name, facts, rows, available, authors, accepted, changes, landings, connected)
        result["handoffs"].append(dict(
            audit_row=line, writer_rows=writer_rows,
            evidence=memory_label(mem, name), **values))
    return result


def memory_label(rows, name):
    """First list occurrence in this attempt, when present."""
    for n, row in rows:
        if isinstance(row.get("evidence"), list) and name in row["evidence"]:
            return [n, row["evidence"].index(name) + 1]
    return None


def rate(values):
    missing = values.count(None)
    return dict(positive=sum(bool(v) for v in values), observed=len(values) - missing,
                missing=missing)


def summarize(issues):
    attempts = [a for i in issues for a in i["attempts"]]
    pairs = [p for a in attempts for p in a["handoffs"]]
    return dict(
        issues=len(issues), attempts=len(attempts), handoffs=len(pairs),
        reopened=sum(i["reopened"] for i in issues),
        coverage={k: sum(a[k] for a in attempts) for k in
                  ("assigned", "started", "stopped", "snapshot", "own", "unlinked", "unknown_origin")},
        stages={k: rate([p[k] for p in pairs]) for k in STAGES},
        handoff_failures={k: rate([p[k] for p in pairs]) for k in LOSSES},
        attempt_failures={k: rate([a[k] for a in attempts]) for k in PROBLEMS},
        per_attempt={k: memory.known([a[k] for a in attempts])
                     for k in (*COSTS, "review_rework", "repeat_questions", "repeat_investigations")},
        per_issue={k: memory.known([i[k] for i in issues])
                   for k in ("elapsed_minutes", "retries", "reviews", "failed_checks")})


def paths(issues):
    examples = {}
    for i, issue in enumerate(issues, 1):
        for k in ("reopened", "failed_checks"):
            if issue[k]:
                examples.setdefault(k, [i])
        for j, attempt in enumerate(issue["attempts"], 1):
            for k in PROBLEMS:
                if attempt[k]:
                    examples.setdefault(k, [i, j])
            for h, pair in enumerate(attempt["handoffs"], 1):
                for k in LOSSES:
                    if pair[k]:
                        examples.setdefault(k, [i, j, h])
    return examples


def compare(groups):
    """Only compare complete, single-model assignments with a matching arm."""
    return [dict(zip((*memory.COHORT, "model"), cohort),
                 **{arm: summarize(arms[arm]) for arm in memory.ARMS})
            for cohort, arms in groups.items() if all(arms.values())]


def build(project, start, end, as_of):
    require(all(map(memory.is_count, (start, end, as_of))) and start < end <= as_of)
    fields(project, ("events",), ("memory", "audit"))
    events = stream(project, "events", scorecard.validate, as_of)
    mem = stream(project, "memory", memory.validate, as_of)
    audit = stream(project, "audit", validate, as_of)
    raw, _, _, _, _, _ = scorecard.collect([e for _, e in events])
    ran = {(i, a) for i, r in raw.items() for a, span in r["attempts"].items() if scorecard.has_run(span)}
    assignments = {key(e) for _, e in mem if e["kind"] == "assigned"}
    joinable = ran & assignments
    linked = [(n, e) for n, e in mem if key(e) in joinable]
    sidecar = memory.Sidecar()
    lookups = set()
    for n, e in linked:
        try:
            sidecar.add(e, ran)
        except memory.InputError:
            raise RowError(f"Invalid memory row {n}.") from None
        if e["kind"] == "lookup":
            lookups.add((key(e), e["id"]))
    histories, records = defaultdict(list), defaultdict(list)
    extras, writers = defaultdict(list), defaultdict(list)
    landings, contents = {}, defaultdict(set)
    for position, (n, e) in enumerate(events):
        histories[e["issue"]].append((position, n, e))
        if e["kind"] == "landed":
            change = e.get("change", e["issue"] + " unnamed")
            landings[change] = e["minute"]
            contents[change].add(change)
            # Freeze each stack when its parent lands. A later child did
            # not travel with that landing, even within the same minute.
            if "into" in e and e["into"] not in landings:
                contents[e["into"]].update(contents[change])
    for n, e in linked:
        records[key(e)].append((n, e))
        if e["kind"] == "wrote":
            writers[e["evidence"]].append((e["minute"], n, sidecar.attempts[key(e)]["worker"]))
    for n, e in audit:
        extras[key(e)].append((n, e))

    issues, groups = [], {}
    for name, (position, proof, changes) in first_acceptances(events):
        accepted = events[position][1]["minute"]
        if not start <= accepted < end:
            continue
        accepted_content = None
        if name + " unnamed" not in changes:
            accepted_content = set().union(*(contents[c] for c in changes))
        history = histories[name]
        before = [e for p, _, e in history if p <= position]
        delivery = scorecard.collect(before)[0][name]
        scored = scorecard.score_issue(delivery, {}, {}, accepted)
        reopening = [n for p, n, e in history if p > position and e["kind"] == "reopened"]
        attempts = []
        for a, span in delivery["attempts"].items():
            if not scorecard.has_run(span):
                continue
            k = (name, a)
            # Include final bills and stops for these attempts, even if recorded later.
            full = raw[name]["attempts"][a]
            attempt = attempt_report(full, sidecar.attempts.get(k), records[k], extras[k],
                                     writers, accepted, accepted_content, landings)
            attempt["event_rows"] = [n for _, n, e in history if e.get("attempt", name + " unnamed") == a
                                     and e["kind"] in ("started", "stopped", "cost")]
            attempts.append(attempt)
        elapsed = None
        if scored["active_time"]["status"] in ("observed", "open"):
            elapsed = accepted - min(a["start"] for a in delivery["attempts"].values()
                                     if scorecard.has_run(a))
        issue = dict(acceptance_row=events[proof][0], completed_row=events[position][0],
                     event_rows=[n for p, n, _ in history if p <= position],
                     reopened=bool(reopening), reopen_rows=reopening, attempts=attempts,
                     reviews=delivery["reviews"], failed_checks=sum(e["kind"] == "failed" for e in before),
                     retries=scored["retries"]["count"], elapsed_minutes=elapsed)
        issues.append(issue)
        joined = memory.Issue(name, None, delivery, scored, sidecar)
        if joined.cohort:
            groups.setdefault(joined.cohort, {"on": [], "off": []})[joined.arm].append(issue)
    return dict(
        window=dict(start=start, end=end, as_of=as_of),
        project_gaps=dict(unjoined_memory_rows=len(mem) - len(linked),
                          unmatched_audit_rows=sum(key(e) not in ran for _, e in audit),
                          unresolved_requests=sum(isinstance(e.get("request"), str) and
                                                  (key(e), e["request"]) not in lookups for _, e in audit)),
        summary=summarize(issues), matched=compare(groups), examples=paths(issues), issues=issues)


def aggregate(report):
    """No path, identifier, date, dollar amount or duration leaves the local view."""
    counts = dict(report["summary"], project_gaps=report["project_gaps"])
    for unit in ("per_attempt", "per_issue"):
        counts[unit] = {k: dict(recorded=v["recorded"], missing=v["missing"])
                        for k, v in counts[unit].items()}
    return counts
