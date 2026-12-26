"""Print fictional observations for a planning pass at minute 60."""
import json

from scheduling.refill.example import project


def sample(observed, data):
    return dict(observed=observed, complete=True, data=data)


def inputs():
    base = project(30)
    return dict(target=base["target"], queue=sample(60, base["queue"]),
                dispatcher=sample(59, base["dispatcher"]),
                assignments=sample(60, []), prs=sample(58, []))


def example():
    apple = inputs()
    queue = apple["queue"]["data"]
    queue["work-12"] = "blocked"
    queue["work-13"] = "umbrella"
    apple["assignments"]["data"] = [
        dict(id=f"attempt-{n}", issue=f"work-{n:02}", reads=[], writes=[f"parts/{n}"],
             expires=65) for n in range(12)
    ]
    apple["assignments"]["data"].append(
        dict(id="prior", issue="work-15", reads=[], writes=["parts/15"], expires=60))
    apple["prs"]["data"] = [
        dict(id="change-a", issue="work-00", reads=[], writes=["parts/14"]),
        dict(id="change-b", issue="work-01", reads=[], writes=["parts/1"]),
    ]
    return dict(projects={"demo/apple": apple, "demo/berry": inputs()})


if __name__ == "__main__":
    print(json.dumps(example(), indent=2))
