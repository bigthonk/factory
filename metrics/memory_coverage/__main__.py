"""Print a private coverage timeline or bounded incident summary for one project."""
import argparse
import json

from . import report
from .incidents import summary


class Parser(argparse.ArgumentParser):
    def error(self, message):
        self.exit(2, "Invalid arguments or coverage inputs. See --help and the input guide.\n")


def main():
    parser = Parser(description=__doc__, allow_abbrev=False)
    parser.add_argument("--project", required=True, help="authorized project alias")
    parser.add_argument("--jobs", required=True, help="launcher inventory JSONL")
    parser.add_argument("--receipts", help="record_delivery JSONL")
    parser.add_argument("--summary", action="store_true", help="print only the incident summary")
    parser.add_argument("--launches", default=argparse.SUPPRESS, help="launch JSONL (implies --summary)")
    parser.add_argument("--providers", default=argparse.SUPPRESS,
                        help="provider outcome JSONL (implies --summary)")
    parser.add_argument("--minimum", type=int, default=3)
    parser.add_argument("--failure-pct", type=int, default=50)
    parser.add_argument("--missing-pct", type=int, default=50)
    options = vars(parser.parse_args())
    compact = options.pop("summary") or "launches" in options or "providers" in options
    try:
        result = summary(**options) if compact else report(**options)
    except (ValueError, TypeError, KeyError, RecursionError, OverflowError, OSError):
        parser.error("invalid input")
    print(json.dumps(result, sort_keys=True, indent=2))


if __name__ == "__main__":
    main()
