"""Synthetic private inputs for the observation gap replay."""
import argparse
from copy import deepcopy
import json

from operations.dispatch_observer.roster import refresh
from operations.dispatch_observer.roster_example import example


def fixture():
    sample = example()
    previous = dict(producer="stream-a", generation=1, observed=60)
    pulse = dict(previous, status="active", reconciled=True)
    empty = dict(version=1, heartbeat=None, projects={})
    snapshot, _ = refresh(sample["queue"], pulse, empty, 60, sample["source"])
    bindings = dict(previous=previous, projects={
        "example/widgets": {
            "a": dict(issue="8", generation=1, revision="head-a", pull=20),
            "b": dict(issue="9", generation=1, revision="head-b"),
            "c": dict(issue="10", generation=1, revision="head-c"),
        },
        "example/parts": {"c": dict(issue="10", generation=1, revision="head-c", pull=20)},
    })

    def project(issues, pulls, rows):
        shards = {name: dict(producer="stream-a", generation=2, observed=120,
                             complete=True, data=[]) for name in ("east", "west")}
        shards["east"]["data"] = rows
        github = dict(observed=121, complete=True, data=dict(issues=issues, pulls=pulls))
        return dict(shards=shards, github=github)

    opened = dict(status="open", github_state="open", reopens=0, attempts=0,
                  associations=[], unidentified_links=0, unidentified_commits=[], landed_at=None)
    at = "1970-01-01T01:30:00Z"
    landed = dict(opened, status="landed", github_state="closed", attempts=1, landed_at=at,
                  associations=[dict(pull=20, strength="confirmed")])
    reopened = dict(deepcopy(landed), status="reopened", github_state="open",
                    reopens=1, landed_at=None)
    pull = dict(state="merged", landing=dict(state="landed", at=at),
                checks=dict(revision="head-a"))
    running = dict(issue="9", attempt_id="b", generation=1, revision="head-b",
                   state="active", expires=125, worker="running")
    replacement = dict(running, issue="10", attempt_id="d", generation=2, revision="head-d")
    # Only b and d remain outstanding after the producer verified the other
    # workers exited, their leases ended and no pending resumes remained.
    current = dict(generation=2, projects={
        "example/widgets": project({"8": landed, "9": opened, "10": opened.copy()},
                                   {"20": pull}, [running, running.copy(), replacement]),
        "example/parts": project({"10": reopened},
                                 {"20": dict(deepcopy(pull), checks=dict(revision="head-c"))}, []),
    })
    return dict(snapshot=snapshot, bindings=bindings, current=current)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("sample", choices=["snapshot", "bindings", "current"])
    print(json.dumps(fixture()[parser.parse_args().sample], indent=2, sort_keys=True))
