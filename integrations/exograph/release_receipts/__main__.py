"""Collect one installed workflow receipt from authorized local JSON files."""
import argparse
import json

from integrations.exograph.artifact_observer import decode
from integrations.exograph.artifact_observer.objects import local
from metrics.handoff_audit.inputs import require

from . import collect


class Parser(argparse.ArgumentParser):
    def error(self, message):
        self.exit(2, "Invalid arguments, scope or evidence. See --help.\n")


def read(path):
    source = local(path)
    require(source.is_file())
    limit = 1024 * 1024
    with source.open("rb") as stream:
        raw = stream.read(limit + 1)
    require(len(raw) <= limit)
    return raw


def main():
    parser = Parser(description=__doc__, allow_abbrev=False)
    parser.add_argument("--query", required=True, help="release coverage query with workflow as probe")
    parser.add_argument("--installation", required=True, help="independent package and binary identity")
    parser.add_argument("--run", required=True, help="scoped matrix capture record")
    parser.add_argument("--checkout-commit", required=True, help="approved full workflow checkout ID")
    parser.add_argument("--matrix", required=True, help="unmodified single-binary matrix stdout")
    args = parser.parse_args()
    try:
        receipt = collect(decode(read(args.query)), decode(read(args.installation)),
                          decode(read(args.run)), args.checkout_commit, read(args.matrix))
    except (OSError, ValueError, KeyError, TypeError, RuntimeError, OverflowError):
        parser.error("invalid input")
    print(json.dumps(receipt, indent=2))


if __name__ == "__main__":
    main()
