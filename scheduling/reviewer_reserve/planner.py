"""One offline batch. No clients, external holds or dispatch."""
from collections import defaultdict
from dataclasses import dataclass

from scheduling.pressure.gate import Gate
from .snapshot import parse


def match(options, free):
    """Augment in age order, moving earlier reviews only to another free seat."""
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

    for name in options:
        place(name, set())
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

    def probe(work):
        decisions = gate.poll(now, sample, work).decisions
        for decision in decisions:
            if decision.admitted:
                gate.cancel(decision.work)
        return decisions

    def coverage():
        options, blocked = {}, {}
        for job in reviews:
            choices = [p for p in job.routes if free.get(p, 0)]
            # Gate checks identity and fleet pressure independently of provider.
            if choices:
                decision, = probe([job.work(choices[0])])
                if not decision.admitted:
                    blocked[job.name] = decision.reason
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
    decisions = []
    for job in builds:
        attempts = []
        row = dict(job=job.name, unknown=job.unknown, excluded=job.excluded,
                   attempts=attempts, route=None)
        decisions.append(row)
        for provider, route in job.routes.items():
            attempt = dict(provider=provider, route=route)
            attempts.append(attempt)
            if not complete:
                attempt["reason"] = "review_count_mismatch"
                continue
            if not free.get(provider):
                attempt["reason"] = "unknown" if provider not in free else "no_capacity"
                continue
            work = job.work(provider)
            decision, = gate.poll(now, sample, [work]).decisions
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
        elif current.options[name]:
            action = "wait_for_reviewer"
        elif job.unknown:
            action = "refresh_evidence"
        elif job.routes:
            action = "wait_for_capacity"
        else:
            action = "manual_independent_review"
        results.append(dict(job=name, age=now - job.ready, available=current.options[name],
                            action=action, provider=provider, route=job.routes.get(provider),
                            excluded=job.excluded, unknown=job.unknown))
    return dict(minute=now, review_count_matches=complete, initial_coverage=initial,
                builds=decisions, coverage=current.assigned, reviews=results)
