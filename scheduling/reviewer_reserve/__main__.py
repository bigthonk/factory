"""Print a local review plan or the paired synthetic replays."""
import argparse
import json
from pathlib import Path

from providers.contract import strict_json
from .planner import plan
from .replay import SCENARIOS, compare, fixture


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    source = parser.add_mutually_exclusive_group()
    source.add_argument("--snapshot", type=Path)
    source.add_argument("--replay", action="store_true")
    source.add_argument("--example", choices=SCENARIOS, default="scarce")
    args = parser.parse_args()
    try:
        if args.replay:
            report = compare()
        elif args.snapshot:
            report = plan(strict_json(args.snapshot.read_text(encoding="utf-8")))
        else:
            report = plan(fixture(args.example))
    except (OSError, ValueError) as error:
        parser.error(str(error))
    print(json.dumps(report, indent=2))


if __name__ == "__main__":
    main()
