"""Print a local review plan or the paired synthetic replays."""
import argparse
import json
from pathlib import Path

from providers.contract import strict_json
from .audit import audit
from .held import select
from .planner import plan
from .replay import SCENARIOS, audit_fixture, compare, fixture


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    source = parser.add_mutually_exclusive_group()
    source.add_argument("--snapshot", type=Path)
    source.add_argument("--held", type=Path, nargs="?", const=True, metavar="FILE",
                        help="preview independent adjudications (default: synthetic)")
    source.add_argument("--replay", action="store_true")
    source.add_argument("--audit", type=Path, nargs="?", const=True, metavar="FILE",
                        help="compare Reserve and Unlock with later review events (default: synthetic)")
    source.add_argument("--example", choices=SCENARIOS, default="scarce")
    args = parser.parse_args()
    try:
        if args.held is not None:
            path = Path(__file__).with_name("held.json") if args.held is True else args.held
            report = select(strict_json(path.read_text(encoding="utf-8")))
        elif args.audit is not None:
            data = audit_fixture() if args.audit is True else strict_json(
                args.audit.read_text(encoding="utf-8"))
            report = audit(data)
        elif args.replay:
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
