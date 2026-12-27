"""Two synthetic passes over the same queue and workspace."""
import json

from integrations.queue_export.example import sample
from scheduling.pressure.gate import Work
from scheduling.quota.planner import Offer
from scheduling.refill.example import project
from scheduling.refill.intake import Snapshot, refill
from scheduling.resume_gate.gate import Claim, Reading

from .report import report


def example(minute=60):
    projects = {}
    for repo, size in (("demo/apple", 1), ("demo/berry", 4)):
        base = project(size)
        dispatcher = base["dispatcher"]
        dispatcher["capacity"] = 4
        for n, task in enumerate(dispatcher["tasks"], 1):
            task["issue"] = str(n)
        queue = {task["issue"]: "approved" for task in dispatcher["tasks"]}
        projects[repo] = dict(target=4, queue=sample(minute, queue),
                              dispatcher=sample(minute, dispatcher),
                              assignments=sample(minute, []), prs=sample(minute, []))
    projects["demo/apple"]["assignments"]["data"].append(
        dict(id="workspace", issue="1", reads=[], writes=["parts/0"], expires=70))

    def candidate(repo, issue, attempt, provider="codex", authorized=True):
        work = Work(repo, issue, provider, "build")
        window = "first" if minute == 60 else "next"
        return Claim(work, attempt, "pool", window, Offer(provider, "turns", 1),
                     active=True, authorized=authorized)

    resumes = (candidate("demo/apple", "1", "workspace"),)
    backlog = (candidate("demo/berry", "1", "new"),
               candidate("demo/berry", "2", "disabled", authorized=False),
               candidate("demo/berry", "3", "other", "gemini"),
               candidate("demo/berry", "4", "unobserved", "claude"))
    snapshot = Snapshot(dict(projects=projects), minute, resumes, backlog, 4, 0)
    limited = resumes[0].scope
    free = backlog[2].scope
    state = "quota_exhausted" if minute == 60 else "available"
    readings = {limited: Reading(limited, minute, state, True),
                free: Reading(free, minute, "available", True)}
    return snapshot, refill(snapshot, minute, readings.get)


if __name__ == "__main__":
    print(json.dumps([report(*example(t), t) for t in (60, 61)], indent=2))
