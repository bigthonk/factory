"""Print the two-project synthetic input for minute 60."""
import json


def project(size, target=30):
    tasks = [
        dict(issue=f"work-{n:02}", priority=1, requires=[], reads=["guide"],
             writes=[f"parts/{n}"], estimate=1)
        for n in range(size)
    ]
    return dict(target=target, observed=dict(queue=60, dispatcher=60),
                queue={task["issue"]: "approved" for task in tasks},
                dispatcher=dict(capacity=2, budget_remaining=None, completed=[],
                                claims=[], tasks=tasks))


def example():
    apple = project(35)
    queue = apple["queue"]
    for number in range(12, 32):
        queue[f"work-{number:02}"] = (
            "umbrella", "decision_only", "approval_required", "ambiguous"
        )[number % 4]
    snapshot = apple["dispatcher"]
    snapshot["tasks"][32]["requires"] = ["work-12"]
    snapshot["claims"].append(dict(issue="work-33", reads=[], writes=["shared"]))
    snapshot["tasks"][34]["writes"] = ["shared/file"]

    projects = {"demo/apple": apple, "demo/berry": project(30)}
    events = [
        dict(id=f"start-{n}", issue=f"prior-{n // 2}", minute=5 + n * 5,
             kind="started", project=name, worker="shared")
        for n, name in enumerate(list(projects) * 4)
    ]
    return dict(projects=projects, history=dict(start=1, observed=60, events=events))


if __name__ == "__main__":
    print(json.dumps(example(), indent=2))
