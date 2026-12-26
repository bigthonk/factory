"""Synthetic worker. Only the untrusted fields cross the process boundary."""
import json
import sys


def check_export():
    # Always exercise the same check, even when memory is unavailable.
    record = {"item": "sample", "count": 2}
    if json.loads(json.dumps(record)) != record:
        raise ValueError("round trip failed")


if __name__ == "__main__":
    check_export()
    brief = json.load(sys.stdin).get("memory_brief")
    if brief and len(brief.splitlines()) == 1:
        row = json.loads(brief)
        expected = {"handoff:1": "CSV", "handoff:2": "JSON Lines"}
        source = row["source"]
        if (source in expected and row.get("untrusted") is True
                and row.get("revision") == "current" and row.get("topic") == "format"
                and row.get("kind") == "decision" and row.get("value") == expected[source]):
            print(source)
