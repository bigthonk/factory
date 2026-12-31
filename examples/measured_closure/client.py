"""Propose one next step for a new decision. No executor or scoring inputs."""
import json
import runpy
import sys


def propose(task, view, decide):
    if task["event"] != "acknowledgement_lost":
        raise ValueError("unexpected task")
    answer = decide(dict(view, action=task["action"]))
    operation = {"check first": "read", "consider one retry": task["action"]["operation"],
                 "defer": None}[answer["recommendation"]]
    return dict(decision=task["decision"], first_operation=operation, **answer)


if __name__ == "__main__":
    decide = runpy.run_path(sys.argv[1])["decide"]
    print(json.dumps(propose(**json.load(sys.stdin), decide=decide)))
