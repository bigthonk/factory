"""Estimate relief for a confirmed provider hold from a local export."""
import argparse
from collections import Counter
import json
from pathlib import Path

from providers.contract import PROVIDERS, is_count, strict_json
from scheduling.pressure.gate import Gate
from scheduling.reviewer_reserve.planner import match
from scheduling.reviewer_reserve.snapshot import fields, label, parse


def _windows(provider_pools, pools):
    """Project one physical allowance into Reserve's provider window format."""
    if not isinstance(provider_pools, dict) or not provider_pools.keys() <= set(PROVIDERS):
        raise ValueError("invalid provider mapping")
    if not isinstance(pools, dict):
        raise ValueError("expected quota pools")
    windows = {}
    for provider, name in provider_pools.items():
        pool = pools.get(label(name))
        if pool is not None:
            fields(pool, "workers remaining observed reset review_reserve")
            windows[provider] = dict(idle=pool["workers"], remaining=pool["remaining"],
                                     observed=pool["observed"], reset=pool["reset"])
    return windows


def _inventory(data, now):
    # A partial ownership export cannot establish that any offer is unclaimed.
    if any(value is None for value in data.values()):
        return "missing_export"
    if not is_count(data["minute"]) or data["minute"] != now:
        return "refresh_export"
    for name in ("policy", "pressure"):
        if not isinstance(data[name], dict):
            raise ValueError("invalid policy or pressure")
        if any(value is None for value in data[name].values()):
            return "missing_" + name
    return None


def _capacity(kind, pools, known, used):
    """Apply the allowance floor once to the whole role batch."""
    seats = {}
    limits = {}
    for name in sorted(known):
        pool = pools[name]
        workers = max(0, pool["workers"] - used[name])
        turns = max(0, pool["remaining"] - used[name])
        reserve = pool["review_reserve"] if kind == "build" else 0
        if not is_count(reserve):
            reserve = None
            seats[name] = None
            reason = "unknown_reserve"
        else:
            seats[name] = min(workers, max(0, turns - reserve))
            if not turns:
                reason = "exhausted"
            elif not workers:
                reason = "worker_limit"
            elif not seats[name]:
                reason = "review_reserve"
            else:
                reason = "available"
        limits[name] = dict(workers=workers, turns=turns, protected=reserve,
                            seats=seats[name], reason=reason)
    return seats, limits


def _choices(job, row, held, provider_pools, limits):
    choices = {}
    row["unknown"].extend(job.unknown)
    for provider, route in job.routes.items():
        if provider == held:
            continue
        pool = provider_pools.get(provider)
        reason = limits[pool]["reason"] if pool in limits else "unknown_quota"
        if reason == "unknown_reserve":
            row["unknown"].append(provider + ": missing review reserve")
        row["options"][provider] = dict(route=route, pool=pool, reason=reason)
        if reason == "available":
            choices.setdefault(pool, provider)
    return choices


def report(data, now):
    """Count distinct affected jobs. Only temporary local gates see proposals."""
    fields(data, "minute held_provider pins policy pressure provider_pools pools builds reviews")
    if not is_count(now):
        raise ValueError("invalid current minute")

    def unavailable(reason):
        return dict(status="unknown", reason=reason, counts=None, jobs=None)

    gap = _inventory(data, now)
    if gap:
        return unavailable(gap)
    held, pins = data["held_provider"], data["pins"]
    if held not in PROVIDERS or not isinstance(pins, dict):
        raise ValueError("expected held provider and job pins")
    provider_pools, pools = data["provider_pools"], data["pools"]
    windows = _windows(provider_pools, pools)
    _, policy, sample, free, builds, reviews = parse(dict(
        minute=data["minute"], policy=data["policy"], pressure=data["pressure"],
        windows=windows, builds=data["builds"], reviews=data["reviews"]))
    if (not pins.keys() <= {j.name for j in builds + reviews}
            or any(j.name not in pins for j in builds)
            or any(p is not None and type(p) is not bool for p in pins.values())):
        raise ValueError("invalid or incomplete target pins")
    if not 0 <= now - sample.observed <= policy.max_age:
        return unavailable("refresh_pressure")
    if sample.pending_reviews != len(reviews):
        return unavailable("incomplete_reviews")

    occupied = {}
    for work in sample.running + sample.reserved:
        if occupied.setdefault(work.identity, work) != work:
            return unavailable("conflicting_work")
        if work.provider not in provider_pools:
            return unavailable("unknown_reservation_pool")
    if held not in free:
        return unavailable("unknown_held_quota")
    if windows[held]["remaining"] != 0:
        return dict(status="not_exhausted", counts=None, jobs=None)

    # Aliases of a pool have identical windows. Debit active work exactly once.
    used = Counter(provider_pools[w.provider] for w in occupied.values())
    known = {provider_pools[p] for p in free}
    capacity = {}
    gate = Gate(policy)
    claims = set(sample.claims)
    results = {}
    counts = Counter(unclaimed=0, pinned=0, permitted=0, individually_feasible=0,
                     simultaneous=0, unknown_quota=0)
    protect = False

    # Serve waiting reviews first, including those unrelated to this hold.
    for kind, jobs in (("review", reviews), ("build", builds)):
        seats, capacity[kind] = _capacity(kind, pools, known, used)
        options = {}
        for job in jobs:
            target = job.name in pins
            row = results[job.name] = dict(role=job.kind, target=target, unknown=[],
                                           excluded=job.excluded, options={}, placement=None)
            identity = job.repo, job.key
            if identity in occupied or identity in claims:
                row["reason"] = "occupied" if identity in occupied else "claimed"
                continue
            counts["unclaimed"] += int(target)
            if target and pins[job.name] is True:
                counts["pinned"] += 1
                row["reason"] = "pinned"
                continue
            if target and pins[job.name] is None:
                row["unknown"].append("missing pin policy")
                row["reason"] = "unknown_policy"
                continue

            choices = _choices(job, row, held, provider_pools, capacity[kind])
            if target:
                counts["permitted"] += bool(row["options"])
                counts["unknown_quota"] += int(
                    "quota_unavailable" in job.unknown or any(
                        opt["reason"] == "unknown_quota" for opt in row["options"].values()))
            if not choices:
                row["reason"] = ("unknown" if row["unknown"] else
                                 "no_capacity" if row["options"] else "no_alternative")
                continue
            if protect:
                row["reason"] = "unknown_review_coverage"
                continue
            probe = job.work(next(iter(choices.values())))
            decision, = gate.poll(now, sample, [probe]).decisions
            if not decision.admitted:
                row["reason"] = decision.reason
                continue
            gate.cancel(probe)
            counts["individually_feasible"] += int(target)
            options[job.name] = choices

        # Match by pool, never by route or repository. Gate limits within
        # a role are independent of which compatible pool wins the match.
        assigned = match(options, seats)
        for job in jobs:
            row = results[job.name]
            if job.name in options:
                pool = assigned.get(job.name)
                if pool is None:
                    row["reason"] = "shared_capacity"
                else:
                    provider = options[job.name][pool]
                    decision, = gate.poll(now, sample, [job.work(provider)]).decisions
                    row["reason"] = decision.reason
                    if decision.admitted:
                        row["placement"] = job.routes[provider]
                        counts["simultaneous"] += int(row["target"])
                        used[pool] += 1
            if job.kind == "review" and row["unknown"] and not row["placement"]:
                protect = True

    status = "partial" if any(row["unknown"] for row in results.values()) else "complete"
    return dict(status=status, counts=dict(counts), capacity=capacity, jobs=results)


def example():
    from scheduling.reviewer_reserve.replay import job

    def pool(remaining, observed=60, reserve=0):
        return dict(workers=4, remaining=remaining, observed=observed,
                    reset=90, review_reserve=reserve)

    return dict(
        minute=60, held_provider="codex",
        policy=dict(cap=6, review_slots=1, recovery_slots=1),
        pressure=dict(observed=60, host_percent=30, ci_wait=0, pending_reviews=0,
                      running=[], reserved=[dict(repo="orchard", key="prior",
                                                provider="claude", kind="build")],
                      claims=[["grove", "owned"]]),
        provider_pools=dict(codex="weekly", claude="shared", gemini="shared", grok="old"),
        pools=dict(weekly=pool(0), shared=pool(3, reserve=1), old=pool(4, observed=54)),
        builds=[job("grove", "fixed", 60, []), job("grove", "one", 60, ["claude"]),
                job("orchard", "two", 60, ["gemini"]), job("grove", "stale", 60, ["grok"]),
                job("grove", "owned", 60, ["claude"])],
        reviews=[],
        pins={"grove#fixed": True, "grove#one": False, "orchard#two": False,
              "grove#stale": False, "grove#owned": False})


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    source = parser.add_mutually_exclusive_group()
    source.add_argument("--snapshot", type=Path)
    source.add_argument("--example", action="store_true", help="print the synthetic input")
    parser.add_argument("--minute", type=int)
    args = parser.parse_args()
    if args.snapshot and args.minute is None:
        parser.error("--snapshot requires --minute")
    try:
        data = strict_json(args.snapshot.read_text(encoding="utf-8")) if args.snapshot else example()
        now = args.minute if args.minute is not None else data["minute"]
        print(json.dumps(data if args.example else report(data, now), indent=2))
    except (ValueError, TypeError, OSError):
        parser.error("invalid or unreadable snapshot")


if __name__ == "__main__":
    main()
