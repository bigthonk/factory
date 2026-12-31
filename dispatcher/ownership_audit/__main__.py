"""Audit proposed ownership using a local JSON export."""
import argparse
import json
import sys
from pathlib import Path

from dispatcher.plan import unique

from .audit import audit


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("export", help="JSON file, or - for standard input")
    args = parser.parse_args()
    try:
        raw = sys.stdin.read() if args.export == "-" else Path(args.export).read_text(encoding="utf-8")
        report = audit(json.loads(raw, object_pairs_hook=unique))
    except (OSError, ValueError, RecursionError):
        parser.error("cannot read or validate ownership export")
    print(json.dumps(report, indent=2))


if __name__ == "__main__":
    main()
