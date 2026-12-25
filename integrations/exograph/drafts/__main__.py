"""Print the draft for one synthetic worker result."""
import argparse
import json
from pathlib import Path

from . import Anchor, Attempt, Decision, Reproduction, draft

FIXTURES = Path(__file__).with_name("fixtures")
CASES = ("decision", "failure", "unsupported", "noop")


def records():
    data = json.loads((FIXTURES / "records.json").read_text(encoding="utf-8"))
    return [
        *(Decision(**{**row, "rejected": tuple(row["rejected"])}) for row in data["decisions"]),
        *(Reproduction(**row) for row in data["reproductions"]),
        *(Anchor(**row) for row in data["anchors"]),
    ]


def load(case):
    """Return the arguments to draft() for one fixture."""
    data = json.loads((FIXTURES / "results" / f"{case}.json").read_text(encoding="utf-8"))
    events = (FIXTURES / "events.jsonl").read_bytes().splitlines()
    return data["result"], Attempt(**data["attempt"]), events, records()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("case", choices=CASES)
    print(draft(*load(parser.parse_args().case)).to_json(), end="")


if __name__ == "__main__":
    main()
