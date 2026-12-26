"""Explain the next build for each idle slot in a single read-only pass."""
from dispatcher import plan as dispatch
from scheduling.pressure import gate
from scheduling.quota import planner as quota

from .snapshot import Snapshot


ACTIONS = {
    "empty_queue": "Queue an approved issue",
    "unavailable": "Restore the worker",
    "spend_denied": "Check included-use authorization for this provider",
    "refresh": "Refresh the observation",
    "reviewers_busy": "Free one reviewer",
    "review_pressure": "Drain the review queue",
    "global_cap": "Wait for a build slot",
    "ci_pressure": "Drain the CI queue",
    "host_pressure": "Wait for host load to fall",
    "quota": "Check included capacity and protected reserves",
    "approval_hold": "Resolve the approval hold",
    "incompatible_provider": "Supply work for this provider",
    "already_claimed": "Wait for the claim to clear",
    "active_pr": "Resolve the open PR",
    "cycle": "Break the prerequisite cycle",
    "missing_prerequisite": "Reconcile the missing prerequisite",
    "waiting_on_prerequisite": "Finish the prerequisite",
    "conflicts_with_claim": "Wait for the owned path to clear",
    "conflicts_with_assignment": "Wait for the overlapping build",
    "held_for_waiting_task": "Clear the waiting issue's conflict",
    "planned_elsewhere": "Queue another independent issue",
}


def block(code, *issues, detail=""):
    return dispatch.reason(code, detail or ACTIONS[code], *issues)


class Capacity:
    """Keep holds private to one pass. A rejected offer must consume nothing."""
    def __init__(self, snapshot):
        self.snapshot = snapshot
        self.gate = gate.Gate(snapshot.policy)
        self.reviewers = snapshot.reviewers
        # Shares are already reflected in the authorized snapshot. The
        # maximum new starts in this plan is the number of idle slots.
        shares = {key.split("#")[0]: len(snapshot.slots) for key in snapshot.queue}
        shares["probe"] = 1
        self.quota = quota.Planner(snapshot.pools, snapshot.permitted, shares)

    def check(self, issue, provider, commit=False):
        s = self.snapshot
        if not self.reviewers:
            return block("reviewers_busy")
        repo = issue.split("#")[0]
        work = gate.Work(repo, issue, provider, "build")
        decision = self.gate.poll(s.now, s.sample, (work,)).decisions[0]
        if not decision.admitted:
            return block(decision.reason)
        request = s.queue.get(issue, {"turns": 1, "priority": 0})
        offer = quota.Offer(provider, "turns", request["turns"])
        task = quota.Task(issue, repo, request["priority"], (offer,))
        result = self.quota.poll(s.now, [task], s.signals)[0]
        if not result.proposal or not commit:
            self.gate.cancel(work)
            if not result.proposal:
                return block("quota", detail=result.reason)
            self.quota.settle(issue, cancelled=True)
        else:
            self.reviewers -= 1
        return None


def slot_block(s, slot, capacity):
    if s.refresh:
        return block("refresh", detail=", ".join(s.refresh))
    if not slot["online"]:
        return block("unavailable")
    provider = slot["provider"]
    if provider not in s.permitted:
        return block("spend_denied")
    source = "quota." + s.permitted[provider]
    if source in s.unknowns:
        return block("refresh", detail=source)
    # No issue ID can equal "probe". Even with no queue, distinguish
    # serviceable slots from ones that couldn't admit a single turn.
    return capacity.check("probe", provider)


def forecast(s, ready, eligible, uncertain):
    count = None if uncertain else len(ready)
    stats = dict(ready=count, eligible_slots=None if uncertain else eligible,
                 ready_per_slot=None if uncertain or not eligible else round(count / eligible, 2),
                 history=s.history, starvation_minutes=None)
    if uncertain:
        status = "unknown capacity"
    elif not eligible:
        status = "no eligible slots"
    elif not count:
        status = "starved"
        stats["starvation_minutes"] = 0
    elif "history" in s.unknowns:
        status = "unknown history"
    elif s.history["completions"] < 3:
        status = "thin history"
    else:
        status = "observed rate"
        stats["starvation_minutes"] = round(count * s.history["minutes"] /
                                            s.history["completions"], 2)
    return dict(stats, basis=status)


def measure(s, capacity):
    slots = {}
    uncertain = bool(s.refresh)
    for name, slot in sorted(s.slots.items()):
        provider = slot["provider"]
        stop = slot_block(s, slot, capacity)
        if stop and stop["code"] == "refresh":
            uncertain = True
        slots[name] = dict(provider=provider, online=slot["online"],
                           permitted=provider in s.permitted, stop=stop, ready=[],
                           next=None, blocked=[])

    # Measure alternatives before new starts, honoring existing ownership
    # and waiting reservations without counting a shared issue twice.
    remaining = {name for name, row in slots.items() if not row["stop"]}
    ready, waiting = set(), []
    for row in s.order:
        key = row["issue"]
        task = s.queue[key]
        if not task["approved"] or any(r["code"] != "conflicts_with_claim" for r in row["reasons"]):
            continue
        fits = [slot for slot in slots.values() if not slot["stop"]
                and slot["provider"] in task["providers"]
                and not capacity.check(key, slot["provider"])]
        for other in waiting:
            overlap = dispatch.collision(s.tasks[key], s.tasks[other])
            if overlap:
                row["reasons"].append(block("held_for_waiting_task", other, detail=overlap))
        if row["reasons"]:
            if fits and row["waited"] >= dispatch.PATIENCE:
                waiting.append(key)
            continue
        for slot in fits:
            slot["ready"].append(key)
            ready.add(key)
    return slots, remaining, forecast(s, ready, len(remaining), uncertain)


def place(s, capacity, slots, remaining):
    holders = []
    for row in s.order:
        key = row["issue"]
        task = s.queue[key]
        reasons = row["reasons"]
        if not task["approved"]:
            reasons.append(block("approval_hold", key))
        can_hold = not reasons
        if can_hold:
            for other, code in holders:
                overlap = dispatch.collision(s.tasks[key], s.tasks[other])
                if overlap:
                    reasons.append(block(code, other, detail=overlap))

        # Prefer the least flexible idle slot on ties, then its stable ID.
        failed = {}
        fits = False
        for name in sorted(remaining, key=lambda n: (len(slots[n]["ready"]), n)):
            provider = slots[name]["provider"]
            if provider not in task["providers"]:
                failed[name] = [block("incompatible_provider")] + reasons
            else:
                refusal = capacity.check(key, provider, commit=not reasons)
                fits |= refusal is None
                if reasons or refusal:
                    failed[name] = reasons + ([refusal] if refusal else [])
                    continue
                slots[name]["next"] = key
                remaining.remove(name)
                holders.append((key, "conflicts_with_assignment"))
                break
        else:
            if can_hold and fits and row["waited"] >= dispatch.PATIENCE:
                holders.append((key, "held_for_waiting_task"))
            for name, failures in failed.items():
                slots[name]["blocked"].append(dict(issue=key, reasons=failures))


def preview(data):
    s = Snapshot(data)
    capacity = Capacity(s)
    slots, remaining, stats = measure(s, capacity)
    place(s, capacity, slots, remaining)
    for slot in slots.values():
        stop = slot.pop("stop")
        if slot["next"]:
            slot.update(reason="ready", action="Preview " + slot["next"])
            continue
        if not stop and slot["blocked"]:
            nearest = min(slot["blocked"], key=lambda item: (
                len(item["reasons"]), item["reasons"][0]["code"] == "incompatible_provider"))
            stop = nearest["reasons"][0]
            slot["candidate"] = nearest["issue"]
        if not stop:
            stop = block("planned_elsewhere" if s.queue else "empty_queue")
        code = stop["code"]
        detail = stop["issues"] or [slot.get("candidate", "")]
        action = (ACTIONS[code] + " " + ", ".join(detail)).strip()
        if code in ("quota", "refresh"):
            action += " (" + stop["message"] + ")"
        slot.update(reason=code, action=action)
    return dict(version=1, dry_run=True, minute=s.now, ages=s.ages, unknowns=s.unknowns,
                forecast=stats, slots=slots, ranking=s.order)
