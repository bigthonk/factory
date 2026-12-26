"""Read one synthetic snapshot on stdin and print a JSON preview."""

import json
import sys

from .planner import plan


def unique(pairs):
    result = dict(pairs)
    if len(result) != len(pairs):
        raise ValueError
    return result


def main():
    try:
        if len(sys.argv) != 1:
            raise ValueError
        report = plan(json.load(sys.stdin, object_pairs_hook=unique))
    except (ValueError, RecursionError):
        print("Invalid landing snapshot. Supply one JSON object on stdin.", file=sys.stderr)
        return 2
    print(json.dumps(report, indent=2))
    return 0 if report["status"] == "ok" else 1


if __name__ == "__main__":
    sys.exit(main())
