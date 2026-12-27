"""Replay private outcome snapshots without printing identifiers or artifact values."""
import argparse
import json

from metrics.memory.report import unique_fields
from . import replay


class Parser(argparse.ArgumentParser):
    def error(self, message):
        self.exit(2, "Invalid arguments or retention evidence. See --help.\n")


def reject_constant(value):
    raise ValueError("invalid JSON number")


def main():
    parser = Parser(description=__doc__, allow_abbrev=False)
    parser.add_argument("--project", required=True)
    parser.add_argument("--repository", required=True)
    parser.add_argument("--vault", required=True)
    parser.add_argument("--input", required=True, help="private window JSON")
    args = parser.parse_args()
    try:
        with open(args.input, encoding="utf-8") as stream:
            data = json.load(stream, object_pairs_hook=unique_fields, parse_constant=reject_constant)
        print(json.dumps(replay(data, project=args.project, repository=args.repository,
                                vault=args.vault), allow_nan=False))
    except (ValueError, KeyError, TypeError, OSError, RecursionError, OverflowError):
        parser.error("invalid input")


if __name__ == "__main__":
    main()
