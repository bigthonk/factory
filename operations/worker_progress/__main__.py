"""Diagnose one authorized worker snapshot from standard input."""
import argparse
import json
import sys

from dispatcher.plan import unique
from .progress import diagnose


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--minute", type=int, required=True, help="independent current minute")
    args = parser.parse_args()
    try:
        data = sys.stdin.buffer.read(65537)
        if len(data) > 65536:
            raise ValueError("oversized snapshot")
        snapshot = json.loads(data.decode("utf-8"), object_pairs_hook=unique)
        report = diagnose(snapshot, args.minute)
    except (ValueError, TypeError, OSError, RecursionError, OverflowError):
        parser.error("invalid worker snapshot or minute")
    print(json.dumps(report, sort_keys=True))


if __name__ == "__main__":
    main()
