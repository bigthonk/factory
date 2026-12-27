"""Synthetic pre-restart inventories paired with the existing restart example."""
import argparse
import json
from pathlib import Path

from integrations.queue_export.example import inputs
from integrations.queue_export.export import export


def example(minute=60):
    bundle, source = {}, {}
    for repo, owners in (("example/widgets", [("8", "a"), ("9", "b"), ("10", "c")]),
                         ("example/parts", [("10", "c")])):
        project = inputs()
        for key in ("dispatcher", "assignments", "queue", "prs"):
            project[key]["observed"] = minute
        project["assignments"]["data"] = [
            dict(issue=i, id=a, expires=minute + 5, reads=[], writes=["part"])
            for i, a in owners]
        bundle[repo] = project
        shards = {name: dict(producer="stream-a", generation=1, observed=minute,
                             complete=True, data=[]) for name in ("east", "west")}
        for issue, attempt in owners:
            shard = shards["west" if issue == "10" else "east"]
            shard["data"].append(dict(issue=issue, attempt_id=attempt))
        source[repo] = dict(expected=["east", "west"], shards=shards)

    path = Path(__file__).parent.parent / "restart_reconciliation" / "evidence.json"
    restart = json.loads(path.read_text())
    del restart["previous"]
    for project in restart["projects"].values():
        del project["expected"], project["attempts"]
    return dict(queue=export(dict(projects=bundle), minute)[0],
                source=dict(projects=source), restart=restart)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("sample", choices=["queue", "source", "restart"])
    print(json.dumps(example()[parser.parse_args().sample], indent=2, sort_keys=True))
