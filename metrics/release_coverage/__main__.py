"""Compare an approved change or capability with local Git tags, builds and probes."""
import argparse
import json

from integrations.exograph.artifact_observer import decode
from integrations.exograph.artifact_observer.objects import local

from . import capability, report


class Parser(argparse.ArgumentParser):
    def error(self, message):
        self.exit(2, "Invalid arguments, scope or input. See --help.\n")


def load(path):
    source = local(path)
    if not source.is_file():
        raise ValueError
    with source.open("rb") as stream:
        raw = stream.read(1024 * 1024 + 1)
    if len(raw) > 1024 * 1024:
        raise ValueError
    return decode(raw)


def main():
    parser = Parser(description=__doc__, allow_abbrev=False)
    parser.add_argument("--repo", required=True, help="approved local repository root")
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument("--query", help="trusted acceptance and scope")
    mode.add_argument("--capability", help="trusted capability and ordered tags")
    parser.add_argument("--releases", required=True, help="array of release metadata")
    parser.add_argument("--receipt", help="one installed client check")
    parser.add_argument("--receipts", help="array of client checks for --capability")
    args = parser.parse_args()
    try:
        if args.capability is not None:
            if args.receipt is not None:
                parser.error("use --receipts")
            receipts = load(args.receipts) if args.receipts is not None else []
            if not isinstance(receipts, list):
                parser.error("expected an array")
            rows = capability.report(args.repo, load(args.capability), load(args.releases), receipts)
        else:
            if args.receipts is not None:
                parser.error("use --receipt")
            rows = report(args.repo, load(args.query), load(args.releases),
                          load(args.receipt) if args.receipt else None)
    except (OSError, ValueError, KeyError, TypeError, RuntimeError, OverflowError):
        parser.error("invalid input")
    print(json.dumps(rows, indent=2))


if __name__ == "__main__":
    main()
