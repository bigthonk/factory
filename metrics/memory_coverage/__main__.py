"""Print a private hourly memory coverage timeline for one project."""
import argparse
import json

from . import report


class Parser(argparse.ArgumentParser):
    def error(self, message):
        self.exit(2, "Invalid arguments or coverage inputs. See --help and the input guide.\n")


def main():
    parser = Parser(description=__doc__, allow_abbrev=False)
    parser.add_argument("--project", required=True, help="authorized project alias")
    parser.add_argument("--jobs", required=True, help="launcher inventory JSONL")
    parser.add_argument("--receipts", help="record_delivery JSONL")
    parser.add_argument("--minimum", type=int, default=3)
    parser.add_argument("--failure-pct", type=int, default=50)
    parser.add_argument("--missing-pct", type=int, default=50)
    args = parser.parse_args()
    try:
        result = report(**vars(args))
    except (ValueError, TypeError, KeyError, RecursionError, OverflowError, OSError):
        parser.error("invalid input")
    print(json.dumps(result, sort_keys=True, indent=2))


if __name__ == "__main__":
    main()
