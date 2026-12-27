"""Build two fictional restart reports from the single-restart example."""
import argparse
from copy import deepcopy
import json
from pathlib import Path

from .reconcile import reconcile


HERE = Path(__file__).parent
WIDGETS = "example/widgets"
PARTS = "example/parts"


def replay():
    snapshot = json.loads((HERE / "claims.json").read_text())
    evidence = json.loads((HERE / "evidence.json").read_text())
    widgets = evidence["projects"][WIDGETS]
    east = widgets["shards"]["east"]["data"]
    west = widgets["shards"]["west"]["data"]
    issues = widgets["github"]["data"]["issues"]
    late = issues.pop("8")
    issues["8"] = deepcopy(issues["10"])
    del east[0]["pull"]
    east[0]["worker"] = west[0]["worker"] = None
    evidence["projects"][PARTS]["shards"]["west"]["data"][0]["worker"] = None
    first = reconcile(snapshot, evidence, 66)

    evidence["previous"] = snapshot["heartbeat"] = dict(snapshot["heartbeat"],
                                                       generation=2, observed=67)
    evidence["generation"] = 3
    for project in evidence["projects"].values():
        for shard in project["shards"].values():
            shard.update(generation=3, observed=70)
        project["github"]["observed"] = 71
    issues["8"] = late
    east[0]["pull"] = 20
    east[1]["expires"] = 73
    west[0]["worker"] = "exited"
    second = reconcile(snapshot, evidence, 71)
    quota = dict(producer="stream-a", generation=3, minute=71,
                 projects={WIDGETS: ["11"], PARTS: []})
    return dict(first=first, second=second, quota=quota)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("sample", choices=["first", "second", "quota"])
    print(json.dumps(replay()[parser.parse_args().sample], sort_keys=True, indent=2))
