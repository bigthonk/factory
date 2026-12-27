"""One offline batch. No clients, external holds or dispatch."""
from collections import defaultdict
from dataclasses import dataclass

from scheduling.pressure.gate import Decision, Gate
from .snapshot import parse


def match(options, free, *, limit=None):
    """Augment in priority order, moving earlier jobs only to another free seat."""
    owners = defaultdict(list)

    def place(name, visited):
        for provider in options[name]:
            if provider in visited:
                continue
            visited.add(provider)
            seats = owners[provider]
            if len(seats) < free[provider]:
                seats.append(name)
                return True
            for index, earlier in enumerate(seats):
                if place(earlier, visited):
                    seats[index] = name
                    return True
        return False

    placed = 0
    for name in options:
        if placed == limit:
            break
        if place(name, set()):
            placed += 1
    return {name: provider for provider, names in owners.items() for name in names}


@dataclass
class Coverage:
    options: dict
    assigned: dict
    blocked: dict


def plan(data, *, reserve=True):
    now, policy, sample, free, builds, reviews = parse(data)
    gate = Gate(policy)
    complete = sample.pending_reviews == len(reviews)
    sample_error = None

    def poll(work):
        # Preserve the first rejection. Re-polling a conflicting snapshot
        # would replace the original conflicting_work diagnostic.
        nonlocal sample_error
        if not work:
            return ()
        if sample_error:
            return tuple(Decision(w, sample_error) for w in work)
        decisions = gate.poll(now, sample, work).decisions
        if decisions and decisions[0].reason in ("conflicting_work", "stale_sample", "future_sample"):
            sample_error = decisions[0].reason
        return decisions

    def probe(work):
        decisions = poll(work)
        for decision in decisions:
            if decision.admitted:
                gate.cancel(decision.work)
        return decisions

    def gate_reason(job):
        # Gate checks fleet pressure and identity independently of provider.
        # This temporary probe never grants a route or leaves a hold.
        decision, = probe([job.work("unassigned")])
        return None if decision.admitted else decision.reason

    def coverage():
        options, blocked = {}, {}
        for job in reviews:
            choices = [p for p in job.routes if free.get(p, 0)]
            reason = gate_reason(job)
            if reason:
                blocked[job.name] = reason
                choices = []
            options[job.name] = choices
        matched = match(options, free)
        # Separate individual availability from simultaneous fleet capacity.
        batch = [job.work(matched[job.name]) for job in reviews if job.name in matched]
        assigned = {}
        for decision in probe(batch):
            name = "#".join(decision.work.identity)
            if decision.admitted:
                assigned[name] = decision.work.provider
            else:
                blocked[name] = decision.reason
        return Coverage(options, assigned, blocked)

    current = coverage()
    initial = current.assigned
    uncertain = [job.name for job in reviews if job.unknown
                 and job.name not in initial and job.name not in current.blocked]
    decisions = []
    for job in builds:
        attempts = []
        reason = gate_reason(job)
        row = dict(job=job.name, unknown=job.unknown, excluded=job.excluded, gate_reason=reason,
                   attempts=attempts, route=None, provider=None)
        decisions.append(row)
        for provider, route in job.routes.items():
            attempt = dict(provider=provider, route=route)
            attempts.append(attempt)
            if reason:
                attempt["reason"] = reason
                continue
            if not complete:
                attempt["reason"] = "review_count_mismatch"
                continue
            if uncertain:
                attempt.update(reason="unknown_review_coverage", refresh=uncertain)
                continue
            if not free.get(provider):
                attempt["reason"] = "unknown" if provider not in free else "no_capacity"
                continue
            work = job.work(provider)
            decision, = poll([work])
            if not decision.admitted:
                attempt["reason"] = decision.reason
                continue
            free[provider] -= 1
            after = coverage()
            last = [name for name, choices in current.options.items()
                    if choices and not after.options[name]]
            displaced = [name for name in current.assigned if name not in after.assigned]
            attempt.update(before=len(current.assigned), after=len(after.assigned),
                           last_for=last, displaced=displaced)
            if reserve and (last or displaced):
                gate.cancel(work)
                free[provider] += 1
                attempt["reason"] = "protect_review"
                continue
            attempt["reason"] = "admitted"
            row.update(route=route, provider=provider)
            current = after
            break

    results = []
    for job in reviews:
        name = job.name
        provider = current.assigned.get(name)
        if provider:
            action = "review"
        elif name in current.blocked:
            action = current.blocked[name]
        elif job.unknown:
            action = "refresh_evidence"
        elif current.options[name]:
            action = "wait_for_reviewer"
        elif job.routes or "quota_exhausted" in job.excluded:
            action = "wait_for_capacity"
        else:
            action = "manual_independent_review"
        results.append(dict(job=name, age=now - job.ready, available=current.options[name],
                            action=action, provider=provider, route=job.routes.get(provider),
                            excluded=job.excluded, unknown=job.unknown))
    return dict(minute=now, review_count_matches=complete, initial_coverage=initial,
                builds=decisions, coverage=current.assigned, reviews=results)
