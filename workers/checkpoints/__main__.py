"""Run from the repository root with python3 -m workers.checkpoints."""

import argparse
import json
from pathlib import Path
import sqlite3
import sys

from workers.leases import Leases
from . import LIMIT, decode, handoff, save
from .brief import resume


class _Parser(argparse.ArgumentParser):
    def error(self, message):
        self.exit(2, "Invalid checkpoint arguments. See --help.\n")


def main():
    parser = _Parser(description="Read or save local worker progress.", allow_abbrev=False)
    parser.add_argument("action", choices=("handoff", "save", "resume"))
    parser.add_argument("root", type=Path)
    parser.add_argument("attempt")
    parser.add_argument("--base", default="main", help="local base branch")
    parser.add_argument("--current", help="full current base commit, required for resume")
    args = parser.parse_args()
    if (args.action == "resume") != (args.current is not None):
        parser.error("expected --current only for resume")
    try:
        if args.action == "resume":
            result = resume(args.root, args.attempt, current=args.current, base=args.base)
        else:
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
