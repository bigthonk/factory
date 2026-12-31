"""Fixed synthetic demand. A start occupies one worker for one minute."""
from copy import deepcopy
import json
from pathlib import Path

from .planner import plan


SCENARIOS = ("scarce", "plentiful", "quota-reset", "mixed-repository")
START, END = 10, 14


def contention_fixture():
    """A flexible case and a human-only case need the same person."""
    data = json.loads(Path(__file__).with_name("outstanding.json").read_text(encoding="utf-8"))
    first, = data["cases"]
    second = deepcopy(first)
    second.update(case="start-width", issue="orchard#width")
    second["events"][0]["id"] = second["case"]
    for event in second["events"]:
        event["issue"] = "width"
    for record in [second["inventory"], *second["receipts"], *second["events"][-1]["test_refs"]]:
        record["run_id"] = "run-width"
    data["cases"].append(second)
    first["human_only"] = False
    data["windows"]["codex"]["remaining"] = 1
    return data


def job(repo, key, ready, providers, **metadata):
    offers = []
    for provider in providers:
        route = dict(route=provider + "-plan", provider=provider,
                     model=provider + "-example", access="subscription",
                     reasons=["operator_primary"])
        offers.append(dict(schema="factory.provider-eligibility/0",
                           request=repo + "#" + key, eligible=[route], pause_reasons=[]))
    return dict(repo=repo, key=key, ready=ready, offers=offers, **metadata)


def name(item):
    return item["repo"] + "#" + item["key"]


def fixture(scenario):
    if scenario not in SCENARIOS:
        raise ValueError("unknown scenario")
    mixed = scenario == "mixed-repository"
    plentiful = scenario == "plentiful"
    builds = [job("grove", "b" + str(i), START, ["codex"]) for i in range(4)]
    reviews = [
        job("orchard" if mixed else "grove", "r" + str(i), ready,
            ["claude", "codex"] + (["gemini"] if plentiful or (mixed and i == 0) else []),
            author="claude")
        for i, ready in enumerate((6, 8, 10))
    ]
    windows = {
        "codex": dict(idle=2 if plentiful else 1, remaining=8, observed=START, reset=20),
        "claude": dict(idle=1, remaining=4, observed=START, reset=20),
    }
    if mixed or plentiful:
        windows["gemini"] = dict(idle=1, remaining=4, observed=START, reset=20)
    if scenario == "quota-reset":
        windows["codex"].update(remaining=0, reset=11)
    return dict(minute=START, policy=dict(cap=5, review_slots=1, recovery_slots=1),
                pressure=dict(observed=START, host_percent=30, ci_wait=0,
                              pending_reviews=len(reviews), running=[], reserved=[], claims=[]),
                windows=windows, builds=builds, reviews=reviews)


def simulate(scenario, reserve, *, verified=None):
    data = fixture(scenario)
    # The fixture supplies a separate verified outcome for each completed review.
    if verified is None:
        repo = "orchard" if scenario == "mixed-repository" else "grove"
        verified = {repo + "#" + key for key in ("r0", "r1", "r2")}
    accepted = set()
    idle = oldest = built = 0
    for minute in range(START, END):
        data["minute"] = minute
        data["pressure"].update(observed=minute, pending_reviews=len(data["reviews"]))
        windows = data["windows"]
        if scenario == "quota-reset" and minute == 12:
            windows["codex"].update(remaining=2, observed=12, reset=20)
        for item in data["reviews"]:
            oldest = max(oldest, minute - item["ready"])
        result = plan(data, reserve=reserve)
        starts = {row["job"]: row["provider"] for row in result["builds"] + result["reviews"]
                  if row["route"]}
        idle += sum(w["idle"] for w in windows.values()) - len(starts)
        for provider in starts.values():
            windows[provider]["remaining"] -= 1
            windows[provider]["observed"] = minute + 1
        built += len(starts) - len(result["coverage"])
        accepted.update(verified.intersection(result["coverage"]))
        for group in ("reviews", "builds"):
            data[group] = [item for item in data[group] if name(item) not in starts]
    for item in data["reviews"]:
        oldest = max(oldest, END - item["ready"])
    return dict(accepted=len(accepted), oldest_wait=oldest, idle_minutes=idle, builds=built)


def compare():
    return {scenario: {"builder_first": simulate(scenario, False),
                       "reserve": simulate(scenario, True)}
            for scenario in SCENARIOS}


def audit_fixture():
    """Two projects compete for a reviewer who refuses, then returns."""
    from scheduling.unlock.review_replay import handoff

    first, second = "demo/grove#1", "demo/orchard#1"
    issues = (first, second)
    tasks = [dict(issue=i, priority=1, requires=[], reads=[], writes=[i], estimate=1)
             for i in issues]
    snapshot = fixture("scarce")
    del snapshot["builds"], snapshot["reviews"]
    snapshot["pressure"]["pending_reviews"] = 0
    snapshot["windows"]["codex"]["idle"] = 2
    snapshot.update(
        waiting=[],
        dispatcher=dict(tasks=tasks, capacity=2, budget_remaining=2, claims=[], completed=[]),
        evidence=dict(observed=START, queue={i: "approved" for i in issues}, prs=[],
                      builds={i: handoff("build", i, "codex") for i in issues},
                      reviews={i: handoff("review", i, "claude") for i in issues}),
    )
    observations = {
        first: dict(ready=11, events=[
            dict(minute=11, kind="refused", provider="claude", reason="quota"),
            dict(minute=13, kind="started", provider="claude"),
            dict(minute=14, kind="completed", provider="claude"),
        ]),
        second: dict(ready=11, events=[]),
    }
    return dict(snapshot=snapshot, through=15, max_wait=1, observations=observations,
                idle=dict(claude=[1, 0, 1, 0, 1]))
