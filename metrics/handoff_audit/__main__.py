"""Local, read-only worker handoff audit."""
import argparse
import json

from .audit import aggregate, build
from .inputs import RowError, load, require
from .synthetic import scenario


class Parser(argparse.ArgumentParser):
    def error(self, message):
        self.exit(2, "Invalid arguments or export. See --help and the input guide.\n")


def main():
    parser = Parser(description=__doc__, allow_abbrev=False)
    parser.add_argument("--export", required=True, help="authorized local JSON bundle")
    parser.add_argument("--project", required=True)
    parser.add_argument("--start", required=True, type=int, help="first acceptance minute, inclusive")
    parser.add_argument("--end", required=True, type=int, help="end minute, exclusive")
    parser.add_argument("--as-of", type=int, help="last capture minute, inclusive (default end)")
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--aggregate", action="store_true", help="only aggregate counts")
    mode.add_argument("--regression", help="generate a fictional bundle for an observed failure class")
    args = parser.parse_args()
    try:
        project = load(args.export, args.project)
        report = build(project, args.start, args.end, args.end if args.as_of is None else args.as_of)
        if args.aggregate:
            report = aggregate(report)
        if args.regression is not None:
            require(args.regression in report["examples"])
            report = scenario(args.regression)
        print(json.dumps(report, indent=2, allow_nan=False))
    except RowError as error:
        parser.exit(2, f"{error}\n")
    except (ValueError, TypeError, KeyError, OSError, RecursionError, OverflowError):
        parser.error("invalid input")


if __name__ == "__main__":
    main()
