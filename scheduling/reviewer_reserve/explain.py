"""Explain a validated outstanding batch without relaxing eligibility or reserves."""

from providers.contract import is_count

from . import held


def _pool(batch, provider, free, unknown, taken):
    reserve = batch["review_reserve"].get(provider)
    if provider not in free:
        return dict(unknown=unknown.get(provider, "missing window"),
                    review_reserve=reserve if is_count(reserve) else None, left=None)

    window = batch["windows"][provider]
    used = sorted(issue for owner, issue in taken.items()
                  if batch["roster"][owner]["provider"] == provider)
    # One more start needs both balances above the protected and used seats.
    tight = [key for key in ("idle", "remaining") if window[key] <= reserve + len(used)]
    return dict(window=window, review_reserve=reserve, unreserved=free[provider],
                used_by=used, left=free[provider] - len(used), tight=tight)


def _changes(batch, full, providers, busy):
    """Each variant shares the original holds and changes exactly one leaf."""
    if full:
        yield dict(field="limit", value=batch["limit"] + 1), dict(batch, limit=batch["limit"] + 1)
    for owner in sorted(busy):
        roster = batch["roster"].copy()
        roster[owner] = dict(roster[owner], state="available")
        yield dict(owner=owner, field="state", value="available"), dict(batch, roster=roster)
    for provider in sorted(providers):
        for key in ("idle", "remaining"):
            windows = batch["windows"].copy()
            value = windows[provider][key] + 1
            windows[provider] = dict(windows[provider], **{key: value})
            yield dict(provider=provider, field=key, value=value), dict(batch, windows=windows)


def _trial(change, batch, before):
    result = held.select(batch)
    after = {r["issue"]: r["reviewer"] for r in result["cases"] if r["reviewer"]}
    return dict(change=change, proposed=result["proposed"], additional=len(after) - len(before),
                gained={k: v for k, v in after.items() if k not in before},
                moved={k: v for k, v in after.items() if k in before and v != before[k]},
                displaced=sorted(before.keys() - after.keys()))


def _candidate(owner, entry, roles, row, taken, pools, full):
    provider = entry.get("provider")
    identities = [owner] if provider == "human" else [owner, provider]
    conflicts = {key: sorted(roles[key]) for key in identities if key in roles}
    reason = row["excluded"].get(owner)
    missing = row["unknown"].get(owner)
    blocked = [reason] if reason else []
    if not entry:
        missing = "missing roster entry"
    if owner in row["available"] or reason in ("busy", "no_unreserved_capacity"):
        if owner in taken:
            blocked.append("owner_taken")
        if full:
            blocked.append("batch_limit")
        if provider != "human":
            pool = pools[provider]
            if pool["left"] == 0:
                blocked.extend(pool["tight"])
            missing = pool.get("unknown")
    return dict(provider=provider, state=entry.get("state"), conflicts=conflicts,
                assigned_to=taken.get(owner), blocked_by=blocked, unknown=missing)


def explain_batch(batch, plan, selected):
    """Only use candidates from the admitted cases, including movable incumbents."""
    if plan["cases"] is None:
        return None
    roster = batch["roster"]
    free, unknown, _ = held._seats(batch, roster)
    before = {r["issue"]: r["reviewer"] for r in plan["cases"] if r["reviewer"]}
    taken = {owner: issue for issue, owner in before.items()}
    left = batch["limit"] - len(before)
    pools, waiting = {}, {}
    busy, providers = set(), set()
    for case, row in zip(held._cases(batch["holds"], batch["minute"]), plan["cases"]):
        issue = row["issue"]
        candidates = {}
        for owner in case["eligible"] or []:
            entry = roster.get(owner, {})
            provider = entry.get("provider")
            reason = row["excluded"].get(owner)
            if provider and provider != "human" and provider not in pools:
                pools[provider] = _pool(batch, provider, free, unknown, taken)
            if owner in row["available"] or reason in ("busy", "no_unreserved_capacity"):
                if reason == "busy" and (provider == "human" or provider in free):
                    busy.add(owner)
                if provider in free:
                    providers.add(provider)
            if not row["reviewer"]:
                candidates[owner] = _candidate(owner, entry, selected[issue]["roles"], row,
                                               taken, pools, left == 0)
        if not row["reviewer"]:
            missing = row["unknown"] or any(c["unknown"] for c in candidates.values())
            waiting[issue] = dict(human_only=case["human_only"],
                                  candidates=None if case["eligible"] is None else candidates,
                                  evidence="unknown" if missing else "known")

    trials = []
    if waiting:
        for change, variant in _changes(batch, left == 0, providers, busy):
            trials.append(_trial(change, variant, before))
    return dict(limit=batch["limit"], limit_left=left, providers=pools,
                waiting=waiting, trials=trials)
