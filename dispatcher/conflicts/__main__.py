"""Print compatible path batches from one authorized queue export (JSON)."""
import argparse
import json
import sys
from pathlib import Path

from dispatcher.plan import unique

from .preflight import preflight


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("export", help="queue file, or - for standard input")
    args = parser.parse_args()
    try:
        raw = sys.stdin.read() if args.export == "-" else Path(args.export).read_text(encoding="utf-8")
        result = preflight(json.loads(raw, object_pairs_hook=unique))
    except (OSError, ValueError, RecursionError) as error:
        parser.error(str(error))
    print(json.dumps(result, indent=2))


if __name__ == "__main__":
    main()
