"""Observe one accepted artifact into a new private outcomes input."""
import argparse
import json
from pathlib import Path

from integrations.exograph.audit_export import private_file

from . import decode, observe
from .objects import local


class Parser(argparse.ArgumentParser):
    def error(self, message):
        self.exit(2, "Invalid arguments, authorization, snapshot or file. See --help.\n")


def load(path, limit):
    path = local(path)
    if not path.is_file():
        raise ValueError
    with path.open("rb") as stream:
        raw = stream.read(limit + 1)
    if len(raw) > limit:
        raise ValueError
    return decode(raw)


def main():
    parser = Parser(description=__doc__, allow_abbrev=False)
    parser.add_argument("--repo", required=True, help="approved standalone repository root")
    parser.add_argument("--rule", required=True, help="trusted local approval and comparison")
    parser.add_argument("--input", required=True, help="frozen outcomes snapshot")
    parser.add_argument("--output", required=True, help="new private outcomes snapshot")
    args = parser.parse_args()
    try:
        data, rule = load(args.input, 1024 * 1024), load(args.rule, 8192)
        snapshot, status = observe(args.repo, data, rule)
        output = Path(args.output)
        local(output.parent)
        with open(output, "x", encoding="ascii", opener=private_file) as out:
            json.dump(snapshot, out, allow_nan=False)
        print(json.dumps({"status": status}))
    # RuntimeError includes RecursionError from deeply nested JSON.
    except (ValueError, KeyError, TypeError, OSError, OverflowError, RuntimeError):
        parser.error("invalid observation")


if __name__ == "__main__":
    main()
