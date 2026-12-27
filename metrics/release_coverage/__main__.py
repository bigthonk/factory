"""Compare one approved change with local Git tags, release exports and a probe."""
import argparse
import json

from integrations.exograph.artifact_observer import decode
from integrations.exograph.artifact_observer.objects import local

from . import report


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
    parser.add_argument("--query", required=True, help="trusted acceptance and scope")
    parser.add_argument("--releases", required=True, help="array of release metadata")
    parser.add_argument("--receipt", help="one installed client check")
    args = parser.parse_args()
    try:
        rows = report(args.repo, load(args.query), load(args.releases),
                      load(args.receipt) if args.receipt else None)
    except (OSError, ValueError, KeyError, TypeError, RuntimeError, OverflowError):
        parser.error("invalid input")
    print(json.dumps(rows, indent=2))


if __name__ == "__main__":
    main()
