"""Compare two ordered tags from an approved local capability query."""
import json

from metrics.release_coverage.__main__ import Parser, load

from . import compare


def main():
    parser = Parser(description=__doc__, allow_abbrev=False)
    parser.add_argument("--repo", required=True, help="approved standalone local repository")
    parser.add_argument("--capability", required=True, help="capability with baseline and candidate tags")
    parser.add_argument("--releases", required=True, help="array of release exports for the pair")
    parser.add_argument("--receipts", help="array of installed checks for the pair")
    parser.add_argument("--reports", nargs=2, metavar=("BEFORE", "AFTER"),
                        help="also verify two saved single-tag capability outputs")
    args = parser.parse_args()
    try:
        result = compare(args.repo, load(args.capability), load(args.releases),
                         load(args.receipts) if args.receipts is not None else [],
                         reports=[load(path) for path in args.reports or []])
    except (OSError, ValueError, KeyError, TypeError, RuntimeError, OverflowError):
        parser.error("invalid input")
    print(json.dumps(result, indent=2))


if __name__ == "__main__":
    main()
