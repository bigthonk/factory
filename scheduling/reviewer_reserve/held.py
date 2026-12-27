"""Propose a single batch for explicitly outstanding independent decisions."""
from collections import defaultdict

from providers.contract import PROVIDERS, is_count

from .planner import match
from .snapshot import capacity, fields, label, rows


# A matching path can visit each owner once. Bound recursive depth independently
# of the number of cases and the reported size of any quota window.
MAX_OWNERS = 128


def _name(value):
    return label(value).strip().casefold()


def _cases(holds, now):
    cases = {}
    for item in rows(holds):
        fields(item, "issue revision ready verified human_only owners eligible")
        if not isinstance(item["issue"], str) or item["issue"].count("#") != 1:
            raise ValueError("expected repository#key")
        repo, key = item["issue"].split("#")
        issue = _name(repo) + "#" + _name(key)
        label(item["revision"])
        if not is_count(item["ready"]) or item["ready"] > now:
            raise ValueError("invalid hold minute")
        for flag in ("verified", "human_only"):
            if item[flag] is not None and type(item[flag]) is not bool:
                raise ValueError("expected boolean or null")
        case = dict(item, issue=issue)
        for key in ("owners", "eligible"):
            if item[key] is not None:
                case[key] = sorted(set(map(_name, rows(item[key]))))
        if cases.setdefault(issue, case) != case:
            raise ValueError("conflicting holds for one issue")
    return sorted(cases.values(), key=lambda c: (c["verified"] is not True, c["ready"], c["issue"]))


def _roster(data):
    if data is None:
        return {}
    if not isinstance(data, dict) or len(data) > MAX_OWNERS:
        raise ValueError(f"expected a roster of at most {MAX_OWNERS} owners")
    roster = {}
    for name, entry in data.items():
        owner = _name(name)
        fields(entry, "provider state")
        if owner in roster or entry["provider"] not in (*PROVIDERS, "human"):
            raise ValueError("duplicate owner or invalid provider")
        if entry["state"] not in ("available", "busy", "reserved", "refused", None):
            raise ValueError("invalid reviewer state")
        roster[owner] = entry
    return roster


def _seats(data, roster):
    """Hold back ordinary review capacity across all owners sharing a provider."""
    free, unknown = capacity(data["minute"], data["windows"])
    reserve = data["review_reserve"]
    if not isinstance(reserve, dict) or not reserve.keys() <= set(PROVIDERS):
        raise ValueError("invalid review reserve")
    for provider in list(free):
        count = reserve.get(provider)
        if not is_count(count):
            unknown[provider] = "missing or invalid review reserve"
            del free[provider]
        else:
            free[provider] = max(0, free[provider] - count)

    pools = defaultdict(list)
    for owner, entry in sorted(roster.items()):
        if entry["state"] == "available" and entry["provider"] != "human":
            pools[entry["provider"]].append(owner)

    # Give excess seats to movable placeholders first. With N owners and K
    # starts, N-K placeholders must stay matched within this pool. This
    # leaves any K owners usable, even when a case needs one particular owner.
    protected = {}
    for provider, owners in pools.items():
        if free.get(provider):
            for index in range(len(owners) - free[provider]):
                protected[provider, index] = owners
    return free, unknown, protected


def _options(case, roster, free, unknown):
    row = dict(issue=case["issue"], revision=case["revision"], verified=case["verified"],
               available=[], excluded={}, unknown={}, reviewer=None)
    if not case["owners"]:
        row["unknown"]["owners"] = "missing exclusions"
    for key in ("human_only", "eligible"):
        if case[key] is None:
            row["unknown"][key] = "missing"
    if row["unknown"]:
        return row

    owners = set(case["owners"])
    for name in case["eligible"]:
        entry = roster.get(name)
        if name in owners:
            row["excluded"][name] = "owner_conflict"
            continue
        if entry is None:
            row["unknown"][name] = "missing roster entry"
            continue
        provider = entry["provider"]
        if provider in PROVIDERS and provider in owners:
            row["excluded"][name] = "owner_conflict"
        elif case["human_only"] and provider != "human":
            row["excluded"][name] = "human_only"
        elif entry["state"] is None:
            row["unknown"][name] = "missing reviewer state"
        elif entry["state"] != "available":
            row["excluded"][name] = entry["state"]
        elif provider != "human" and provider not in free:
            row["unknown"][name] = unknown.get(provider, "missing window")
        elif provider != "human" and not free[provider]:
            row["excluded"][name] = "no_unreserved_capacity"
        else:
            row["available"].append(name)
    return row


def select(data):
    fields(data, "minute observed limit windows review_reserve roster holds")
    now, limit, observed = data["minute"], data["limit"], data["observed"]
    if not is_count(now) or not is_count(limit):
        raise ValueError("invalid minute or batch limit")
    current = is_count(observed) and 0 <= now - observed <= 5
    roster = _roster(data["roster"])
    free, unknown, protected = _seats(data, roster)
    if data["holds"] is None or not current:
        reason = "missing_holds" if data["holds"] is None else "refresh_snapshot"
        return dict(minute=now, pending=None, proposed=None, cases=None, reason=reason)

    cases = _cases(data["holds"], now)
    results = []
    options = protected.copy()
    for case in cases:
        if case["ready"] > observed:
            raise ValueError("hold postdates snapshot")
        row = _options(case, roster, free, unknown)
        row["age"] = now - case["ready"]
        options[row["issue"]] = row["available"]
        results.append(row)
    assigned = match(options, dict.fromkeys(roster, 1), limit=len(protected) + limit)
    proposed = 0
    for row in results:
        reviewer = assigned.get(row["issue"])
        if reviewer:
            row.update(action="propose", reviewer=reviewer)
            proposed += 1
        elif row["available"] and proposed == limit:
            row["action"] = "batch_limit"
        elif row["unknown"]:
            row["action"] = "refresh_evidence"
        elif row["available"]:
            row["action"] = "shared_capacity"
        else:
            row["action"] = "no_eligible_reviewer"
    return dict(minute=now, pending=len(cases), proposed=proposed, cases=results)
