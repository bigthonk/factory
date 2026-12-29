"""Bound guarded first-action gain over pairs that lost target evidence."""
import json
import sys

from metrics.decision_gain.evaluate import _SafeArgumentParser

from .guarded import LOSSES, replay


def main(argv=None):
    parser = _SafeArgumentParser(description=__doc__)
    parser.add_argument("--aggregate", action="store_true", help="omit individual trials")
    parser.add_argument("--lose", choices=sorted(LOSSES),
                        help="replay the seven common cases, drop every complete treatment "
                             "submission with this grade and withhold the queue trace")
    args = parser.parse_args(argv)
    try:
        result = replay(lose=args.lose, aggregate=args.aggregate)
    except Exception:
        print(json.dumps({"state": "unverified"}))
        return 1
    print(json.dumps(result, indent=2, sort_keys=True))
    return 0


if __name__ == "__main__":
    sys.exit(main())
