"""Compare reports and first dispatches on synthetic guarded-reader pairs."""
import json
import sys

from metrics.decision_gain.evaluate import _SafeArgumentParser

from . import replay


def main(argv=None):
    parser = _SafeArgumentParser(description=__doc__)
    parser.add_argument("--aggregate", action="store_true", help="omit individual trials")
    parser.add_argument("--diagnostics", action="store_true",
                        help="trace report and first-action disagreements by stage")
    args = parser.parse_args(argv)
    try:
        result = replay(aggregate=args.aggregate, diagnostics=args.diagnostics)
    except Exception:
        print(json.dumps({"state": "unverified"}))
        return 1
    print(json.dumps(result, indent=2, sort_keys=True))
    return 0


if __name__ == "__main__":
    sys.exit(main())
