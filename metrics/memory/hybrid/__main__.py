"""Compare bounded briefing selectors on one frozen snapshot, offline."""
import argparse
import json
import sys

from metrics.memory.hybrid import HOLDOUT, audit
from metrics.memory.hybrid.rules import DEFAULT_BYTES, DEFAULT_ITEMS
from metrics.memory.report import FIXTURES, InputError


class _Parser(argparse.ArgumentParser):
    def error(self, message):
        # argparse's default diagnostics can echo private arguments.
        super().error("invalid arguments, see --help")


def main(argv=None):
    parser = _Parser(description=__doc__, allow_abbrev=False)
    parser.add_argument("--fixture", choices=("existing", "holdout"))
    parser.add_argument("--snapshot")
    parser.add_argument("--labels")
    parser.add_argument("--authorized", action="store_true", help="confirm access to both files")
    parser.add_argument("--bytes", type=int, default=DEFAULT_BYTES, help="bytes per task")
    parser.add_argument("--items", type=int, default=DEFAULT_ITEMS, help="references per task")
    args = parser.parse_args(argv)
    if args.fixture and args.snapshot is None and args.labels is None:
        root = FIXTURES if args.fixture == "existing" else HOLDOUT
        snapshot, labels = root / "selection.json", root / "selection_labels.json"
    elif not args.fixture and args.snapshot and args.labels:
        snapshot, labels = args.snapshot, args.labels
    else:
        parser.error("choose one input mode")
    try:
        result = audit(snapshot, labels, authorized=bool(args.fixture) or args.authorized,
                       byte_limit=args.bytes, item_limit=args.items)
    except InputError as error:
        print(error, file=sys.stderr)
        return 2
    print(json.dumps(result, sort_keys=True, indent=2))
    return 0


if __name__ == "__main__":
    sys.exit(main())
