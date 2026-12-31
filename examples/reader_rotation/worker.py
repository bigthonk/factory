"""Synthetic worker. Only untrusted brief text crosses the process boundary."""
import json
import re
import sys

ALLOWED_VALUES = ("CSV", "JSON Lines", "Parquet")
CITATION = re.compile(r"handoff:[1-9][0-9]{0,15}")


def check_export():
    # Always verify the synthetic task independently of optional memory.
    record = {"item": "sample", "count": 2}
    if json.loads(json.dumps(record)) != record:
        raise ValueError("round trip failed")


if __name__ == "__main__":
    check_export()
    brief = json.load(sys.stdin).get("memory_brief")
    if isinstance(brief, str) and len(brief.splitlines()) == 1:
        row = json.loads(brief)
        source = row.get("source")
        value = row.get("value")
        if (isinstance(source, str) and CITATION.fullmatch(source)
                and row.get("untrusted") is True
                and row.get("revision") == "current"
                and row.get("topic") == "format"
                and row.get("kind") == "decision"
                and value in ALLOWED_VALUES):
            print(json.dumps({"citation": source, "decision": value}))
