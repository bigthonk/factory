"""Run from the repository root with python3 -m workers.checkpoints."""

import argparse
import json
from pathlib import Path
import sqlite3
import sys

from workers.leases import Leases
from . import LIMIT, decode, handoff, save


def main():
    parser = argparse.ArgumentParser(description="Read or save local worker progress.")
    parser.add_argument("action", choices=("handoff", "save"))
    parser.add_argument("root", type=Path)
    parser.add_argument("attempt")
    parser.add_argument("--base", default="main", help="local base branch")
    args = parser.parse_args()
    try:
        if not (args.root / "leases.sqlite").is_file():
            raise ValueError("missing lease database")
        leases = Leases(args.root)
        if args.action == "handoff":
            result = handoff(leases, args.attempt, base=args.base)
        else:
            request = decode(sys.stdin.buffer.read(LIMIT + 1))
            if type(request) is not dict or set(request) != {"version", "tree", "progress"}:
                raise ValueError("invalid request")
            result = dict(version=save(leases, args.attempt, base=args.base, **request))
    except (OSError, ValueError, sqlite3.Error, RecursionError):
        print("Checkpoint unavailable or request rejected.", file=sys.stderr)
        return 1
    print(json.dumps(result, sort_keys=True))
    return 0


if __name__ == "__main__":
    sys.exit(main())
